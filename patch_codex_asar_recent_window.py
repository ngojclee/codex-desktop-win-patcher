#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import shutil
import struct
import sys
from pathlib import Path


PATCH_PATTERNS = (
    ("limit:50*this.pageCount,cursor:null", "limit:{limit}*this.pageCount,cursor:null"),
    ("limit:50,cursor:this.nextCursor", "limit:{limit},cursor:this.nextCursor"),
    # Trailing context (',' or '}') prevents matching `t=500` as a substring on re-runs.
    ("searchThreads({query:e,limit:t=50,", "searchThreads({query:e,limit:t={limit},"),
    ("searchThreads({query:e,limit:t=50}", "searchThreads({query:e,limit:t={limit}}"),
)


def read_header(asar_path: Path):
    with asar_path.open("rb") as f:
        prefix = f.read(16)
        if len(prefix) != 16:
            raise RuntimeError("ASAR header is too short")
        first, header_size, pickle_payload_size, json_size = struct.unpack("<IIII", prefix)
        if first != 4 or json_size <= 0:
            raise RuntimeError(f"Unexpected ASAR header prefix: {(first, header_size, pickle_payload_size, json_size)}")
        raw_json = f.read(json_size)
        header = json.loads(raw_json.decode("utf-8"))
        payload_start = 8 + header_size
    return header, payload_start


def iter_files(node, parts=()):
    for name, meta in node.get("files", {}).items():
        child_parts = parts + (name,)
        if "files" in meta:
            yield from iter_files(meta, child_parts)
        else:
            yield "/".join(child_parts), meta


def find_target(header):
    candidates = []
    for path, meta in iter_files(header):
        if (
            path.startswith("webview/assets/")
            and path.endswith(".js")
            and "app-server-manager-signals-" in path
            and "offset" in meta
        ):
            candidates.append((path, meta))
    if not candidates:
        raise RuntimeError("Could not find app-server-manager-signals-*.js in app.asar")
    if len(candidates) > 1:
        raise RuntimeError(f"Expected one target chunk, found {len(candidates)}: {[p for p, _ in candidates]}")
    return candidates[0]


def extract_file(asar_path: Path, payload_start: int, meta: dict) -> bytes:
    with asar_path.open("rb") as f:
        f.seek(payload_start + int(meta["offset"]))
        return f.read(int(meta["size"]))


def patch_js(data: bytes, limit: int):
    text = data.decode("utf-8")
    replacements = {}
    already = {}
    for old, new_template in PATCH_PATTERNS:
        new = new_template.replace("{limit}", str(limit))
        old_count = text.count(old)
        new_count = text.count(new)
        replacements[old] = old_count
        already[new] = new_count
        if old_count:
            text = text.replace(old, new)
    if not any(replacements.values()):
        if any(already.values()):
            return data, {"already_patched": True, "replacements": replacements, "already": already}
        raise RuntimeError(f"No known recent-window patterns found; already={already}")
    return text.encode("utf-8"), {"already_patched": False, "replacements": replacements, "already": already}


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def update_integrity(meta: dict, data: bytes):
    meta["size"] = len(data)
    integrity = meta.get("integrity")
    if isinstance(integrity, dict) and integrity.get("algorithm") == "SHA256":
        digest = sha256_hex(data)
        integrity["hash"] = digest
        block_size = int(integrity.get("blockSize") or 4194304)
        integrity["blocks"] = [sha256_hex(data[i : i + block_size]) for i in range(0, len(data), block_size)]


def packed_entries(header):
    entries = []
    for path, meta in iter_files(header):
        if "offset" in meta and "size" in meta and not meta.get("unpacked"):
            entries.append((path, meta, int(meta["offset"])))
    entries.sort(key=lambda item: item[2])
    return entries


def serialize_header(header):
    raw = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    padding = (4 - (len(raw) % 4)) % 4
    header_size = 8 + len(raw) + padding
    prefix = struct.pack("<IIII", 4, header_size, len(raw) + 4, len(raw))
    return prefix + raw + (b"\0" * padding)


