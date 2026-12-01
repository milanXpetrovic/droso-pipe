"""archive@1.0.0: put a raw video into the archive folder on this machine and prove the copy is good.

    python archive.py --inputs inputs.json --params params.json --out OUT --dest /srv/milky/droso-archive

The copy lands at <dest>/<rel_path> (same path as on the NAS), read-only. It is checked twice against the
sha256 the NAS recorded at ingest: while copying, and once more read back from disk (page cache dropped
first). Only then does outputs.json report it; the NAS removes its own copy after checking that report.
An existing copy with the right checksum counts as done; one with a wrong checksum is never overwritten.
"""

import argparse
import hashlib
import json
import os
import shutil
import socket
import sys
from pathlib import Path, PurePosixPath

CHUNK = 8 * 1024 * 1024


def drop_cache(f) -> None:
    if hasattr(os, "posix_fadvise"):
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def sha256_from_disk(path: Path) -> tuple[str, int]:
    h, size = hashlib.sha256(), 0
    with open(path, "rb") as f:
        drop_cache(f)
        while chunk := f.read(CHUNK):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def copy(src: Path, dst: Path) -> tuple[str, int]:
    h, size = hashlib.sha256(), 0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while chunk := fi.read(CHUNK):
            h.update(chunk)
            fo.write(chunk)
            size += len(chunk)
        fo.flush()
        os.fsync(fo.fileno())
        drop_cache(fo)
    return h.hexdigest(), size


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--params", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dest", required=True, help="archive root, e.g. /srv/milky/droso-archive")
    ap.add_argument("--keep-free-gb", type=float, default=100, help="never fill the archive disk beyond this")
    args = ap.parse_args()

    raw = next(i for i in json.loads(Path(args.inputs).read_text()) if i["type"].startswith("raw_video"))
    rel = PurePosixPath(raw["rel_path"])
    if rel.is_absolute() or ".." in rel.parts:
        sys.exit(f"refusing path {rel}")
    root = Path(args.dest)
    dest = root.joinpath(*rel.parts)
    want_sha, want_size = raw["sha256"], raw["size_bytes"]

    if dest.exists():
        sha, size = sha256_from_disk(dest)
        if (sha, size) != (want_sha, want_size):
            sys.exit(f"{dest} already exists with a different checksum; left untouched, look at it by hand")
        print(f"already in the archive: {dest}")
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        free, keep = shutil.disk_usage(dest.parent).free, args.keep_free_gb * 1024**3
        if free - want_size < keep:
            sys.exit(f"not enough room in {root}: {free / 1024**3:.0f} GB free, "
                     f"{want_size / 1024**3:.0f} GB needed + {args.keep_free_gb:g} GB kept free")
        part = dest.with_name(f".{dest.name}.part")
        src = Path(raw["path"])
        print(f"copying {src} -> {dest} ({want_size / 1024**3:.1f} GB)", flush=True)
        sha, size = copy(src, part)
        if (sha, size) != (want_sha, want_size):
            part.unlink(missing_ok=True)
            sys.exit("the copy does not match the NAS checksum (the transfer changed the file); try again")
        part.chmod(0o444)
        os.replace(part, dest)
        sha, size = sha256_from_disk(dest)
        if (sha, size) != (want_sha, want_size):
            sys.exit(f"{dest} read back from disk does not match the checksum: the disk may be failing")
        print(f"archived and read back from disk: {dest}")

    out = Path(args.out)
    (out / "outputs.json").write_text(json.dumps({"outputs": [
        {"archived": str(rel), "sha256": sha, "size_bytes": size, "where": f"{socket.gethostname()}:{root}"}]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
