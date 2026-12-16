"""Verify the distributed test files before trusting a self-check result."""
from __future__ import annotations

import hashlib
from pathlib import Path


def verify(root: Path, manifest: Path | None = None) -> list[str]:
    """Return diagnostics, rather than stopping at the first altered file.

    The manifest excludes itself. It detects accidental package corruption;
    it is not a cryptographic signature against an adversary who can replace
    both the test files and the manifest.
    """
    manifest = manifest or root / "SHA256SUMS"
    if not manifest.is_file():
        return ["missing SHA256SUMS"]
    errors = []
    expected = {}
    for line in manifest.read_text(encoding="ascii").splitlines():
        try:
            digest, relative = line.split("  ", 1)
            path = Path(relative)
            if (len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                    or path.is_absolute() or ".." in path.parts or path.as_posix() == "SHA256SUMS"
                    or relative in expected):
                raise ValueError("invalid manifest entry")
            expected[relative] = digest
        except ValueError:
            errors.append(f"invalid manifest line: {line!r}")
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*")
              if p.is_file() and "__pycache__" not in p.parts
              and p.name != "SHA256SUMS" and not p.name.endswith(".pyc")}
    for missing in sorted(set(expected) - actual):
        errors.append(f"missing file: {missing}")
    for extra in sorted(actual - set(expected)):
        errors.append(f"unlisted file: {extra}")
    for relative in sorted(set(expected) & actual):
        observed = hashlib.sha256((root / relative).read_bytes()).hexdigest()
        if observed != expected[relative]:
            errors.append(f"checksum mismatch: {relative}")
    return errors
