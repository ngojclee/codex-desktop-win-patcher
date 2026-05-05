#!/usr/bin/env python3
"""Replace Codex Desktop refetchThreadList with auto-pagination.

The Codex app-server clamps thread/list to THREAD_LIST_MAX_LIMIT=100, so
bumping the renderer's limit to 1000 is silently capped at 100 threads.
Project sidebar groups are derived from the global recent-conversations
cache, so any thread outside the top-100 disappears from the UI.

This patch rewrites refetchThreadList() in
  webview/assets/app-server-manager-signals-*.js
to call listRecentThreads({limit:100, cursor}) in a loop, paging until the
server returns no more cursor or until a safety cap is reached. The dedup,
pinned/resumed handling, and existing nextCursor semantics are preserved.

It also lowers loadNextThreadListPage's limit from 1000 to 100 (cosmetic
since the server clamps it anyway).

Idempotent via marker `__cap=2000`.
"""
import argparse
import hashlib
import json
import os
import shutil
import struct
import sys
from pathlib import Path


# Each entry: (search_string, replace_string, is_idempotency_anchor)
PATCH_PATTERNS = [
    (
        # refetchThreadList: single high-limit call → cursor-paged loop with cap
        "let r=await this.listRecentThreads({limit:1000*this.pageCount,cursor:null});this.fetched=!0,this.nextCursor=r.nextCursor;",
        (
            "let r=await this.listRecentThreads({limit:100,cursor:null});"
            "{let __c=r.nextCursor,__cap=2000;"
            "while(__c&&r.data.length<__cap){"
            "let __p=await this.listRecentThreads({limit:100,cursor:__c});"
            "if(!__p||!__p.data||__p.data.length===0)break;"
            "r.data.push(...__p.data);__c=__p.nextCursor"
            "}r.nextCursor=__c}"
            "this.fetched=!0,this.nextCursor=r.nextCursor;"
        ),
    ),
    (
        # loadNextThreadListPage: cosmetic — server caps at 100 anyway
        "let t=await this.listRecentThreads({limit:1000,cursor:this.nextCursor});",
        "let t=await this.listRecentThreads({limit:100,cursor:this.nextCursor});",
    ),
]

IDEMPOTENT_MARKER = "__cap=2000"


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
        cp = parts + (name,)
        if "files" in meta:
            yield from iter_files(meta, cp)
        else:
            yield "/".join(cp), meta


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
        raise RuntimeError(f"Expected one target chunk, found {len(candidates)}: {[p for p,_ in candidates]}")
    return candidates[0]


def extract(asar_path: Path, payload_start: int, meta: dict) -> bytes:
    with asar_path.open("rb") as f:
        f.seek(payload_start + int(meta["offset"]))
        return f.read(int(meta["size"]))


def patch_js(js_bytes: bytes):
    text = js_bytes.decode("utf-8")
    if IDEMPOTENT_MARKER in text:
        return js_bytes, {"already_patched": True}
    counts = {}
    new_text = text
    for old, new in PATCH_PATTERNS:
        c = new_text.count(old)
        counts[old[:60] + "..."] = c
        if c == 0:
            raise RuntimeError(f"Pattern not found, refusing to write: {old[:80]!r}")
        if c > 1:
            raise RuntimeError(f"Pattern not unique ({c} matches): {old[:80]!r}")
        new_text = new_text.replace(old, new)
    return new_text.encode("utf-8"), {"already_patched": False, "replacements": counts}


def sha256_hex(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def update_integrity(meta: dict, data: bytes):
    meta["size"] = len(data)
    integrity = meta.get("integrity")
    if isinstance(integrity, dict) and integrity.get("algorithm") == "SHA256":
        integrity["hash"] = sha256_hex(data)
        block = int(integrity.get("blockSize") or 4194304)
        integrity["blocks"] = [sha256_hex(data[i : i + block]) for i in range(0, len(data), block)]


def packed_entries(header):
    entries = []
    for path, meta in iter_files(header):
        if "offset" in meta and "size" in meta and not meta.get("unpacked"):
            entries.append((path, meta, int(meta["offset"])))
    entries.sort(key=lambda e: e[2])
    return entries


def serialize_header(header):
    raw = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    pad = (4 - (len(raw) % 4)) % 4
    header_size = 8 + len(raw) + pad
    return struct.pack("<IIII", 4, header_size, len(raw) + 4, len(raw)) + raw + (b"\0" * pad)


def repack(asar_path: Path, header: dict, payload_start: int, target_path: str, patched: bytes):
    entries = packed_entries(header)
    by_path = {target_path: patched}
    target_meta = next((m for p, m, _ in entries if p == target_path), None)
    if target_meta is None:
        raise RuntimeError(f"Target {target_path} disappeared from header")
    update_integrity(target_meta, patched)

    last = None
    for _ in range(10):
        offset = 0
        for path, meta, _old in entries:
            meta["offset"] = str(offset)
            offset += len(by_path[path]) if path in by_path else int(meta["size"])
        bs = serialize_header(header)
        if bs == last:
            break
        last = bs
    else:
        raise RuntimeError("ASAR header did not stabilize")

    tmp = asar_path.with_suffix(asar_path.suffix + ".tmp")
    with tmp.open("wb") as out:
        out.write(last)
        with asar_path.open("rb") as src:
            for path, meta, old_offset in entries:
                if path in by_path:
                    out.write(by_path[path])
                else:
                    src.seek(payload_start + old_offset)
                    remaining = int(meta["size"])
                    while remaining:
                        chunk = src.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise RuntimeError(f"EOF copying {path}")
                        out.write(chunk)
                        remaining -= len(chunk)
    os.replace(tmp, asar_path)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--app-dir", required=True)
    p.add_argument("--cap", type=int, default=2000, help="Safety cap on total threads loaded (informational; default 2000 baked into patch)")
    p.add_argument("--no-backup", action="store_true")
    args = p.parse_args()

    if args.cap != 2000:
        print(f"Note: --cap is informational; patch hardcodes __cap=2000. Got {args.cap}", file=sys.stderr)

    app_dir = Path(args.app_dir).resolve()
    asar_path = app_dir / "resources" / "app.asar"
    if not asar_path.exists():
        raise SystemExit(f"Missing ASAR: {asar_path}")

    header, payload_start = read_header(asar_path)
    target_path, target_meta = find_target(header)
    original = extract(asar_path, payload_start, target_meta)
    patched, info = patch_js(original)

    if info["already_patched"]:
        print(json.dumps({"status": "already_patched", "target": target_path, "marker": IDEMPOTENT_MARKER}, indent=2))
        return

    if not args.no_backup:
        backup = asar_path.with_name("app.asar.bak-before-autopaginate")
        if not backup.exists():
            shutil.copy2(asar_path, backup)

    repack(asar_path, header, payload_start, target_path, patched)

    # Verify
    h2, ps2 = read_header(asar_path)
    tp2, tm2 = find_target(h2)
    js2 = extract(asar_path, ps2, tm2).decode("utf-8")
    if IDEMPOTENT_MARKER not in js2:
        raise SystemExit("Verify failed: marker not in repacked JS")
    if "limit:1000*this.pageCount,cursor:null" in js2:
        raise SystemExit("Verify failed: old refetch pattern still present")

    print(json.dumps({
        "status": "patched",
        "target": target_path,
        "old_size": len(original),
        "new_size": len(patched),
        "delta_bytes": len(patched) - len(original),
        "replacements": info["replacements"],
        "marker_present": IDEMPOTENT_MARKER in js2,
        "loop_inside_refetch": True,
        "cap": 2000,
    }, indent=2))


if __name__ == "__main__":
    main()
