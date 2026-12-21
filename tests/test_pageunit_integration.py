"""L0 page-unit contract tests against the actual Governor and CDP gate.

Run independently: python -m unittest discover -s tests -p 'test_pageunit_integration.py' -v
All requests are synthetic CDP events. No external site or Chromium is needed.
The randomized trace has a fixed seed and checks the accounting invariants
after every operation, so a failure reproduces from the recorded step.
"""
import asyncio
import random
import tempfile
import unittest
from pathlib import Path

import yaml

from egressd.core import Governor
from egressd.statestore import StateStore
from egressd_sidecar.browser_gate import BrowserGate
from egressd_sidecar.cdp import ManagedBrowser, _Target
from egressd_sidecar.governor import Grant, GovernorDenied
from egressd_sidecar.ledger import PairingLedger


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class Audit:
    def __init__(self):
        self.events = []

    def emit(self, name, **fields):
        self.events.append((name, fields))


def policy(**overrides):
    page = {"rate_per_min": 60, "burst": 3, "concurrency": 2,
            "daily": 50, "unit": "page", "page_hard_cap": 9,
            "child_inflight_cap": 2, "page_lease_s": 10,
            "max_page_waiters": 5, "protected": True}
    page.update(overrides)
    return {"version": 1, "lease_s": 8,
            "buckets": {"site": page}, "domains": {"site.test": "site"}}


class GovernorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump(policy()), encoding="utf-8")
        self.clock = Clock()
        self.audit = Audit()
        self.g = Governor(str(self.path), self.audit, clock=self.clock)
        self.addCleanup(self.g._reaper_stop.set)

    def acquire(self, phase, page="p", context="ctx", target="tab",
                cap=None, timeout=0):
        return self.g.acquire("site", "get", timeout_s=timeout,
                              host="site.test", phase=phase,
                              page_id=page, context_id=context,
                              top_target_id=target, page_capability=cap)

    def test_page_credit_daily_owner_and_close(self):
        first = self.acquire("page_open")["permit"]
        cap = first["page_capability"]
        self.assertEqual(self.g.state_snapshot("site")["tokens"], 2)
        self.g.complete(first["permit_id"], {"http_status": 200})
        self.assertEqual(self.g.state_snapshot("site")["concurrency"]["in_use"], 1)
        child = self.acquire("page_subresource", cap=cap)["permit"]
        self.assertEqual(self.g.state_snapshot("site")["tokens"], 2)
        self.assertEqual(self.g.state_snapshot("site")["daily"]["used"], 2)
        self.assertEqual(self.acquire("page_subresource", context="other", cap=cap)
                         ["deny"]["reason"], "page_owner_mismatch")
        self.assertTrue(self.g.page_control("close", "site", "p", "ctx", "tab", cap)["ok"])
        self.assertEqual(self.acquire("page_subresource", cap=cap)["deny"]["reason"],
                         "page_expired")
        self.assertEqual(self.g.state_snapshot("site")["pages_open"], 1)
        self.g.complete(child["permit_id"], {"http_status": 200})
        self.assertEqual(self.g.state_snapshot("site")["pages_open"], 0)

    def test_child_queue_wakes_without_token_or_refund(self):
        first = self.acquire("page_open")["permit"]
        cap = first["page_capability"]
        a = self.acquire("page_subresource", cap=cap)["permit"]
        b = self.acquire("page_subresource", cap=cap)["permit"]
        import threading
        result = []
        worker = threading.Thread(target=lambda: result.append(
            self.acquire("page_subresource", cap=cap, timeout=2)))
        worker.start()
        try:
            import time
            until = time.monotonic() + 2
            while self.g.waiters_total == 0 and time.monotonic() < until:
                time.sleep(.005)
            self.assertEqual(self.g.waiters_total, 1)
            token = self.g.state_snapshot("site")["tokens"]
            self.g.complete(a["permit_id"], {"http_status": 200})
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertIn("permit", result[0])
            self.assertEqual(self.g.state_snapshot("site")["tokens"], token)
            self.assertEqual(self.g.state_snapshot("site")["daily"]["used"], 4)
        finally:
            for p in (first, b):
                self.g.complete(p["permit_id"], {"http_status": 200})
            if result and "permit" in result[0]:
                self.g.complete(result[0]["permit"]["permit_id"], {"http_status": 200})

    def test_randomized_accounting_oracle(self):
        rng = random.Random(20261221)
        pages = {}
        permits = {}
        opens = 0
        for step in range(240):
            choice = rng.choice(("open", "child", "settle", "close", "tick"))
            if choice == "open":
                page = f"p{step}"
                result = self.acquire("page_open", page=page)
                if "permit" in result:
                    pages[page] = result["permit"]["page_capability"]
                    permits[result["permit"]["permit_id"]] = page
                    opens += 1
            elif choice == "child" and pages:
                page = rng.choice(list(pages))
                result = self.acquire("page_subresource", page=page,
                                      cap=pages[page])
                if "permit" in result:
                    permits[result["permit"]["permit_id"]] = page
            elif choice == "settle" and permits:
                pid = rng.choice(list(permits))
                self.g.complete(pid, {"http_status": 200})
                permits.pop(pid)
            elif choice == "close" and pages:
                page = rng.choice(list(pages))
                self.g.page_control("close", "site", page, "ctx", "tab",
                                    pages.pop(page))
            else:
                self.clock.now += rng.random() * .8
            state = self.g.state_snapshot("site")
            book = self.g.state["site"].page_book
            self.assertEqual(state["pages_open"], len(book.pages), step)
            self.assertEqual(state["concurrency"]["in_use"], book.slots_used,
                             step)
            self.assertLessEqual(book.slots_used, 2, step)
            self.assertEqual(state["daily"]["used"], state["counters"]["acquired"],
                             step)
            self.assertGreaterEqual(state["tokens"], 0, step)
            self.assertLessEqual(state["tokens"], 3, step)
        self.assertGreater(opens, 0)

    def test_restart_keeps_spend_but_invalidates_page_capability(self):
        # StateStore is the production journal, with a real snapshot/replay.
        self.g._reaper_stop.set()
        self.g = Governor(str(self.path), self.audit, clock=self.clock,
                          store=StateStore(Path(self.tmp.name) / "state", self.audit))
        first = self.acquire("page_open")["permit"]
        cap = first["page_capability"]
        daily = self.g.state_snapshot("site")["daily"]["used"]
        self.g._reaper_stop.set()
        self.g.store.close()
        replay = Governor(str(self.path), self.audit, clock=self.clock,
                          store=StateStore(Path(self.tmp.name) / "state", self.audit))
        try:
            self.assertEqual(replay.state_snapshot("site")["daily"]["used"], daily)
            self.assertEqual(replay.state_snapshot("site")["pages_open"], 0)
            denied = replay.acquire("site", "get", host="site.test",
                                    phase="page_subresource", page_id="p",
                                    context_id="ctx", top_target_id="tab",
                                    page_capability=cap)
            self.assertEqual(denied["deny"]["reason"], "unknown_page")
        finally:
            replay._reaper_stop.set()
            replay.store.close()

    def test_global_gate_charges_every_request_while_bucket_charges_page(self):
        self.g._reaper_stop.set()
        p = policy()
        p["egress_gate"] = {"rate_per_min": 1, "burst": 2}
        self.path.write_text(yaml.safe_dump(p), encoding="utf-8")
        governed = Governor(str(self.path), self.audit, clock=self.clock,
                            store=StateStore(Path(self.tmp.name) / "gate", self.audit))
        try:
            first = governed.acquire("site", "get", host="site.test",
                                     phase="page_open", page_id="one",
                                     context_id="ctx", top_target_id="tab")["permit"]
            args = dict(host="site.test", phase="page_subresource",
                        page_id="one", context_id="ctx", top_target_id="tab",
                        page_capability=first["page_capability"])
            child = governed.acquire("site", "get", **args)["permit"]
            denied = governed.acquire("site", "get", **args)
            self.assertEqual(denied["deny"]["reason"], "global_rate_exhausted")
            self.assertEqual(governed.state_snapshot("site")["tokens"], 2)
            self.assertEqual(governed.state_snapshot("site")["daily"]["used"], 2)
            self.assertEqual(governed.gate_state()["tokens"], 0)
            governed.complete(child["permit_id"], {"http_status": 200})
            governed.complete(first["permit_id"], {"http_status": 200})
        finally:
            governed._reaper_stop.set()
            governed.store.close()


