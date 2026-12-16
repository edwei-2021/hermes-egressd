#!/usr/bin/env python3
"""Run independent H1-05 verification without modifying the target repo.

Examples:
    python run.py --mode selfcheck
    python run.py --mode baseline --repo /path/to/hermes-egressd
    python run.py --mode spec --repo /path/to/hermes-egressd
    python run.py --mode all --repo /path/to/hermes-egressd

Exit 0: all selected stages green. Exit 1: at least one test stage red.
Exit 2: bad arguments. Exit 3: test package integrity failure. `all` runs
every stage even after a red one and writes machine-readable stage results.
Specification-only Hermes revisions are expected red in H1 stages.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from h1test.integrity import verify

ROOT = Path(__file__).resolve().parent
SPEC_ONLY_SHA = "bb1172ea7976c2ed4c6f53af30fe39b97425dc95"


def execute(name: str, argv: list[str], env: dict[str, str]) -> dict:
    """Never hide a failing stage; retain its exit code and elapsed time."""
    print(f"\n[{name}] + {' '.join(argv)}", flush=True)
    started = time.monotonic()
    code = subprocess.run(argv, cwd=ROOT, env=env, check=False).returncode
    result = {"stage": name, "returncode": code,
              "elapsed_s": round(time.monotonic() - started, 3)}
    print(f"[{name}] {'PASS' if code == 0 else 'FAIL'} ({result['elapsed_s']}s)",
          flush=True)
    return result


def discover(directory: str) -> list[str]:
    # unittest discovery exposes each test and traceback in the terminal.
    return [sys.executable, "-m", "unittest", "discover", "-s",
            str(ROOT / directory), "-p", "test_*.py", "-v"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("verify", "selfcheck", "baseline",
                                           "legacy", "spec", "all"), default="all")
    parser.add_argument("--repo", type=Path,
                        help="separate Hermes checkout for baseline/legacy/spec/all")
    parser.add_argument("--seed", type=int, default=20261216,
                        help="legacy suite seed; consolidated model always runs both fixed seeds")
    parser.add_argument("--report", type=Path, default=ROOT.parent / "h1-test-results" / "report.json",
                        help="JSON stage report, written outside the integrity-checked kit")
    args = parser.parse_args(argv)

    errors = verify(ROOT)
    if errors:
        for error in errors:
            print(f"PACKAGE INTEGRITY FAILURE: {error}", file=sys.stderr)
        return 3
    print("Package SHA-256 manifest: PASS", flush=True)
    if args.mode == "verify":
        return 0

    env = dict(os.environ)
    env["HERMES_TEST_SEED"] = str(args.seed)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HERMES_FAILURE_DIR"] = str(args.report.parent / "failures")
    repo = None
    revision = "none"
    if args.mode in ("baseline", "legacy", "spec", "all"):
        if args.repo is None or not args.repo.is_dir():
            parser.error("--repo must be an existing Hermes checkout")
        repo = args.repo.resolve()
        env["HERMES_REPO"] = str(repo)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=False)
        revision = head.stdout.strip() if head.returncode == 0 else "unknown"
        print(f"Repository: {repo}; HEAD: {revision}", flush=True)
        print(f"Reviewed spec-only SHA: {SPEC_ONLY_SHA}", flush=True)
        env["PYTHONPATH"] = os.pathsep.join((str(ROOT), str(repo),
                                             env.get("PYTHONPATH", "")))
    else:
        env["PYTHONPATH"] = os.pathsep.join((str(ROOT),
                                             env.get("PYTHONPATH", "")))
    print(f"Python: {sys.version.split()[0]}; fixed model seeds: 0x1A05, 0xD2A7",
          flush=True)

    planned = []
    if args.mode in ("selfcheck", "all"):
        planned.append(("selfcheck", discover("tests_self")))
    if args.mode in ("baseline", "all"):
        planned.extend([
            ("repository", [sys.executable, "-m", "pytest", "-q", "-p",
                            "no:cacheprovider", str(repo / "tests")]),
            ("independent_l0", discover("l0_tests")),
        ])
    if args.mode in ("legacy", "all"):
        planned.append(("partial_h1_legacy", discover("tests_gate")))
    if args.mode in ("spec", "all"):
        planned.append(("consolidated_h1", discover("tests_spec")))

    results = [execute(name, command, env) for name, command in planned]
    report = {"repo": str(repo) if repo else None, "revision": revision,
              "python": sys.version.split()[0], "mode": args.mode,
              "legacy_seed": args.seed, "model_seeds": [0x1A05, 0xD2A7],
              "manifest": "pass", "stages": results,
              "all_passed": all(item["returncode"] == 0 for item in results)}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"\nReport: {args.report}", flush=True)
    for item in results:
        print(f"  {item['stage']}: exit {item['returncode']}", flush=True)
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
