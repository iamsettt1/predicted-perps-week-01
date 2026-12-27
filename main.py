#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-perps-week-01.

The make.fun grader runs this file offline, twice, and expects a
byte-identical copy of the bind receipt at /output/PREDICTED.json.
The live trading bot lives in python/main.py and runs outside the
sandbox; nothing here trades or touches the network.
"""

import os
import shutil
import sys


def locate_receipt():
    """Find PREDICTED.json: sandbox mount first, then beside this file."""
    candidates = [
        os.path.join("/bot", "PREDICTED.json"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "PREDICTED.json"),
        os.path.join(os.getcwd(), "PREDICTED.json"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def main():
    src = locate_receipt()
    if src is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    out_dir = os.environ.get("OUTPUT_DIR", "/output")
    if not os.path.isdir(out_dir):
        # Local run outside the sandbox: fall back to ./output so the
        # copy behaviour can be exercised without root-owned paths.
        out_dir = os.path.join(os.getcwd(), "output")
        os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    if os.path.abspath(src) != os.path.abspath(dst):
        shutil.copyfile(src, dst)
    # The grader runs this twice and diffs the output, so verify the
    # copy is byte-identical before reporting success.
    with open(src, "rb") as fh:
        original = fh.read()
    with open(dst, "rb") as fh:
        copied = fh.read()
    if original != copied:
        print("copy mismatch: output differs from PREDICTED.json", file=sys.stderr)
        return 1
    print(f"copied {src} -> {dst} ({len(copied)} bytes, verified identical)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
