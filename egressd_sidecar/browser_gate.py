"""Browser-neutral pre-network gate coordinator.

Hermes must bind `PausedRequest` to a verified CDP Fetch interception for every
target and redirect hop. An ordinary Playwright route is not an equivalent
adapter because it is only invoked once per redirect chain. This module is
complete accounting logic, not a claim that CDP target coverage is solved.
"""
from __future__ import annotations

from typing import Hashable, Protocol

from .governor import AcquireUncertain, GovernorDenied
from .ledger import PairingError, PairingLedger


class PausedRequest(Protocol):
    key: Hashable           # Unique within context, target, and redirect hop.
    context_id: str
    url: str
    method: str

    async def continue_request(self) -> None: ...
    async def abort_request(self) -> None: ...


class BrowserGate:
    def __init__(self, ledger: PairingLedger):
        self.ledger = ledger

    async def on_paused(self, request: PausedRequest,
                        *, timeout_s: float = 0.0) -> bool:
        """Grant before continue; fail closed on every refused/uncertain path.

        Returns True only if a valid permit was acquired and the browser
        accepted the continue command. A denied request has no permit to
        settle. The adapter must close its context if abort_request fails.
        """
        try:
            phase = getattr(request, "phase", "per_request")
            page_fields = ({"phase": phase,
                            "page_id": getattr(request, "page_id"),
                            "top_target_id": getattr(request, "top_target_id"),
                            "page_capability": getattr(request, "page_capability", None)}
                           if phase != "per_request" else {})
            await self.ledger.acquire(request.key, request.context_id,
                                      request.url, request.method.lower(),
                                      timeout_s=timeout_s, **page_fields)
        except (GovernorDenied, AcquireUncertain, PairingError):
            await request.abort_request()
            return False
        except BaseException:
            # Includes cancellation and unexpected daemon/domain errors.
            # The paused browser request must never be implicitly continued.
            await request.abort_request()
            raise
        try:
            await self.ledger.continued(request.key)
            await request.continue_request()
            return True
        except BaseException:
            # The permit is known. Complete by ID even if the browser failed
            # before network I/O. Never refund rate/day budgets implicitly.
            try:
                await request.abort_request()
            finally:
                await self.ledger.settle(request.key, error="continue_failed")
            raise

    async def on_finished(self, key: Hashable, status: int) -> None:
        """Call after the real response body completes, including HTTP 429."""
        await self.ledger.settle(key, status=status)

    async def on_failed(self, key: Hashable, reason: str) -> None:
        """Call for a *granted* browser request that later fails transport."""
        await self.ledger.settle(key, error=reason or "network_failed")
