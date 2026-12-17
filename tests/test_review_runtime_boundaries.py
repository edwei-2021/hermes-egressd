"""Focused red/green regressions for hermes-egressd L0, main 09d35c1.

Drop this file into the repository's tests/ directory, or run it from any
location with PYTHONPATH set to the repository root. It does not edit the repo,
contact the network, or start a daemon. The two negative cases are expected to
FAIL on the reviewed commit; they should PASS after the Hermes fixes.

These cases establish a narrow contract. The Hermes Agent should also run real
AF_UNIX admission, pipeline, and queue saturation tests on Linux/WSL; an
in-process test cannot prove resource reservations in the live selector.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

from egressd.audit import AuditLog
from egressd.core import Governor
from egressd.server import Daemon
from egressd.statestore import StateStore


def _policy(server=None):
    """Minimal legal disabled-gate policy; absence of server selects 64/128."""
    value = {
        "version": 1,
        "domains": {},
        "buckets": {
            "a": {"rate_per_min": 1, "burst": 1,
                  "concurrency": 1, "daily": 1000}
        },
    }
    if server is not None:
        value["server"] = server
    return value


def _enable_file(path, previous_mtime, value):
    """Give the reload a distinct mtime on filesystems with coarse timestamps."""
    value["egress_gate"] = {"rate_per_min": 1, "burst": 1}
    path.write_text(json.dumps(value), encoding="utf-8")
    next_mtime = previous_mtime + 1_000_000_000
    os.utime(path, ns=(next_mtime, next_mtime))


def _start_governor(tmp_path, value):
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(value), encoding="utf-8")
    audit = AuditLog(str(tmp_path / "audit.jsonl"))
    store = StateStore(str(tmp_path / "state"), audit)
    governor = Governor(str(policy_path), audit, store=store)
    return policy_path, audit, store, governor


def _stop_governor(audit, store, governor):
    governor._reaper_stop.set()
    governor._reaper.join(timeout=2)
    store.close()
    audit.close()


def test_hot_enable_rejected_when_started_with_small_defaults(tmp_path):
    """A policy default may grow on reload, but the daemon pools cannot grow.

    SPEC §6.7.2 requires restart_required while the old policy and epoch stay
    intact. On 09d35c1, this test fails: the gate becomes enabled with 256
    waiters while the server initialized from 64/128 still has 48 acquire
    workers. No real socket is needed to observe the admission mistake.
    """
    value = _policy()
    path, audit, store, gov = _start_governor(tmp_path, value)
    try:
        before = gov.gate.epoch
        assert gov.policy["server"]["max_workers"] == 64
        _enable_file(path, gov._mtime, value)
        gov.reload_if_changed()
        assert not gov.gate.enabled
        assert gov.gate.epoch == before
        assert gov.policy["server"]["max_workers"] == 64
        records = [json.loads(line) for line in
                   (tmp_path / "audit.jsonl").read_text().splitlines()]
        assert any(rec.get("event") == "policy_reload_failed" and
                   rec.get("code") == "restart_required" for rec in records)
    finally:
        _stop_governor(audit, store, gov)


def test_hot_enable_allowed_with_reserved_capacity(tmp_path):
    """Explicit 280/640 resource reservation can serve the default 256 waiters.

    The proposed guard should preserve this valid deployment migration.
    """
    value = _policy({"max_workers": 280, "max_connections": 640})
    path, audit, store, gov = _start_governor(tmp_path, value)
    try:
        _enable_file(path, gov._mtime, value)
        gov.reload_if_changed()
        assert gov.gate.enabled
        assert gov.policy["server"]["max_workers"] == 280
        assert gov.policy["server"]["max_connections"] == 640
        assert gov.policy["egress_gate"]["max_waiters_total"] == 256
    finally:
        _stop_governor(audit, store, gov)


class _MemorySocket:
    """A deterministic recv stream with the same maximum-chunk behavior."""

    def __init__(self, data):
        self.remaining = data

    def recv(self, count):
        chunk, self.remaining = (self.remaining[:count],
                                 self.remaining[count:])
        return chunk


class _ReadHarness:
    """Only the collaborators used by the real Daemon._pump_read method."""

    max_req = 65536
    line_to = 5.0

    def __init__(self):
        self.dispatched = []
        self.responses = []

    def _dispatch(self, conn, line):
        self.dispatched.append(line)
        conn.inflight = True  # The first RPC has not yet sent its response.

    def _respond(self, conn, response):
        self.responses.append(response)

    def _close(self, conn):
        conn.closed = True


def test_pipelined_valid_frames_are_not_one_oversized_frame():
    """One in-flight request must pause reads; each frame has its own limit.

    1,800 valid 39-byte health frames exceed 65,536 bytes in aggregate.
    The first recv dispatches exactly one frame. A second call to the actual
    read method must not misclassify the buffered tail as a single bad frame.
    On 09d35c1 it emits bad_request and closes the connection.
    """
    frame = b'{"id":1,"method":"health","params":{}}\n'
    assert len(frame) < _ReadHarness.max_req
    conn = SimpleNamespace(sock=_MemorySocket(frame * 1800), buf=b"",
                           inflight=False, close_after=False, closed=False)
    daemon = _ReadHarness()
    Daemon._pump_read(daemon, conn)
    assert daemon.dispatched == [frame[:-1]]
    Daemon._pump_read(daemon, conn)
    assert daemon.responses == []
    assert not conn.close_after
