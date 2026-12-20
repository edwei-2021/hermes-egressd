"""Fail CI when an optional-dependency test silently skips instead of running.

Usage: python check_diagnostic_junit.py --junit event.xml --min-tests 4
Place this check immediately after pytest writes the JUnit XML. Pytest's
exit code can be zero when all selected tests skip, so the count is a gate.
"""
from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def check(path: Path, min_tests: int) -> tuple[bool, str]:
    if min_tests < 1:
        return False, "min-tests must be positive"
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError) as exc:
        return False, f"unreadable JUnit XML: {exc}"
    if root.tag not in {"testsuites", "testsuite"}:
        return False, f"unexpected JUnit root: {root.tag}"
    cases = root.findall(".//testcase")
    skipped = sum(case.find("skipped") is not None for case in cases)
    failed = sum(case.find("failure") is not None for case in cases)
    errors = sum(case.find("error") is not None for case in cases)
    ok = len(cases) >= min_tests and skipped == failed == errors == 0
    summary = (f"diagnostic gate: executed={len(cases)}, min={min_tests}, "
               f"skipped={skipped}, failed={failed}, errors={errors}")
    return ok, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--min-tests", type=int, required=True)
    args = parser.parse_args(argv)
    ok, summary = check(args.junit, args.min_tests)
    print(summary, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
