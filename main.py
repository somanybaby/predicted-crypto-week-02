#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json into the output folder.

The grader runs this file twice in an isolated container and expects
byte-identical output, so the copy is a plain byte copy followed by
an explicit 0644 chmod. The bot directory and the output directory
can be overridden with MAKEFUN_BOT_DIR / MAKEFUN_OUTPUT_DIR for
local dry runs; the defaults match the sandbox layout.
"""
import os
import sys
from pathlib import Path


def resolve_dirs():
    here = Path(__file__).resolve().parent
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR") or here)
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    return bot_dir, out_dir


def main():
    bot_dir, out_dir = resolve_dirs()
    src = bot_dir / "PREDICTED.json"
    dst = out_dir / "PREDICTED.json"
    payload = src.read_bytes()
    out_dir.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(payload)
    os.chmod(dst, 0o644)
    print("wrote %s (%d bytes)" % (dst, len(payload)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
