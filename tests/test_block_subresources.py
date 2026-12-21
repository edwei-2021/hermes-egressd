"""Client-declared subresource blocking: no permit, no billing, no deny.

Blocking is a client-side declaration (block_resource_types) enforced at the
front of Fetch interception. A blocked request never leaves the browser, so
the ledger must not see it at all: daily, child slots, and deny counters stay
untouched. Documents are never blocked even if listed (blocking the page body
is self-harm, not savings). Synthetic CDP events only — no Chromium, no site.

Run: python -m unittest discover -s tests -p 'test_block_subresources.py' -v
"""
import tempfile
import unittest
from pathlib import Path

import yaml

from egressd.core import Governor
from egressd_sidecar.browser_gate import BrowserGate
from egressd_sidecar.cdp import ManagedBrowser, _Target
from egressd_sidecar.governor import Grant, GovernorDenied
from egressd_sidecar.ledger import PairingLedger


class Audit:
    def __init__(self):
        self.events = []

    def emit(self, name, **fields):
        self.events.append((name, fields))


class FakeConnection:
    def __init__(self):
        self.commands = []

    async def send(self, method, params=None, session_id=None, **kwargs):
        self.commands.append((method, params, session_id))
        return {}


class DirectGovernor:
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


class BlockFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump({
            "version": 1, "lease_s": 8,
            "buckets": {"site": {
                "rate_per_min": 60, "burst": 3, "concurrency": 2,
                "daily": 50, "unit": "page", "page_hard_cap": 9,
                "child_inflight_cap": 2, "page_lease_s": 10,
                "max_page_waiters": 5, "protected": True}},
            "domains": {"site.test": "site"}}), encoding="utf-8")
        self.core = Governor(str(self.path), Audit())
        self.addCleanup(self.core._reaper_stop.set)
        self.conn = FakeConnection()
        self.ledger = PairingLedger(DirectGovernor(self.core))  # type: ignore[arg-type]
        self.logs = []

    async def _browser(self, block=None):
        mb = ManagedBrowser(self.conn, None,  # type: ignore[arg-type]
                            BrowserGate(self.ledger), None,
                            page_unit=True, block_resource_types=block,
                            log=lambda ev, **f: self.logs.append((ev, f)))
        mb.bctx_to_context["browser_ctx"] = "ctx"
        mb._targets["sid"] = _Target("sid", "browser_ctx", "tab", "page")
        mb._pages.attach("sid", "tab", "page", "ctx", main_frame_id="main")
        return mb

    def event(self, rid, url="https://site.test/a", kind="Document"):
        return {"requestId": rid, "networkId": rid, "frameId": "main",
                "resourceType": kind, "request": {"url": url, "method": "GET"}}

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_blocked_child_never_touches_the_ledger(self):
        mb = await self._browser(block=("Image", "Font", "Media"))
        await mb._on_paused(self.event("main"), "sid")
        self.assertEqual(self.conn.commands[-1][0], "Fetch.continueRequest")
        for rid, kind in (("img", "Image"), ("woff", "Font"), ("mp4", "Media")):
            await mb._on_paused(self.event(rid, kind=kind), "sid")
            method, params, _sid = self.conn.commands[-1]
            self.assertEqual(method, "Fetch.failRequest")
            self.assertEqual(params["errorReason"], "BlockedByClient")
        state = self.core.state_snapshot("site")
        self.assertEqual(state["daily"]["used"], 1)      # 只有 document
        self.assertEqual(mb.blocked_count, 3)
        self.assertEqual(state["counters"]["denied"], 0)  # 擋≠deny，兩本帳
        self.assertEqual(sum(1 for ev, _ in self.logs
                             if ev == "subresource_blocked"), 3)

    async def test_document_is_never_blocked(self):
        mb = await self._browser(block=("Image", "Document"))
        await mb._on_paused(self.event("main"), "sid")
        self.assertEqual(self.conn.commands[-1][0], "Fetch.continueRequest")
        self.assertEqual(mb.blocked_count, 0)
        self.assertEqual(self.core.state_snapshot("site")["daily"]["used"], 1)

    async def test_default_off_is_byte_identical(self):
        mb = await self._browser(block=None)
        await mb._on_paused(self.event("main"), "sid")
        await mb._on_paused(self.event("img", kind="Image"), "sid")
        self.assertEqual([m for m, _, _ in self.conn.commands],
                         ["Fetch.continueRequest", "Fetch.continueRequest"])
        self.assertEqual(self.core.state_snapshot("site")["daily"]["used"], 2)


if __name__ == "__main__":
    unittest.main()
