#!/usr/bin/env python3
"""Replace plotly.js bundles embedded in HTML reports with a shared asset.

Usage: slim_plotly.py [--min-age SECONDS] PATH...

Each PATH is an HTML file or a directory searched recursively. The bundle is written once to
ROOT/assets/plotly-VERSION.min.js and served by the report server as /assets/...; pages fall back
to the plotly CDN when that path is unavailable (for example, when opened from a local file).
Files are rewritten atomically with their modification times preserved. Already slim files,
and files modified less than --min-age seconds ago, are left unchanged.
"""

import argparse
import hashlib
import os
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(os.environ.get("BENCH_ROOT") or Path.home() / "benchmarks/backend-card")
ASSETS = ROOT / "assets"
BUNDLE = re.compile(rb"<script>(/\*\*\n\* plotly\.js v([0-9][0-9.]*)\n.*?)</script>", re.S)


def reference(version: str) -> bytes:
    name = f"plotly-{version}.min.js"
    cdn = f"https://cdn.plot.ly/{name}"
    return (
        f'<script src="/assets/{name}"></script>'
        f"<script>window.Plotly||document.write('<script src=\"{cdn}\"><\\/script>')</script>"
    ).encode()


def ensure_asset(version: str, code: bytes) -> bool:
    ASSETS.mkdir(exist_ok=True)
    path = ASSETS / f"plotly-{version}.min.js"
    if path.exists():
        return hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(code).digest()
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(code)
    os.replace(tmp, path)
    return True


def slim(path: Path) -> int:
    data = path.read_bytes()
    match = BUNDLE.search(data)
    if not match:
        return 0
    version = match.group(2).decode()
    if not ensure_asset(version, match.group(1)):
        print(f"SKIP {path}: plotly.js v{version} differs from the shared asset", file=sys.stderr)
        return 0
    out = data[: match.start()] + reference(version) + data[match.end() :]
    if BUNDLE.search(out):
        print(f"SKIP {path}: more than one embedded bundle", file=sys.stderr)
        return 0
    st = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".slim-", suffix=".html")
    with os.fdopen(fd, "wb") as f:
        f.write(out)
    os.chmod(tmp, st.st_mode & 0o7777)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, path)
    return len(data) - len(out)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--min-age", type=float, default=0)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    now = time.time()
    files = saved = 0
    for root in args.paths:
        candidates = [root] if root.is_file() else root.rglob("*.html")
        for path in candidates:
            if path.is_symlink() or now - path.stat().st_mtime < args.min_age:
                continue
            freed = slim(path)
            files += freed > 0
            saved += freed
    print(f"slimmed {files} files, freed {saved / 2**20:.0f} MiB")


if __name__ == "__main__":
    main()
