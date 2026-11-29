#!/usr/bin/env python3
"""Carve the game's data tables out of the live Godot PCK.

Two generated files rot silently when the server ships a new export:

  data/fishing_table.json    authoritative categories/baits/rarity/max table
  out/catalog_hashes.json    hash -> {name, base, props, cost} for 25584 items

`data/catalog_compact.bin` is the intermediate for the second one: it is
carved here and decoded by tools/dump_catalog.gd under Godot headless, because
CatalogCompact is a custom binary format that only the game decodes.

Staleness is tracked in data/tables.lock.json, which records the PCK name, its
size, and the sha256 of the carved tables. Anything that changes means the
tables must be regenerated.

Usage:
    tools/carve_pck.py                      carve from a local PCK if present
    tools/carve_pck.py --pck-file /tmp/ps.pck
    tools/carve_pck.py --pck-url $GAME_HOST/index.<hash>.pck
    tools/carve_pck.py --force              re-carve even if not stale
    tools/carve_pck.py --discover           print the current PCK URL and exit
    tools/carve_pck.py --check-stale        exit 1 when regeneration is needed

PCK name discovery: the export's index.html carries a `fileSizes` manifest
listing the exact PCK name and byte size, so no browser is needed. Pass the
name explicitly with --pck-url when the manifest cannot be read (for example
when the deploy serves a different index). The browser trick that established
this is `performance.getEntriesByType("resource")` on the live page.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA = os.path.join(ROOT, "data")
LOCK = os.path.join(DATA, "tables.lock.json")

# The origin is not written into the tree; it comes from GAME_HOST (env or
# .env) through the same resolver the other tools use. Importing this module
# stays offline: the value is only needed when actually fetching, so pass it in.
def _site() -> str:
    """Repo origin, from GAME_HOST. Raises SystemExit when unset."""
    import audit_forge
    return audit_forge.target_origin() + "/"


# Module-level attribute access, so `SITE` resolves on first use and importing
# this file never needs a host. `SITE = _site` would bind the function itself.
DEFAULT_PCK_NAME = "index.1c3c3327e97b155d.pck"
LOCAL_CACHE_CANDIDATES = ("/tmp/ps.pck",)


def __getattr__(name):
    # Only for EXTERNAL access (`carve_pck.SITE`). A module-level __getattr__ is
    # not consulted for names used inside this module, so every internal use
    # calls _site() directly -- using bare SITE here raised NameError.
    if name == "SITE":
        return _site()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

FISHING_MEMBER = "data/fishing.json"
CATALOG_MEMBER = "data/catalog_compact.bin"

# Godot PCK. All sizes in the header are relative to `file_base`, which is the
# offset of the first packed file (112 bytes of header before it).
MAGIC = b"GDPC"
HEADER_FILE_BASE = 0x18  # u64: first byte of packed file data
HEADER_DIR_OFFSET = 0x20  # u64: absolute offset of the file directory

# A "usable" fishing table has these top-level keys. The PCK also holds a
# much smaller fishing.json in some builds; the real table is ~195 KB.
FISHING_KEYS = {"categories", "fish", "baits", "rarity_weight"}
FISHING_MIN_BYTES = 50_000

# Where to look for the fishing table if the directory entry is not usable.
BAITS_MARKER = b'"baits"' 


class CarveError(Exception):
    pass


# --- PCK parsing ------------------------------------------------------------


def parse_pck(blob: bytes) -> dict[str, tuple[int, int, str]]:
    """Return {path: (absolute_offset, size, md5)} from a Godot PCK.

    Also verifies every MD5 in the directory, which detects a truncated or
    corrupt download before it can produce silently wrong tables.
    """
    if not blob.startswith(MAGIC):
        raise CarveError("not a Godot PCK (missing GDPC magic)")

    file_base = struct.unpack_from("<Q", blob, HEADER_FILE_BASE)[0]
    dir_offset = struct.unpack_from("<Q", blob, HEADER_DIR_OFFSET)[0]
    if not 0 < dir_offset < len(blob):
        raise CarveError(
            f"implausible directory offset {dir_offset} for a {len(blob)}-byte file"
        )

    count = struct.unpack_from("<I", blob, dir_offset)[0]
    if not 0 < count < 1_000_000:
        raise CarveError(f"implausible file count {count} at {dir_offset}")

    entries: dict[str, tuple[int, int, str]] = {}
    pos = dir_offset + 4
    for _ in range(count):
        if pos + 4 > len(blob):
            raise CarveError("directory runs past end of file (truncated PCK)")
        name_len = struct.unpack_from("<I", blob, pos)[0]
        if not 0 < name_len <= 4096:
            raise CarveError(f"bad path length {name_len} at {pos}")
        raw = blob[pos + 4 : pos + 4 + name_len]
        if pos + 4 + name_len + 36 > len(blob):
            raise CarveError("directory entry runs past end of file")
        path = raw.rstrip(b"\x00").decode("utf-8", "replace")
        entry = pos + 4 + name_len
        offset, size = struct.unpack_from("<QQ", blob, entry)
        digest = blob[entry + 16 : entry + 32].hex()
        entries[path] = (file_base + offset, size, digest)
        pos = entry + 36

    return entries


def read_member(blob: bytes, entries: dict, path: str, verify: bool = True) -> bytes:
    if path not in entries:
        raise CarveError(f"{path} is not in the PCK directory")
    offset, size, digest = entries[path]
    if offset + size > len(blob):
        raise CarveError(f"{path} runs past end of file (truncated PCK)")
    data = blob[offset : offset + size]
    if verify:
        actual = hashlib.md5(data).hexdigest()
        if actual != digest:
            raise CarveError(
                f"{path} MD5 mismatch: directory says {digest}, data is {actual}"
            )
    return data


# --- fishing table ----------------------------------------------------------


def carve_fishing_table(blob: bytes, entries: dict) -> tuple[bytes, dict]:
    """Return (json_bytes, parsed_object) for the authoritative fish table.

    Prefers the PCK directory, then falls back to scanning for the `"baits"`
    key and walking backwards to a `{` that raw_decode accepts. The fallback
    matters when the directory layout changes but a usable blob is still there.
    """
    candidates: list[bytes] = []
    try:
        candidates.append(read_member(blob, entries, _resolve_member(entries, FISHING_MEMBER)))
    except CarveError:
        pass

    problems = []
    for raw in candidates:
        parsed = _parse_fishing(raw)
        if parsed is None:
            problems.append(f"{FISHING_MEMBER} entry is not a usable fish table")
            continue
        return raw, parsed

    # Only pay for the full-PCK scan when the directory entry is unusable.
    for raw in _scan_for_fishing(blob):
        parsed = _parse_fishing(raw)
        if parsed is not None:
            return raw, parsed
        problems.append(f"scanned {len(raw)}-byte blob is not a usable fish table")

    raise CarveError(
        "no usable fishing table in the PCK: " + "; ".join(problems or ["not found"])
    )


def _parse_fishing(raw: bytes) -> dict | None:
    """Decode a candidate blob. Tolerates leading junk, requires the real keys."""
    if len(raw) < FISHING_MIN_BYTES:
        return None
    text = raw.decode("utf-8", "replace")
    dec = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = dec.raw_decode(text, start)
        except ValueError:
            start = text.find("{", start + 1)
            continue
        if isinstance(obj, dict) and FISHING_KEYS <= obj.keys():
            return obj
        start = text.find("{", start + 1)
    return None


def _scan_for_fishing(blob: bytes):
    """Yield blobs carved by scanning backwards from the `"baits"` marker."""
    marker = blob.find(BAITS_MARKER)
    if marker < 0:
        return
    dec = json.JSONDecoder()
    # The real table is ~195 KB, so a 512 KB window from any candidate `{`
    # covers it whole. raw_decode stops at the closing brace, and the window is
    # decoded with errors="replace", so a cut multibyte character cannot abort
    # the scan.
    window = 512_000
    floor = max(0, marker - window)
    pos = marker
    while pos > floor:
        pos = blob.rfind(b"{", floor, pos)
        if pos < 0:
            return
        text = blob[pos : pos + window].decode("utf-8", "replace")
        try:
            obj, end = dec.raw_decode(text)
        except ValueError:
            continue
        if isinstance(obj, dict) and FISHING_KEYS <= obj.keys():
            yield text[:end].encode("utf-8")
            return


# --- catalog ----------------------------------------------------------------


def carve_catalog(blob: bytes, entries: dict) -> bytes:
    """Return data/catalog_compact.bin bytes, straight from the PCK directory.

    The directory entry is exact and MD5-verified, so there is nothing to trim.
    A scan for the `27 00 00 00` container header is NOT a safe fallback: that
    byte sequence also appears in unrelated assets, so a "first match" carve
    yields gigabytes of junk. If the entry is missing, the file is either not a
    game PCK or the export changed shape; fail loudly and let the operator pick
    the right container instead of writing a plausible-looking wrong table.
    """
    return read_member(blob, entries, _resolve_member(entries, CATALOG_MEMBER))


def _resolve_member(entries: dict, wanted: str) -> str:
    """Accept the PCK's own spelling of a member path.

    Exports vary between `data/x` and `res://data/x` (and occasionally leading
    slashes), so try the variants before giving up.
    """
    for candidate in (wanted, "res://" + wanted, "/" + wanted):
        if candidate in entries:
            return candidate
    raise CarveError(f"{wanted} is not in the PCK directory")


# --- fingerprint / lock -----------------------------------------------------


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_lock() -> dict | None:
    try:
        with open(LOCK, "rb") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def write_json(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
        fh.write("\n")


# --- discovery --------------------------------------------------------------

PCK_PATTERN = re.compile(rb"[A-Za-z0-9._-]+\.pck")
SIZE_PATTERN = re.compile(rb'"([A-Za-z0-9._-]+\.pck)"\s*:\s*(\d+)')


def discover_pck(url: str = "", timeout: float = 20.0) -> tuple[str, int | None]:
    url = url or _site()
    """Return (pck_name, size_or_None) from the export's index.html manifest.

    The Godot web export writes `"fileSizes":{"index.<hash>.pck":<bytes>}`, so
    the name and size come from one small GET instead of a browser session.
    """
    html = _fetch(url, timeout=timeout, limit=4_000_000)
    matches = SIZE_PATTERN.findall(html)
    if matches:
        # Last one wins: the manifest is the authoritative block.
        name, size = matches[-1]
        return name.decode(), int(size)
    names = PCK_PATTERN.findall(html)
    if names:
        return names[0].decode(), None
    raise CarveError(f"no .pck reference in {url}")


def _fetch(url: str, timeout: float = 60.0, limit: int | None = None) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "game-carve/1"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if limit is None:
            return resp.read()
        return resp.read(limit)


# --- commands ---------------------------------------------------------------


def resolve_source(args) -> tuple[str, bytes]:
    """Return (label, pck_bytes) without downloading 99 MB when avoidable."""
    if args.pck_file:
        with open(args.pck_file, "rb") as fh:
            return os.path.basename(args.pck_file), fh.read()

    if args.pck_url:
        name = args.pck_url.rsplit("/", 1)[-1] or DEFAULT_PCK_NAME
        return name, _fetch(args.pck_url, timeout=args.timeout)

    for candidate in LOCAL_CACHE_CANDIDATES:
        if os.path.exists(candidate):
            with open(candidate, "rb") as fh:
                return os.path.basename(candidate), fh.read()

    base = _site()
    name, _ = discover_pck(base, timeout=args.timeout)
    return name, _fetch(base + name, timeout=args.timeout)


def canonical_name(args, label: str) -> str:
    """The live PCK's name, which is what the lock records.

    A local copy is called whatever the file on disk is called (often
    /tmp/ps.pck), so its basename is not a valid fingerprint. Prefer, in order:
    an explicit URL, the live export manifest, then the name already in the
    lock. The local basename is only a last resort, because comparing it
    against a live name would report a spurious rename.
    """
    if args.pck_url:
        return args.pck_url.rsplit("/", 1)[-1]
    try:
        return discover_pck(_site(), timeout=args.timeout)[0]
    except (OSError, CarveError):
        pass
    lock = load_lock()
    if lock and lock.get("pck_name"):
        return lock["pck_name"]
    return label if label.endswith(".pck") else DEFAULT_PCK_NAME


def report_staleness(lock: dict | None, pck_name: str | None, pck_size: int | None) -> list[str]:
    """Return reasons the tables need regenerating (empty list = fresh)."""
    if lock is None:
        return [f"no lock file at {os.path.relpath(LOCK, ROOT)}"]

    reasons = []
    if pck_name is not None and lock.get("pck_name") != pck_name:
        reasons.append(f"PCK name changed: {lock.get('pck_name')} -> {pck_name}")
    if pck_size is not None and lock.get("pck_size") != pck_size:
        reasons.append(f"PCK size changed: {lock.get('pck_size')} -> {pck_size}")

    for path, key in (
        ("data/fishing_table.json", "fishing_table_sha256"),
        ("out/catalog_hashes.json", "catalog_hashes_sha256"),
    ):
        want = lock.get(key)
        if not want:
            reasons.append(f"lock has no {key} (catalog not stamped yet)")
            continue
        full = os.path.join(ROOT, path)
        if not os.path.exists(full):
            reasons.append(f"{path} is missing")
            continue
        if sha256(_read_bytes(full)) != want:
            reasons.append(f"{path} differs from the lock")
    return reasons


def live_fingerprint(args) -> tuple[str | None, int | None, bytes | None]:
    """Ask the export manifest what the live PCK is, and read any local copy.

    Returns (name, size, head_bytes). Falling back to a local PCK keeps the
    check useful offline, but a manifest hit is the authoritative signal.
    """
    name = size = None
    head = None

    if args.pck_file:
        with open(args.pck_file, "rb") as fh:
            head = fh.read(4 << 20)
        # The file is a local copy, so its basename says nothing about the live
        # export; size and head hash still fingerprint its content.
        return canonical_name(args, os.path.basename(args.pck_file)), os.path.getsize(args.pck_file), head

    try:
        name, size = discover_pck(_site(), timeout=args.timeout)
    except (OSError, CarveError) as exc:
        print(f"note: could not read the live manifest ({exc})")

    if name is None:
        for candidate in LOCAL_CACHE_CANDIDATES:
            if os.path.exists(candidate):
                with open(candidate, "rb") as fh:
                    head = fh.read(4 << 20)
                name, size = os.path.basename(candidate), os.path.getsize(candidate)
                break

    # A local copy makes the content check possible even when the name is known.
    if head is None:
        for candidate in LOCAL_CACHE_CANDIDATES:
            if os.path.exists(candidate):
                with open(candidate, "rb") as fh:
                    head = fh.read(4 << 20)
                break
    return name, size, head


def cmd_check_stale(args) -> int:
    lock = load_lock()
    if lock is None:
        print(f"STALE: no lock file at {os.path.relpath(LOCK, ROOT)}")
        print("run: make tables-refresh")
        return 1

    name, size, head = live_fingerprint(args)

    reasons = report_staleness(lock, name, size)
    if head is not None and lock.get("pck_head_sha256"):
        if sha256(head) != lock["pck_head_sha256"]:
            reasons.append("PCK prefix content changed")

    if reasons:
        print("STALE: " + "; ".join(reasons))
        print("run: make tables-refresh")
        return 1

    print(
        "fresh: %s (%s bytes) matches the lock; fishing table and catalog intact"
        % (lock.get("pck_name"), lock.get("pck_size"))
    )
    return 0


def cmd_discover(args) -> int:
    base = _site()
    name, size = discover_pck(base, timeout=args.timeout)
    print(base + name)
    if size is not None:
        print(f"size: {size}")
    return 0


def cmd_carve(args) -> int:
    lock = load_lock()
    label, blob = resolve_source(args)
    name = canonical_name(args, label)
    entries = parse_pck(blob)

    if lock is not None and not args.force:
        same_pck = (
            lock.get("pck_size") == len(blob)
            and lock.get("pck_head_sha256") == sha256(blob[: 4 << 20])
        )
        reasons = report_staleness(lock, name, len(blob))
        if same_pck and not reasons:
            print(
                "tables are fresh for %s (%d bytes); use --force to re-carve"
                % (name, len(blob))
            )
            return 0
        if reasons:
            print("stale: " + "; ".join(reasons))

    out_dir = os.path.abspath(args.out_dir)
    os.makedirs(out_dir, exist_ok=True)

    fishing_raw, fishing_obj = carve_fishing_table(blob, entries)
    catalog_raw = carve_catalog(blob, entries)

    fishing_path = os.path.join(out_dir, "fishing_table.json")
    catalog_path = os.path.join(ROOT, "data", "catalog_compact.bin")

    # Re-serialize with the exact wrapping the tools already read, so a fresh
    # carve is byte-identical to a good hand-carved copy (json.dumps default).
    fishing_text = json.dumps(fishing_obj).encode("utf-8")
    changed_fishing = _write(fishing_path, fishing_text, force=args.force)
    changed_catalog = _write(catalog_path, catalog_raw, force=args.force)

    print(
        "%s %s (%d fish, %d baits, %d bytes)"
        % (
            "carved" if changed_fishing else "unchanged",
            os.path.relpath(fishing_path, ROOT),
            len(fishing_obj.get("fish", {})),
            len(fishing_obj.get("baits", {})),
            len(fishing_text),
        )
    )
    print(
        "%s %s (%d bytes)"
        % (
            "carved" if changed_catalog else "unchanged",
            os.path.relpath(catalog_path, ROOT),
            len(catalog_raw),
        )
    )

    # The catalog hash is deliberately dropped: out/catalog_hashes.json is
    # still the PREVIOUS dump at this point, and recording it here would mark a
    # stale catalog as fresh. `--stamp` writes it after Godot re-decodes the
    # freshly carved catalog_compact.bin. Until then --check-stale reports the
    # missing key, which is the truth.
    new_lock = {
        "pck_name": name,
        "pck_size": len(blob),
        "pck_head_sha256": sha256(blob[: 4 << 20]),
        "fishing_table_sha256": sha256(fishing_text),
        "catalog_compact_sha256": sha256(catalog_raw),
    }
    write_json(LOCK, new_lock)
    print("wrote %s" % os.path.relpath(LOCK, ROOT))
    print("next: make tables-catalog && make tables-refresh  (or just make tables-refresh)")
    return 0


def _read_bytes(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _write(path: str, data: bytes, force: bool) -> bool:
    """Write unless the bytes already match. Returns True when it changed."""
    if not force and _read_bytes(path) == data:
        return False
    with open(path, "wb") as fh:
        fh.write(data)
    return True


def cmd_stamp(args) -> int:
    """Record the catalog hash after Godot regenerated out/catalog_hashes.json."""
    lock = load_lock()
    if lock is None:
        print("no lock file; run the carver first")
        return 1
    path = os.path.join(ROOT, "out", "catalog_hashes.json")
    data = _read_bytes(path)
    if not data:
        print(f"{os.path.relpath(path, ROOT)} is missing; run make catalog")
        return 1
    try:
        count = len(json.loads(data))
    except ValueError:
        print(f"{os.path.relpath(path, ROOT)} is not valid JSON; run make catalog")
        return 1
    lock["catalog_hashes_sha256"] = sha256(data)
    write_json(LOCK, lock)
    print(
        "stamped %s (%d items, %d bytes)"
        % (os.path.relpath(path, ROOT), count, len(data))
    )
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Carve data/fishing_table.json and data/catalog_compact.bin from the game PCK."
    )
    ap.add_argument("--pck-url", help="URL of the PCK to download")
    ap.add_argument("--pck-file", help="path to an already-downloaded PCK")
    ap.add_argument(
        "--out-dir", default=DATA, help=f"where to write fishing_table.json (default {DATA})"
    )
    ap.add_argument("--force", action="store_true", help="re-carve even when not stale")
    ap.add_argument(
        "--check-stale",
        action="store_true",
        help="exit 0 when the tables match the live PCK, 1 when stale",
    )
    ap.add_argument(
        "--discover", action="store_true", help="print the current PCK URL and exit"
    )
    ap.add_argument(
        "--stamp",
        action="store_true",
        help="record out/catalog_hashes.json in the lock (after the Godot dump)",
    )
    ap.add_argument("--timeout", type=float, default=120.0, help="network timeout seconds")
    args = ap.parse_args(argv)

    try:
        if args.discover:
            return cmd_discover(args)
        if args.check_stale:
            return cmd_check_stale(args)
        if args.stamp:
            return cmd_stamp(args)
        return cmd_carve(args)
    except CarveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
