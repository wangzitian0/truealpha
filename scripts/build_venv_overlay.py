#!/usr/bin/env python3
"""Build a two-layer venv overlay directory comparing a full venv against a base deps venv."""

from __future__ import annotations

import filecmp
import os
import shutil
import stat
import sys
import time


def _shape(path: str) -> tuple[int, int, str]:
    st = os.lstat(path)
    return stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), os.readlink(path) if stat.S_ISLNK(st.st_mode) else ""


def _same_file(a: str, b: str) -> bool:
    sa, sb = os.lstat(a), os.lstat(b)
    same_stat = (sa.st_mode, sa.st_size, sa.st_mtime_ns) == (sb.st_mode, sb.st_size, sb.st_mtime_ns)
    return same_stat and filecmp.cmp(a, b, shallow=False)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3:
        sys.exit("usage: build_venv_overlay.py <deps-venv> <full-venv> <out-dir>")
    deps, full, out = args
    start, entries, size = time.monotonic(), 0, 0

    for root, dirs, files in os.walk(deps):
        for name in dirs + files:
            rel = os.path.relpath(os.path.join(root, name), deps)
            if not os.path.lexists(os.path.join(full, rel)):
                sys.exit(f"venv overlay: {rel} is only in the deps venv; a COPY cannot delete it")

    os.makedirs(out)
    for root, dirs, files in os.walk(full):
        for name in dirs + files:
            src = os.path.join(root, name)
            rel = os.path.relpath(src, full)
            old, new = os.path.join(deps, rel), os.path.join(out, rel)
            mode = os.lstat(src).st_mode
            if os.path.lexists(old):
                if stat.S_ISREG(mode) and stat.S_ISREG(os.lstat(old).st_mode):
                    if _same_file(src, old):
                        continue
                elif _shape(src) == _shape(old):
                    continue
                else:
                    sys.exit(f"venv overlay: {rel} changed its type, mode or link target; a COPY cannot express it")
            if stat.S_ISDIR(mode):
                os.makedirs(new, exist_ok=True)
            elif stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                os.makedirs(os.path.dirname(new), exist_ok=True)
                shutil.copy2(src, new, follow_symlinks=False)
                size += os.lstat(new).st_size
            else:
                sys.exit(f"venv overlay: {rel} is not a file, a directory or a symlink")
            entries += 1

    for root, _dirs, _files in os.walk(out):
        shutil.copystat(os.path.join(full, os.path.relpath(root, out)), root)
    print(f"venv overlay: {entries} entries, {size / 1e6:.2f} MB, compared in {time.monotonic() - start:.1f} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
