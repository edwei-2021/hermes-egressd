"""Independent page-unit contract probes for hermes-egressd@58a9608.

No network, browser, pytest plugin, or application-layer import is required.
Run with `python -m pytest tests/test_external_pageunit_review.py -q`.
The seed is fixed; each random operation checks invariants immediately.
The one known failing contract is marked xfail with a narrow explanation.
"""
from __future__ import annotations

import json
import random
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from egressd.core import Governor, RpcError
from egressd.statestore import StateStore
from egressd_sidecar.pageunit_classifier import Classifier, canonical_main_url


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Audit:
    def __init__(self):
        self.events = []

    def emit(self, event, **fields):
        self.events.append((event, fields))


def policy(*, unit="page", cap=4, child_cap=2, concurrency=3,
           burst=20, daily=1000, lease=10):
    bucket = {"rate_per_min": .0001, "burst": burst,
              "concurrency": concurrency, "daily": daily,
              "protected": True}
    if unit == "page":
        bucket.update(unit="page", page_hard_cap=cap,
                      child_inflight_cap=child_cap, page_lease_s=lease,
                      max_page_waiters=4)
    return {"version": 1, "lease_s": 8, "buckets": {"site": bucket},
            "domains": {"site.test": "site"}}


class Rig:
    def __init__(self, tmp_path, cfg=None, *, durable=False):
        self.path = Path(tmp_path) / "policy.yaml"
        self.path.write_text(yaml.safe_dump(cfg or policy()), encoding="utf-8")
        self.clock, self.audit = Clock(), Audit()
        self.dir = Path(tmp_path) / "state"
        self.gov = self.start(durable)

    def start(self, durable=False):
        store = StateStore(self.dir, self.audit) if durable else None
        return Governor(str(self.path), self.audit, clock=self.clock,
                        store=store)

    def stop(self):
        self.gov._reaper_stop.set()
        self.gov._reaper.join(timeout=1)
        self.gov.store.close()

    def acquire(self, phase, page="p", context="ctx", top="tab",
                cap=None, timeout=0):
        return self.gov.acquire(
            "site", "get", timeout_s=timeout, host="site.test",
            phase=phase, page_id=page, context_id=context,
            top_target_id=top, page_capability=cap)

    def complete(self, response, status=200):
        self.gov.complete(response["permit"]["permit_id"],
                          {"http_status": status})


@pytest.fixture
def rig(tmp_path):
    instance = Rig(tmp_path)
    try:
        yield instance
    finally:
        instance.stop()


def test_t1_capability_owner_close_replay_and_no_secret_in_audit(tmp_path):
    r = Rig(tmp_path, durable=True)
    try:
        opened = r.acquire("page_open")["permit"]
        cap = opened["page_capability"]
        r.complete({"permit": opened})
        baseline = r.gov.state_snapshot("site")
        for name, kw, expected in (
            ("wrong secret", {"cap": "x" + cap[1:]}, "invalid_page_capability"),
            ("truncated secret", {"cap": cap[:-1]}, "invalid_page_capability"),
            ("cross context", {"context": "other", "cap": cap}, "page_owner_mismatch"),
            ("cross target", {"top": "other", "cap": cap}, "page_owner_mismatch"),
            ("unknown page", {"page": "other", "cap": cap}, "unknown_page"),
        ):
            result = r.acquire("page_subresource", **kw)
            assert result["deny"]["reason"] == expected, name
            now = r.gov.state_snapshot("site")
            assert now["daily"]["used"] == baseline["daily"]["used"], name
            assert now["tokens"] == baseline["tokens"], name
        for bad in (None, 7, False):
            with pytest.raises(RpcError) as err:
                r.acquire("page_reload", cap=bad)
            assert err.value.code == "bad_params"
        rng = random.Random(121)
        for _ in range(48):
            forged = "".join(rng.choice("abcdef0123456789") for _ in range(43))
            assert forged != cap
            assert r.acquire("page_reload", cap=forged)["deny"]["reason"] \
                == "invalid_page_capability"
        assert r.gov.page_control("close", "site", "p", "ctx", "tab", cap) == {"ok": True}
        assert r.acquire("page_reload", cap=cap)["deny"]["reason"] == "unknown_page"
        assert r.gov.page_control("close", "site", "p", "ctx", "tab", cap) == {"ok": False}
        assert cap not in json.dumps(r.audit.events, ensure_ascii=False)
    finally:
        r.stop()


