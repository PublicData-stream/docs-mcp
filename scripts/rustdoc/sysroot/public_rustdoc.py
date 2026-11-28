#!/usr/local/bin/python3 -EsB
"""Reject private and hidden documentation flags before executing pinned Rustdoc."""

import os
import sys


RUSTDOC = "/opt/sysroot/toolchain/bin/rustdoc"
DISALLOWED = {"--document-private-items", "--document-hidden-items"}

if __name__ == "__main__":
    args = sys.argv[1:]
    if any(arg.startswith("@") or arg.partition("=")[0] in DISALLOWED for arg in args):
        sys.exit("Rust sysroot documentation requires visible public items")
    os.execv(RUSTDOC, [RUSTDOC, *args])
