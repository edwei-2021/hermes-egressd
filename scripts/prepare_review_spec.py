#!/usr/bin/env python3
"""Create a transparent, independently checksummed spec-kit adaptation.

The source kit is verified and never edited. Two corrections are applied to a
new copy: the mandatory persistent-store adapter and a response-size fixture
whose previous encoded response was below its configured limit.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys


def replace_once(path: Path, old: str, new: str) -> None:
    data = path.read_text(encoding="utf-8")
    if data.count(old) != 1:
        raise RuntimeError(f"expected exactly one matching fixture in {path}")
    path.write_text(data.replace(old, new), encoding="utf-8")


def manifest(root: Path) -> None:
    entries = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name == "SHA256SUMS":
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        name = path.relative_to(root).as_posix()
        entries.append(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}")
    (root / "SHA256SUMS").write_text("\n".join(entries) + "\n", encoding="ascii")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True)
    args = parser.parse_args()
    source, dest = args.source.resolve(), args.dest.resolve()
    if dest.exists() or source == dest or source in dest.parents:
        parser.error("destination must be new and outside the original kit")
    subprocess.run([sys.executable, str(source / "run.py"), "--mode", "verify"],
                   check=True)
    shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    adapter = dest / "h1test/support.py"
    replace_once(adapter,
                 "            self.gov = core.Governor(str(self.path), self.audit, seed=20261216)",
                 "            from egressd.statestore import StateStore\n"
                 "            store = StateStore(Path(self.temp.name) / 'state',\n"
                 "                               self.audit, clock=self.clock.time)\n"
                 "            self.gov = core.Governor(str(self.path), self.audit,\n"
                 "                                     seed=20261216, store=store,\n"
                 "                                     clock=self.clock.monotonic)")

    fixture = dest / "tests_spec/test_contract_rpc.py"
    replace_once(fixture,
                 "p = candidate_policy(gate_rate=600000, gate_burst=100)\n"
                 "            p[\"server\"][\"max_response_bytes\"] = 4096",
                 "p = candidate_policy(gate_rate=600000, gate_burst=160,\n"
                 "                                 names=(\"a\", \"b\", \"c\"))\n"
                 "            p[\"server\"][\"max_response_bytes\"] = 4096")
    method = fixture.read_text(encoding="utf-8")
    start = method.index("    def test_oversized_state_response_is_bounded(self):")
    end = method.index("\n\n\nif __name__", start)
    fragment = method[start:end]
    if fragment.count('for name in ("a", "b"):') != 1:
        raise RuntimeError("unexpected oversized-response method shape")
    fragment = fragment.replace('for name in ("a", "b"):',
                                'for name in ("a", "b", "c"):')
    fragment = fragment.replace('                response = daemon.rpc("state", {})',
                                '                self.assertEqual(len(issued), 96)\n'
                                '                response = daemon.rpc("state", {})')
    fixture.write_text(method[:start] + fragment + method[end:], encoding="utf-8")

    (dest / "ADAPTATION-REVIEW.md").write_text(
        "# Transparent spec-kit adaptation\n\n"
        "Original kit passed its SHA-256 manifest verification before copying.\n"
        "1. `h1test/support.py`: supply the mandatory StateStore and distinct "
        "fake wall/monotonic clocks. Oracle assertions and seeds unchanged.\n"
        "2. `tests_spec/test_contract_rpc.py`: use three buckets/96 outstanding "
        "permits to exceed 4096 bytes. Original two-bucket response measured "
        "3506 bytes on pinned revision; revised fixture measured 5246 bytes. "
        "The `response_too_large` assertion is unchanged.\n\n"
        "Do not report this adapted run as an original-kit pass.\n",
        encoding="utf-8")
    manifest(dest)
    subprocess.run([sys.executable, str(dest / "run.py"), "--mode", "verify"],
                   check=True)
    print(f"Adapted copy: {dest}")


if __name__ == "__main__":
    main()
