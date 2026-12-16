"""Black-box helpers for the consolidated l0.2 candidate contract.

Every temporary policy, UDS socket, journal and fault file is created in a
TemporaryDirectory outside the target checkout. No helper patches source in
the repository. `Daemon` in the earlier kit owns process startup/shutdown;
this module adds only public-RPC polling and test-policy construction.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import yaml

from h1test.support import policy


def candidate_policy(*, gate_rate=1, gate_burst=1, waiter_total=4,
                     waiter_bucket=2, workers=None, connections=64,
                     names=("a", "b")) -> dict:
    """Make small explicit resource limits; no implicit production defaults.

    One-minute refill gaps make it possible to assert queue occupancy without
    relying on sub-millisecond real-clock scheduling. Tests that measure a
    refill override `gate_rate` locally.
    """

    p = policy(gate_rate, gate_burst)
    template = p["buckets"]["a"]
    p["buckets"] = {name: dict(template) for name in names}
    p["egress_gate"].update(max_waiters_total=waiter_total,
                            max_waiters_per_bucket=waiter_bucket)
    p["server"] = {"max_workers": workers or waiter_total + 24,
                   "max_connections": connections,
                   "line_read_timeout_s": 5,
                   "max_request_bytes": 65536,
                   "max_response_bytes": 1048576}
    return p


def wait_until(predicate, *, timeout=3.0, interval=0.02, label="predicate"):
    """Bounded polling: a missing feature fails with context instead of hanging."""

    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            last = predicate()
            if last:
                return last
        except (OSError, KeyError, ValueError, AssertionError) as exc:
            last = repr(exc)
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {label}; last={last!r}")


def waiters(daemon) -> int:
    """Use the public gate_state RPC as the synchronization point."""

    state = daemon.result("gate_state")
    return int(state["waiters_total"])


def write_policy(path: Path, value: dict) -> None:
    """Atomic replace triggers mtime-based hot reload without partial YAML."""

    replacement = path.with_suffix(".new")
    replacement.write_text(yaml.safe_dump(value, sort_keys=True), encoding="utf-8")
    os.replace(replacement, path)


def start_invalid(root: Path, value: dict, *, state_dir="state") -> tuple[int, str]:
    """Run a policy that must exit before it creates serving sockets."""

    repo = os.environ["HERMES_REPO"]
    root.mkdir(parents=True, exist_ok=True)
    config = root / "policy.yaml"
    config.write_text(yaml.safe_dump(value), encoding="utf-8")
    env = dict(os.environ,
               PYTHONPATH=repo + os.pathsep + os.environ.get("PYTHONPATH", ""),
               PYTHONDONTWRITEBYTECODE="1")
    command = [sys.executable, "-m", "egressd", "--socket", str(root / "bad.sock"),
               "--policy", str(config), "--audit", str(root / "audit.jsonl"),
               "--state-dir", str(root / state_dir) if state_dir else ""]
    try:
        result = subprocess.run(command, cwd=repo, env=env, capture_output=True,
                                text=True, timeout=6, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AssertionError("invalid policy started a long-lived server") from exc
    assert not (root / "bad.sock").exists(), "invalid daemon created data UDS"
    return result.returncode, result.stderr


def read_events(state_dir: Path) -> list[dict]:
    """Read complete JSONL records for fault/replay assertions only."""

    journal = state_dir / "journal.jsonl"
    if not journal.exists():
        return []
    return [json.loads(line) for line in journal.read_text().splitlines()
            if line.strip()]