@pytest.mark.xfail(strict=False, reason=(
    "58a9608 complete() copies the page_open permit, including its bearer "
    "page_capability, into BucketState.closed; snapshot serializes closed"))
def test_t1_page_capability_must_not_persist_in_closed_snapshot(tmp_path):
    r = Rig(tmp_path, durable=True)
    try:
        opened = r.acquire("page_open")["permit"]
        cap = opened["page_capability"]
        r.complete({"permit": opened})
        r.gov.store.write_snapshot(r.gov, truncate_journal=False)
        written = (r.dir / "state.json").read_text(encoding="utf-8")
        written += (r.dir / "journal.jsonl").read_text(encoding="utf-8")
        assert cap not in written
    finally:
        r.stop()


def test_t2_crash_after_granted_reload_preserves_one_daily_reservation(tmp_path):
    r = Rig(tmp_path, durable=True)
    try:
        opened = r.acquire("page_open")["permit"]
        cap = opened["page_capability"]
        r.complete({"permit": opened})
        reload_grant = r.acquire("page_reload", cap=cap)["permit"]
        before = r.gov.state_snapshot("site")
        assert before["daily"]["used"] == 2
        r.stop()  # close journal only: no graceful final snapshot
        resumed = r.start(durable=True)
        r.gov = resumed
        after = resumed.state_snapshot("site")
        assert after["daily"]["used"] == 2
        assert after["pages_open"] == 0
        assert after["tokens"] <= before["tokens"] + .001
        assert r.acquire("page_subresource", cap=cap)["deny"]["reason"] == "unknown_page"
        # The old permit may settle by ID, but settlement cannot debit twice.
        resumed.complete(reload_grant["permit_id"], {"http_status": 200})
        assert resumed.state_snapshot("site")["daily"]["used"] == 2
    finally:
        r.stop()


def test_t2_crash_after_reload_validation_before_grant(tmp_path):
    r = Rig(tmp_path, durable=True)
    try:
        opened = r.acquire("page_open")["permit"]
        cap = opened["page_capability"]
        r.complete({"permit": opened})
        def crash(*_args, **_kwargs):
            raise KeyboardInterrupt("injected crash before EV_ACQ")
        r.gov._issue = crash
        with pytest.raises(KeyboardInterrupt):
            r.acquire("page_reload", cap=cap)
        r.stop()
        r.gov = r.start(durable=True)
        state = r.gov.state_snapshot("site")
        assert state["daily"]["used"] == 1
        assert state["counters"]["acquired"] == 1
        assert state["pages_open"] == 0
        assert r.acquire("page_subresource", cap=cap)["deny"]["reason"] == "unknown_page"
    finally:
        r.stop()


def test_t3_seeded_reload_storm_accounting(rig):
    rng = random.Random(20261221)
    live, outstanding = {}, []
    opens = grants = 0
    for step in range(400):
        action = rng.choice(("open", "child", "reload", "settle", "close"))
        if action == "open":
            name = f"p{step}"
            result = rig.acquire("page_open", page=name)
            if "permit" in result:
                live[name] = result["permit"]["page_capability"]
                outstanding.append(result["permit"]["permit_id"])
                opens += 1
                grants += 1
        elif action in ("child", "reload") and live:
            name = rng.choice(sorted(live))
            result = rig.acquire("page_reload" if action == "reload"
                                 else "page_subresource", page=name,
                                 cap=live[name])
            if "permit" in result:
                outstanding.append(result["permit"]["permit_id"])
                grants += 1
        elif action == "settle" and outstanding:
            pid = outstanding.pop(rng.randrange(len(outstanding)))
            rig.gov.complete(pid, {"http_status": 200})
        elif action == "close" and live:
            name = rng.choice(sorted(live))
            rig.gov.page_control("close", "site", name, "ctx", "tab",
                                 live.pop(name))
        state = rig.gov.state_snapshot("site")
        book = rig.gov.state["site"].page_book
        assert state["daily"]["used"] == grants, step
        assert state["counters"]["acquired"] == grants, step
        assert state["pages_open"] == len(book.pages), step
        assert 0 <= state["pages_open"] <= 3, step
        assert abs(state["tokens"] - (20 - opens)) < .001, step
        assert all(0 <= p.request_count <= 4 for p in book.pages.values()), step
    assert opens > 0 and grants > opens