class FakeConnection:
    def __init__(self):
        self.commands = []

    async def send(self, method, params=None, session_id=None, **kwargs):
        self.commands.append((method, params, session_id))
        return {}


class DirectGovernor:
    """The real Governor behind the same async methods as the UDS client."""
    def __init__(self, core):
        self.core = core

    async def bucket_for(self, url):
        return "site"

    async def page_enabled(self, bucket):
        return self.core.state_snapshot(bucket)["policy"].get("unit") == "page"

    async def acquire(self, bucket, op, trace_id, timeout_s=0, host=None,
                      **page_fields):
        answer = self.core.acquire(bucket, op, timeout_s, trace_id, host,
                                   **page_fields)
        if "deny" in answer:
            raise GovernorDenied(answer["deny"]["reason"])
        p = answer["permit"]
        return Grant(p["permit_id"], bucket, p["lease_s"],
                     p.get("page_capability"))

    async def complete(self, grant, *, status=None, error=None):
        self.core.complete(grant.permit_id,
                           {"http_status": status} if status else None, error)

    async def page_control(self, action, **fields):
        self.core.page_control(action, fields["bucket"], fields["page_id"],
                               fields["context_id"], fields["top_target_id"],
                               fields["page_capability"])


class CDPFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump(policy()), encoding="utf-8")
        self.core = Governor(str(self.path), Audit())
        self.conn = FakeConnection()
        self.gov = DirectGovernor(self.core)
        self.ledger = PairingLedger(self.gov)
        self.browser = ManagedBrowser(self.conn, None, BrowserGate(self.ledger),
                                      None, page_unit=True)
        self.browser.bctx_to_context["browser_ctx"] = "ctx"
        self.browser._targets["sid"] = _Target("sid", "browser_ctx", "tab", "page")
        self.browser._pages.attach("sid", "tab", "page", "ctx",
                                   main_frame_id="main")

    async def asyncTearDown(self):
        self.core._reaper_stop.set()
        self.tmp.cleanup()

    def event(self, rid, url="https://site.test/a", kind="Document"):
        return {"requestId": rid, "networkId": rid, "frameId": "main",
                "resourceType": kind, "request": {"url": url, "method": "GET"}}

    async def test_same_address_repeated_and_child_use_one_token(self):
        for rid, kind in (("main", "Document"), ("again", "Document"),
                          ("image", "Image")):
            await self.browser._on_paused(self.event(rid, kind=kind), "sid")
            self.assertEqual(self.conn.commands[-1][0], "Fetch.continueRequest")
            await self.browser.gate.on_finished(("sid", rid), 200)
        state = self.core.state_snapshot("site")
        self.assertEqual((state["daily"]["used"], state["tokens"],
                          state["pages_open"]), (3, 2, 1))
        await self.browser._close_page(next(iter(self.browser._page_meta)))
        self.assertEqual(self.core.state_snapshot("site")["pages_open"], 0)

    async def test_main_failure_blocks_children(self):
        # Exhaust daily credits before the document arrives. No child permit
        # may be issued from a failed page epoch.
        self.core.state["site"].daily_used = 50
        await self.browser._on_paused(self.event("main"), "sid")
        await self.browser._on_paused(self.event("image", kind="Image"), "sid")
        self.assertEqual([m for m, _, _ in self.conn.commands],
                         ["Fetch.failRequest", "Fetch.failRequest"])
        self.assertEqual(self.core.state_snapshot("site")["pages_open"], 0)

    async def test_same_bucket_redirect_uses_current_page(self):
        main = self.event("first", "https://site.test/a")
        main["networkId"] = "network"
        await self.browser._on_paused(main, "sid")
        self.browser._status[("sid", "first")] = 302
        redirected = self.event("second", "https://site.test/b")
        redirected.update(networkId="network", redirectedRequestId="first")
        await self.browser._on_paused(redirected, "sid")
        await self.browser.gate.on_finished(("sid", "second"), 200)
        state = self.core.state_snapshot("site")
        self.assertAlmostEqual(state["tokens"], 2, delta=.1)
        self.assertEqual((state["daily"]["used"], state["pages_open"]), (2, 1))

    async def test_changed_main_address_opens_next_page(self):
        await self.browser._on_paused(self.event("first"), "sid")
        await self.browser.gate.on_finished(("sid", "first"), 200)
        await self.browser._on_within_document(
            {"frameId": "main", "url": "https://site.test/b"}, "sid")
        self.assertEqual(self.core.state_snapshot("site")["pages_open"], 0)
        await self.browser._on_paused(
            self.event("next", "https://site.test/api", "XHR"), "sid")
        await self.browser.gate.on_finished(("sid", "next"), 200)
        state = self.core.state_snapshot("site")
        self.assertAlmostEqual(state["tokens"], 1, delta=.1)
        self.assertEqual((state["daily"]["used"], state["pages_open"]), (2, 1))

    async def test_child_429_trips_existing_breaker(self):
        await self.browser._on_paused(self.event("main"), "sid")
        await self.browser.gate.on_finished(("sid", "main"), 200)
        for rid in ("bad1", "bad2"):
            await self.browser._on_paused(self.event(rid, kind="Image"), "sid")
            await self.browser.gate.on_finished(("sid", rid), 429)
        await self.browser._on_paused(self.event("blocked", kind="Image"), "sid")
        self.assertEqual(self.conn.commands[-1][0], "Fetch.failRequest")
        self.assertEqual(self.core.state_snapshot("site")["daily"]["used"], 3)

    async def test_failed_page_close_remains_retryable_and_degraded(self):
        await self.browser._on_paused(self.event("main"), "sid")
        await self.browser.gate.on_finished(("sid", "main"), 200)
        page_id = next(iter(self.browser._page_meta))
        original = self.gov.page_control
        calls = 0

        async def flaky(action, **fields):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("temporary UDS failure")
            return await original(action, **fields)

        self.gov.page_control = flaky
        await self.browser._close_page(page_id)
        self.assertTrue(self.browser.diagnostic_status()["page_degraded"])
        self.assertIn(page_id, self.browser._pending_closes)
        self.assertEqual(self.core.state_snapshot("site")["pages_open"], 1)
        await self.browser._expire_once()
        self.assertNotIn(page_id, self.browser._pending_closes)
        self.assertEqual(self.core.state_snapshot("site")["pages_open"], 0)


if __name__ == "__main__":
    unittest.main()
