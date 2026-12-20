"""Offline proof of a permit issued while ManagedBrowser.close is draining.

The fake governor holds its acquire reply until after close has begun. The
original close implementation sampled only already-known grants and returned
before the delayed grant was visible. A real daemon could then count a lease
violation even though no request reached the origin.
"""
import asyncio

import pytest

# cdp.py 需要 websockets——repo 慣例：sidecar 系依賴屬 browser extra，
# 缺件自動 skip（見 pyproject marker 說明）；CI browser job 必跑本檔。
pytest.importorskip("websockets", reason="browser extra not installed")

from egressd_sidecar.cdp import ManagedBrowser  # noqa: E402
from egressd_sidecar.governor import Grant
from egressd_sidecar.ledger import PairingError, PairingLedger


class HeldGovernor:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.completed = []

    async def bucket_for(self, url):
        return "fixture"

    async def acquire(self, bucket, op, trace_id, timeout_s, *, host):
        self.started.set()
        await self.release.wait()
        return Grant("permit-held", bucket, 60)

    async def complete(self, grant, *, status=None, error=None):
        self.completed.append((grant.permit_id, status, error))


class Connection:
    async def close(self):
        pass


class ExitedProcess:
    def poll(self):
        return 0


def test_close_waits_for_pending_grant_and_settles_it():
    async def scenario():
        gov = HeldGovernor()
        ledger = PairingLedger(gov)
        gate = type("Gate", (), {"ledger": ledger})()
        browser = ManagedBrowser(Connection(), ExitedProcess(), gate, None)
        claim = asyncio.create_task(
            ledger.acquire(("target", "hop"), "ctx",
                           "https://example.test/list", "get"))
        await asyncio.wait_for(gov.started.wait(), 1)
        closing = asyncio.create_task(browser.close())
        await asyncio.sleep(0)
        assert not closing.done(), "close returned before pending RPC was known"
        gov.release.set()
        await asyncio.wait_for(closing, 1)
        await asyncio.gather(claim, return_exceptions=True)
        assert gov.completed == [("permit-held", None, "canceled_before_send")]
        assert await ledger.snapshot() == {}
        try:
            await ledger.acquire("late", "ctx", "https://example.test", "get")
        except PairingError as exc:
            assert exc.code == "pairing_closing"
        else:
            raise AssertionError("new admission accepted during close")

    asyncio.run(scenario())
