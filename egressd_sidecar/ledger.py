"""Bounded permit ownership and exactly-once terminal settlement.

The browser interceptor owns the actual pause/continue/abort operations. This
ledger owns *accounting*: reserve before acquire, continue only on a known
permit, and keep failed completions visible for retry. It is intentionally
independent of CDP request IDs so Hermes can bind a verified per-hop key.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Hashable
from urllib.parse import urlparse

from .governor import Grant, UnixGovernor


class PairingError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class _Entry:
    context: str
    state: str = "ACQUIRING"
    grant: Grant | None = None
    deadline: float | None = None
    canceled: bool = False
    terminal: tuple[int | None, str | None] | None = None


class PairingLedger:
    def __init__(self, governor: UnixGovernor, *, per_context: int = 256,
                 global_cap: int = 4096, clock: Callable[[], float] = time.monotonic):
        if per_context < 1 or global_cap < per_context:
            raise ValueError("invalid pairing limits")
        self.gov = governor
        self.per_context = per_context
        self.global_cap = global_cap
        self.clock = clock
        self._entries: dict[Hashable, _Entry] = {}
        self._lock = asyncio.Lock()
        self._closing = False
        self._acquire_tasks: set[asyncio.Task] = set()

    async def acquire(self, key: Hashable, context: str, url: str,
                      op: str, *, timeout_s: float = 0.0,
                      phase="per_request", page_id=None,
                      top_target_id=None, page_capability=None) -> Grant:
        """Claim one slot before any RPC. Return only after a durable grant.

        The caller MUST NOT continue the paused browser request until this
        method returns, and must call `continued` immediately after continue.
        On task cancellation, await the in-progress RPC to learn whether a
        permit was granted, then settle any known grant as a local error.
        """
        if not context:
            raise PairingError("missing_context")
        async with self._lock:
            if self._closing:
                raise PairingError("pairing_closing")
            if key in self._entries:
                raise PairingError("duplicate_request_key")
            if len(self._entries) >= self.global_cap or sum(
                    item.context == context for item in self._entries.values()
            ) >= self.per_context:
                raise PairingError("pairing_overflow")
            self._entries[key] = _Entry(context)
            current = asyncio.current_task()
            if current is not None:
                self._acquire_tasks.add(current)
                current.add_done_callback(self._acquire_tasks.discard)

        async def perform():
            bucket = await self.gov.bucket_for(url)
            # L0-1（12-18）：目的地 host 隨領證送 daemon 做第二道域閘
            host = (urlparse(url).hostname or "").lower() or None
            if phase == "per_request":
                return await self.gov.acquire(bucket, op, str(key), timeout_s,
                                              host=host)
            return await self.gov.acquire(bucket, op, str(key), timeout_s,
                                          host=host, phase=phase, page_id=page_id,
                                          context_id=context,
                                          top_target_id=top_target_id,
                                          page_capability=page_capability)

        started = self.clock()
        task = asyncio.create_task(perform())
        canceled = False
        try:
            grant = await asyncio.shield(task)
        except asyncio.CancelledError:
            canceled = True
            # A canceled to_thread RPC might still grant. Wait for the known
            # outcome before releasing ownership, with no automatic retry.
            try:
                grant = await task
            except BaseException:
                async with self._lock:
                    self._entries.pop(key, None)
                raise
        except BaseException:
            async with self._lock:
                self._entries.pop(key, None)
            raise

        async with self._lock:
            entry = self._entries[key]
            entry.grant = grant
            # Start before the RPC rather than after its reply: a slow UDS
            # round trip must not extend the daemon's original lease.
            entry.deadline = started + max(0, grant.lease_s - 1)
            entry.state = "GRANTED"
            canceled = canceled or entry.canceled
        if canceled:
            try:
                await self.settle(key, error="canceled_before_send")
            finally:
                raise asyncio.CancelledError
        return grant

    async def grant_for(self, key: Hashable) -> Grant | None:
        async with self._lock:
            entry = self._entries.get(key)
            return entry.grant if entry is not None else None

    async def quiesce(self, *, timeout_s: float = 75.0) -> None:
        """Stop admission and await all claims, including their cancellation settlement.

        The acquire RPC is shielded: canceling its task cannot prove no permit
        was issued. Mark pending entries canceled and let them learn the RPC
        result, then settle every grant before this method returns.
        """
        async with self._lock:
            self._closing = True
            for entry in self._entries.values():
                if entry.state == "ACQUIRING":
                    entry.canceled = True
            pending = list(self._acquire_tasks)
        if pending:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True), timeout_s)

    async def continued(self, key: Hashable) -> None:
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.state != "GRANTED":
                raise PairingError("continue_without_grant")
            if self._closing:
                raise PairingError("pairing_closing")
            if entry.deadline is not None and self.clock() >= entry.deadline:
                raise PairingError("lease_expired_before_continue")
            entry.state = "IN_FLIGHT"

    async def open_granted_keys(self) -> list:
        """仍握有有效許可證、尚未結算的請求 key（收尾用）。"""
        async with self._lock:
            return [k for k, e in self._entries.items()
                    if e.grant is not None and e.terminal is None]

    async def settle(self, key: Hashable, *, status: int | None = None,
                     error: str | None = None) -> None:
        if (status is None) == (error is None):
            raise ValueError("exactly one of status or error is required")
        terminal = (status, error)
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                raise PairingError("unknown_request")
            if entry.state == "SETTLING":
                raise PairingError("settlement_in_progress")
            if entry.grant is None:
                raise PairingError("settlement_without_grant")
            if entry.terminal is not None and entry.terminal != terminal:
                raise PairingError("terminal_mismatch")
            entry.terminal = terminal
            entry.state = "SETTLING"
            grant = entry.grant
        try:
            await self.gov.complete(grant, status=status, error=error)
        except BaseException:
            async with self._lock:
                entry.state = "UNRESOLVED"  # Preserve permit for same-ID retry.
            raise
        async with self._lock:
            self._entries.pop(key, None)

    async def cancel(self, key: Hashable) -> None:
        """Cancel a paused request; granted work consumes its issued credit."""
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return
            if entry.state == "ACQUIRING":
                entry.canceled = True
                return
            if entry.state == "SETTLING":
                return
            if entry.terminal is not None:
                return
        await self.settle(key, error="canceled_before_completion")

    async def expire(self, abort: Callable[[Hashable], Awaitable[None]]) -> int:
        """Abort browser I/O before settling an expired grant.

        `abort` must terminate the request or close its context. If abort
        fails, retain the entry and surface the error; never silently delete
        a live browser request while its governor lease expires.
        """
        async with self._lock:
            expired = [key for key, entry in self._entries.items()
                       if entry.grant is not None and entry.terminal is None
                       and entry.deadline is not None
                       and self.clock() >= entry.deadline]
        for key in expired:
            await abort(key)
            await self.settle(key, error="sidecar_lease_timeout")
        return len(expired)

    async def snapshot(self) -> dict:
        async with self._lock:
            return {str(k): {"context": v.context, "state": v.state,
                             "permit_id": v.grant.permit_id if v.grant else None}
                    for k, v in self._entries.items()}