def test_t3_parallel_reload_storm_never_creates_extra_page_slots(rig):
    first = rig.acquire("page_open")["permit"]
    cap = first["page_capability"]
    rig.complete({"permit": first})
    barrier = threading.Barrier(8)

    def reload_once(_):
        barrier.wait(timeout=3)
        return rig.acquire("page_reload", cap=cap)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reload_once, range(8)))
    granted = [r["permit"] for r in results if "permit" in r]
    state = rig.gov.state_snapshot("site")
    assert state["pages_open"] == 1
    assert state["daily"]["used"] == 1 + len(granted)
    assert state["counters"]["acquired"] == 1 + len(granted)
    assert state["tokens"] == 19
    assert len(granted) <= 2
    for permit in granted:
        rig.gov.complete(permit["permit_id"], {"http_status": 200})
    assert rig.gov.state_snapshot("site")["pages_open"] == 1


@pytest.mark.xfail(strict=False, reason=(
    "58a9608 resets request_count and audits page_document_reload before "
    "child-slot admission; a denied reload must not re-arm the cap"))
def test_t3_denied_reload_must_not_rearm_hard_cap(rig):
    first = rig.acquire("page_open")["permit"]
    cap = first["page_capability"]
    rig.complete({"permit": first})
    a = rig.acquire("page_subresource", cap=cap)["permit"]
    b = rig.acquire("page_subresource", cap=cap)["permit"]
    # cap=4, request_count=3 and both child slots occupied.
    count_before = rig.gov.state["site"].page_book.status("p")["request_count"]
    event_before = sum(n == "page_document_reload" for n, _ in rig.audit.events)
    denied = rig.acquire("page_reload", cap=cap)
    assert denied["deny"]["reason"] == "child_wait_for_slot"
    assert rig.gov.state["site"].page_book.status("p")["request_count"] == count_before
    assert sum(n == "page_document_reload" for n, _ in rig.audit.events) == event_before
    rig.complete({"permit": a})
    rig.complete({"permit": b})
    one = rig.acquire("page_subresource", cap=cap)["permit"]
    rig.complete({"permit": one})
    assert rig.acquire("page_subresource", cap=cap)["deny"]["reason"] == "page_hard_cap"


@pytest.mark.xfail(strict=False, reason=(
    "58a9608 resets request_count and audits page_document_reload before "
    "the global gate rejects a page_reload with no remaining credit"))
def test_t3_global_gate_denied_reload_must_not_rearm_cap(tmp_path):
    cfg = policy(cap=2)
    cfg["egress_gate"] = {"rate_per_min": .0001, "burst": 2}
    r = Rig(tmp_path, cfg, durable=True)
    try:
        opened = r.acquire("page_open")["permit"]
        cap = opened["page_capability"]
        r.complete({"permit": opened})
        child = r.acquire("page_subresource", cap=cap)["permit"]
        r.complete({"permit": child})
        before = r.gov.state["site"].page_book.status("p")["request_count"]
        audit_before = sum(n == "page_document_reload" for n, _ in r.audit.events)
        denied = r.acquire("page_reload", cap=cap)
        assert denied["deny"]["reason"] == "global_rate_exhausted"
        assert r.gov.state["site"].page_book.status("p")["request_count"] == before
        assert sum(n == "page_document_reload" for n, _ in r.audit.events) == audit_before
        assert r.gov.state_snapshot("site")["daily"]["used"] == 2
    finally:
        r.stop()


