"""Verify this archive's sources and run the local, network-free self-tests."""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parent
    manifest = root / "SHA256SUMS"
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, relative = line.split("  ", 1)
        source = root / relative
        if source.resolve().is_relative_to(root) is False or not source.is_file():
            raise RuntimeError(f"missing or unsafe path: {relative}")
        actual = hashlib.sha256(source.read_bytes()).hexdigest()
        if actual != digest:
            raise RuntimeError(f"checksum mismatch: {relative}")
    print("SHA256 manifest: PASS", flush=True)
    env = dict(os.environ, PYTHONPATH=str(root))
    command = [sys.executable, "-m", "unittest", "discover", "-s",
               str(root / "tests"), "-v"]
    return subprocess.run(command, cwd=root, env=env, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
