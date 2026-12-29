"""頁相排隊預算（12-29 修）：page_open 的 on_paused 預算下限必須蓋過節拍補牌。

12-28 節拍換檔（rate 10→5 頁/分、min_gap 8~16s）後，補牌最壞等待 28s；
sidecar 舊下限 5s 必然等不到 → 分页第 2 頁 rate_exhausted 即死（tnnsinyi
回填連兩輪實證）。本測鎖預算傳播：頁相 ≥ _PAGE_PHASE_BUDGET_S；
per_request 相不受下限管（逐筆閘非頁節拍）；呼叫方更大的 acquire_timeout_s
照覆寫（max 語義）。純假件，不碰 Chromium／真站。

Run: python -m unittest discover -s tests -p 'test_pageopen_budget.py' -v
"""
import tempfile
import unittest
from pathlib import Path

import yaml

from egressd.core import Governor
from egressd_sidecar import cdp as cdp_mod
from egressd_sidecar.browser_gate import BrowserGate
from egressd_sidecar.cdp import ManagedBrowser, _Target
from egressd_sidecar.ledger import PairingLedger

from tests.test_block_subresources import (  # 共用假件（同 CI unit job）
    Audit, DirectGovernor, FakeConnection)


class BudgetPropagation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "policy.yaml"
        self.path.write_text(yaml.safe_dump({
            "version": 1, "lease_s": 8,
            "buckets": {"site": {
                "rate_per_min": 60, "burst": 3, "concurrency": 2,
                "daily": 500, "unit": "page", "page_hard_cap": 9,
                "child_inflight_cap": 2, "page_lease_s": 10,
                "max_page_waiters": 5, "protected": True}},
            "domains": {"site.test": "site"}}), encoding="utf-8")
        self.core = Governor(str(self.path), Audit())
        self.addCleanup(self.core._reaper_stop.set)
        self.conn = FakeConnection()
        self.ledger = PairingLedger(DirectGovernor(self.core))  # type: ignore[arg-type]
        inner = BrowserGate(self.ledger)

        class SpyGate:
            def __init__(self, real, owner):
                self._real = real
                self._owner = owner

            def __getattr__(self, name):      # ledger 等屬性全代理（classify 要用）
                return getattr(self._real, name)

            async def on_paused(self, request, *, timeout_s=0.0, **kw):
                self._owner.timeouts.append(
                    (getattr(request, "phase", "per_request"), timeout_s))
                return await self._real.on_paused(request, timeout_s=timeout_s, **kw)

        self.spy = SpyGate(inner, self)
        self.timeouts = []
        self.logs = []

    async def _browser(self, acquire_timeout_s=0.0):
        mb = ManagedBrowser(self.conn, None,  # type: ignore[arg-type]
                            self.spy, None,  # type: ignore[arg-type]
                            page_unit=True, acquire_timeout_s=acquire_timeout_s,
                            log=lambda ev, **f: self.logs.append((ev, f)))
        mb.bctx_to_context["browser_ctx"] = "ctx"
        mb._targets["sid"] = _Target("sid", "browser_ctx", "tab", "page")
        mb._pages.attach("sid", "tab", "page", "ctx", main_frame_id="main")
        return mb

    @staticmethod
    def event(rid, url="https://site.test/a", kind="Document"):
        return {"requestId": rid, "networkId": rid, "frameId": "main",
                "resourceType": kind, "request": {"url": url, "method": "GET"}}

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def test_page_open_budget_covers_pace_refill(self):
        mb = await self._browser()
        await mb._on_paused(self.event("p1"), "sid")
        self.assertEqual(len(self.timeouts), 1)
        phase, budget = self.timeouts[0]
        self.assertEqual(phase, "page_open")
        self.assertGreaterEqual(budget, cdp_mod._PAGE_PHASE_BUDGET_S)
        # 派生可追：60/5(補充) + 8(min_gap) + 8(jitter) = 28 ≤ 預算
        self.assertGreaterEqual(cdp_mod._PAGE_PHASE_BUDGET_S, 28.0)

    async def test_caller_larger_budget_wins(self):
        mb = await self._browser(acquire_timeout_s=60.0)
        await mb._on_paused(self.event("p1"), "sid")
        self.assertEqual(self.timeouts[0][1], 60.0)

    async def test_second_page_gets_paused_with_budget_not_5s(self):
        """事故場景：第 2 頁 page_open 的預算不再是 5s 魔術數字。"""
        mb = await self._browser()
        await mb._on_paused(self.event("p1"), "sid")
        await mb._on_paused(self.event("p2", url="https://site.test/b"), "sid")
        page_phases = [t for t in self.timeouts if t[0].startswith("page_")]
        self.assertTrue(page_phases)
        self.assertTrue(all(b >= cdp_mod._PAGE_PHASE_BUDGET_S
                            for _, b in page_phases))


if __name__ == "__main__":
    unittest.main()