def test_t4_waiter_timeout_then_page_lease_expiry(tmp_path):
    r = Rig(tmp_path, policy(cap=9, child_cap=1, lease=5))
    try:
        first = r.acquire("page_open")["permit"]
        cap = first["page_capability"]
        r.complete({"permit": first})
        active = r.acquire("page_subresource", cap=cap)["permit"]
        outcome = []
        worker = threading.Thread(target=lambda: outcome.append(
            r.acquire("page_subresource", cap=cap, timeout=2)))
        worker.start()
        try:
            limit = time.monotonic() + 2
            while r.gov.waiters_total < 1 and time.monotonic() < limit:
                time.sleep(.005)
            assert r.gov.waiters_total == 1
            r.clock.now = 2.1
            with r.gov.cond:
                r.gov.cond.notify_all()
            worker.join(2)
            assert not worker.is_alive()
            assert "deny" in outcome[0]
            assert r.gov.state_snapshot("site")["daily"]["used"] == 2
            r.clock.now = 6
            assert r.gov.state_snapshot("site")["pages_open"] == 1
            r.gov.complete(active["permit_id"], {"http_status": 200})
            assert r.gov.state_snapshot("site")["pages_open"] == 0
        finally:
            if worker.is_alive():
                with r.gov.cond:
                    r.gov.cond.notify_all()
                worker.join(3)
    finally:
        r.stop()


def test_t5_legacy_request_mode_and_phase_validation(tmp_path):
    r = Rig(tmp_path, policy(unit="request", burst=5))
    try:
        first = r.gov.acquire("site", "get", host="site.test")["permit"]
        assert "page_capability" not in first
        assert r.gov.state_snapshot("site")["daily"]["used"] == 1
        assert r.gov.state_snapshot("site")["tokens"] == 4
        with pytest.raises(RpcError) as err:
            r.gov.acquire("site", "get", phase="page_reload",
                          page_id="p", context_id="ctx",
                          top_target_id="tab", page_capability="x")
        assert err.value.code == "page_unit_not_enabled"
        assert r.gov.state_snapshot("site")["daily"]["used"] == 1
        r.gov.complete(first["permit_id"], {"http_status": 200})
        second = r.gov.acquire("site", "get", host="site.test")["permit"]
        assert "page_capability" not in second
        assert r.gov.state_snapshot("site")["daily"]["used"] == 2
    finally:
        r.stop()


def test_t6_seeded_canonical_url_and_classifier_boundary():
    rng = random.Random(606)
    for i in range(200):
        scheme = rng.choice(("http", "https"))
        port = "80" if scheme == "http" else "443"
        path = f"/x{i}?q={rng.randrange(1000)}"
        a = f"{scheme.upper()}://SITE.TEST:{port}{path}#fragment"
        b = f"{scheme}://site.test{path}"
        assert canonical_main_url(a) == canonical_main_url(b)
        assert canonical_main_url(b + "#other") == canonical_main_url(b)
        with pytest.raises(ValueError):
            canonical_main_url(f"{scheme}://u:p@site.test{path}")
    assert canonical_main_url("https://bücher.test/x").startswith("https://bücher.test/")
    assert canonical_main_url("https://xn--bcher-kva.test/x").startswith(
        "https://xn--bcher-kva.test/")
    cl = Classifier()
    cl.attach("session", "target", "page", "context", main_frame_id="frame")
    event = {"requestId": "document", "frameId": "frame",
             "resourceType": "Document",
             "request": {"url": "https://site.test/x"}}
    assert cl.classify("session", event, bucket="site", page_enabled=False).phase \
        == "per_request"
    assert cl.classify("session", event, bucket="site", page_enabled=True).phase \
        == "page_open"