def repack(asar_path: Path, header: dict, payload_start: int, target_path: str, patched_data: bytes):
    entries = packed_entries(header)
    data_by_path = {target_path: patched_data}
    target_meta = None
    for path, meta, _old_offset in entries:
        if path == target_path:
            target_meta = meta
            update_integrity(meta, patched_data)
            break
    if target_meta is None:
        raise RuntimeError(f"Target entry disappeared from header: {target_path}")

    # Offset strings live in the header, so recalculate until the serialized
    # header is stable. Offsets are relative to the payload start.
    last_header_bytes = None
    for _ in range(10):
        offset = 0
        for path, meta, _old_offset in entries:
            meta["offset"] = str(offset)
            offset += len(data_by_path[path]) if path in data_by_path else int(meta["size"])
        header_bytes = serialize_header(header)
        if header_bytes == last_header_bytes:
            break
        last_header_bytes = header_bytes
    else:
        raise RuntimeError("ASAR header did not stabilize while recalculating offsets")

    tmp_path = asar_path.with_suffix(asar_path.suffix + ".tmp")
    with tmp_path.open("wb") as out:
        out.write(last_header_bytes)
        with asar_path.open("rb") as src:
            for path, meta, old_offset in entries:
                if path in data_by_path:
                    out.write(data_by_path[path])
                else:
                    src.seek(payload_start + old_offset)
                    remaining = int(meta["size"])
                    while remaining:
                        chunk = src.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise RuntimeError(f"Unexpected EOF while copying {path}")
                        out.write(chunk)
                        remaining -= len(chunk)
    os.replace(tmp_path, asar_path)


def main():
    parser = argparse.ArgumentParser(description="Patch Codex Desktop ASAR recent-thread window in a copied app folder.")
    parser.add_argument("--app-dir", required=True, help="Path to copied Codex app directory containing resources/app.asar")
    parser.add_argument("--limit", type=int, default=1000, help="Recent conversation page size to use")
    parser.add_argument("--no-backup", action="store_true", help="Do not create app.asar backup before patching")
    args = parser.parse_args()

    if args.limit < 51 or args.limit > 5000:
        raise SystemExit("--limit must be between 51 and 5000")

    app_dir = Path(args.app_dir).resolve()
    asar_path = app_dir / "resources" / "app.asar"
    if not asar_path.exists():
        raise SystemExit(f"Missing ASAR: {asar_path}")

    header, payload_start = read_header(asar_path)
    target_path, target_meta = find_target(header)
    original = extract_file(asar_path, payload_start, target_meta)
    patched, info = patch_js(original, args.limit)

    if info["already_patched"]:
        print(json.dumps({"status": "already_patched", "target": target_path, **info}, indent=2))
        return

    if patched == original:
        raise SystemExit("Patch produced identical output; refusing to write")

    if not args.no_backup:
        backup = asar_path.with_name(f"app.asar.bak-before-recent-window-{args.limit}")
        if not backup.exists():
            shutil.copy2(asar_path, backup)

    repack(asar_path, header, payload_start, target_path, patched)

    verify_header, verify_payload_start = read_header(asar_path)
    verify_target_path, verify_target_meta = find_target(verify_header)
    verify_data = extract_file(asar_path, verify_payload_start, verify_target_meta)
    verify_text = verify_data.decode("utf-8")
    expected = {
        "refresh_limit": verify_text.count(f"limit:{args.limit}*this.pageCount,cursor:null"),
        "load_more_limit": verify_text.count(f"limit:{args.limit},cursor:this.nextCursor"),
        "search_limit": verify_text.count(f"searchThreads({{query:e,limit:t={args.limit}"),
    }
    if expected["refresh_limit"] != 1 or expected["load_more_limit"] != 1:
        raise SystemExit(f"Patch verification failed: {expected}")

    print(
        json.dumps(
            {
                "status": "patched",
                "app_dir": str(app_dir),
                "target": verify_target_path,
                "limit": args.limit,
                "old_size": len(original),
                "new_size": len(patched),
                "replacements": info["replacements"],
                "verified": expected,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
