"""Reusable page-lifetime accounting helper for L0 (no I/O or persistence).

This helper owns page slots, per-page request counts and child in-flight caps.
Governor must still own token debit, daily reservation, breaker checks, the
request permit ledger, queueing, and its durable journal. Call precheck and
commit while holding Governor's existing lock; commit only after a successful
permit grant. Unknown children do not create a free page.
"""
from __future__ import annotations

import time
import secrets
from dataclasses import dataclass, field
from typing import Callable


class PageUnitError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PageKey:
    page_id: str
    bucket: str
    generation: int
    context_id: str
    top_target_id: str

    def __post_init__(self):
        if (not isinstance(self.page_id, str) or
                not 1 <= len(self.page_id) <= 64 or
                not all(isinstance(x, str) and 1 <= len(x) <= 128 for x in
                        (self.bucket, self.context_id, self.top_target_id)) or
                type(self.generation) is not int or self.generation < 1):
            raise ValueError("invalid page key")


@dataclass
class _Page:
    key: PageKey
    capability: str
    deadline: float
    request_count: int = 0
    permits: dict[str, str] = field(default_factory=dict)
    closing: bool = False


class PageUnitBook:
    """One bucket generation's transient page lifetimes.

    `page_lease_s` is renewed by a sidecar heartbeat while the target lives.
    A request permit settling never releases the page slot. Explicit close or
    missing heartbeats mark the page closing; outstanding request permits keep
    it allocated until their individual settlement/reaper path completes.
    """

    def __init__(self, *, bucket: str, generation: int, max_pages: int,
                 page_hard_cap: int, child_inflight_cap: int,
                 page_lease_s: float,
                 clock: Callable[[], float] = time.monotonic):
        if (not isinstance(bucket, str) or not bucket or
                type(generation) is not int or generation < 1 or
                any(type(x) is not int or x < 1 for x in
                    (max_pages, page_hard_cap, child_inflight_cap)) or
                not isinstance(page_lease_s, (int, float)) or
                page_lease_s <= 0):
            raise ValueError("invalid page policy")
        self.bucket, self.generation = bucket, generation
        self.max_pages = max_pages
        self.page_hard_cap = page_hard_cap
        self.child_inflight_cap = child_inflight_cap
        self.page_lease_s = page_lease_s
        self.clock = clock
        self.pages: dict[str, _Page] = {}

    def _binding(self, key: PageKey) -> None:
        if key.bucket != self.bucket or key.generation != self.generation:
            raise PageUnitError("page_bucket_generation_mismatch")

    @property
    def slots_used(self) -> int:
        return len(self.pages)

    def precheck_open(self, key: PageKey, permit_id: str) -> None:
        self._binding(key)
        if not permit_id:
            raise PageUnitError("missing_permit")
        if key.page_id in self.pages:
            raise PageUnitError("duplicate_page_open")
        if self.slots_used >= self.max_pages and not self._same_tab_victims(key):
            # 同 tab 新 epoch 可汰換（12-29）：一 tab 至多一活頁——sidecar
            # close 未落地時（實測回填 0 筆 page_close、heartbeat 讓幽靈頁
            # 永不過期），槽位由 commit_open 強制回收，不再 no_page_slot 卡死
            # 分頁。無同 tab 舊頁才算真槽位不足。
            raise PageUnitError("no_page_slot")

    def _same_tab_victims(self, key: PageKey) -> list[str]:
        return [pid for pid, p in self.pages.items()
                if pid != key.page_id and not p.closing
                and p.key.context_id == key.context_id
                and p.key.top_target_id == key.top_target_id]

    def commit_open(self, key: PageKey, permit_id: str) -> str:
        """Return a random bearer capability after the durable page grant.

        Send it only to the trusted sidecar via the response; never log it.
        """
        self.precheck_open(key, permit_id)
        # 一 tab 一活頁（12-29）：同 tab 舊 epoch 強制收牌（closing 標記＝
        # close 語義，未結帳 permit 由其 settle 收尾）。sidecar 的
        # close_previous 有或無都收斂到同一帳務結果。
        for pid in self._same_tab_victims(key):
            victim = self.pages[pid]
            victim.closing = True
            if not victim.permits:
                # 同 close 語義：無未結帳 permit 立即讓出槽（含併發保留）
                del self.pages[pid]
        capability = secrets.token_urlsafe(32)
        self.pages[key.page_id] = _Page(
            key, capability, deadline=self.clock() + self.page_lease_s,
            request_count=1, permits={permit_id: "open"})
        return capability

    def precheck_child(self, key: PageKey, permit_id: str,
                       capability: str, *,
                       enforce_hard_cap: bool = True) -> None:
        self._binding(key)
        p = self.pages.get(key.page_id)
        if p is None:
            raise PageUnitError("unknown_page")
        if p.key != key:
            raise PageUnitError("page_owner_mismatch")
        if (not isinstance(capability, str) or not capability
                or not secrets.compare_digest(p.capability, capability)):
            raise PageUnitError("invalid_page_capability")
        if p.closing or p.deadline <= self.clock():
            raise PageUnitError("page_expired")
        if not permit_id or permit_id in p.permits:
            raise PageUnitError("duplicate_or_missing_permit")
        if enforce_hard_cap and p.request_count >= self.page_hard_cap:
            raise PageUnitError("page_hard_cap")
        if sum(phase == "child" for phase in p.permits.values()) >= self.child_inflight_cap:
            # Queue this child at the existing admission boundary; do not
            # abort it merely because another child is still in flight.
            raise PageUnitError("child_wait_for_slot")

    def commit_child(self, key: PageKey, permit_id: str,
                     capability: str) -> None:
        """Call after Governor has reserved one daily unit, without a page token."""
        self.precheck_child(key, permit_id, capability)
        p = self.pages[key.page_id]
        p.request_count += 1
        p.permits[permit_id] = "child"

    def check_reload(self, key: PageKey, capability: str) -> None:
        """無副作用的擁有者校驗（外部覆核 R2，12-21）：同址重載須先過
        本關，再經 child 槽／全域閘准入，才由 commit_reload 重設。
        刻意不查 hard cap——(b) 的意義就是讓重載重新起算。"""
        self._binding(key)
        p = self.pages.get(key.page_id)
        if p is None:
            raise PageUnitError("unknown_page")
        if p.key != key:
            raise PageUnitError("page_owner_mismatch")
        if (not isinstance(capability, str) or not capability
                or not secrets.compare_digest(p.capability, capability)):
            raise PageUnitError("invalid_page_capability")
        if p.closing or p.deadline <= self.clock():
            raise PageUnitError("page_expired")

    def commit_reload(self, key: PageKey) -> None:
        """(b) 語意（Ed 12-21）：hard cap 按一次文件載入重設計數；頁次帳
        不变，新主文件請求由隨後的 commit_child 計為新文件第一筆；
        daily／桶代幣／在途 child permits 不受影響。呼叫端必須已過
        check_reload 與准入閘，且與發證同一把 governor 鎖。"""
        p = self.pages.get(key.page_id)
        if p is not None and p.key == key:
            p.request_count = 0

    def settle(self, page_id: str, permit_id: str) -> bool:
        """Idempotent request settlement; returns False on duplicate/unknown."""
        p = self.pages.get(page_id)
        if p is None or permit_id not in p.permits:
            return False
        del p.permits[permit_id]
        if p.closing and not p.permits:
            del self.pages[page_id]
        return True

    def heartbeat(self, key: PageKey, capability: str) -> None:
        p = self.pages.get(key.page_id)
        if p is None or p.key != key or p.closing or p.deadline <= self.clock():
            raise PageUnitError("page_not_live")
        if (not isinstance(capability, str) or not capability
                or not secrets.compare_digest(p.capability, capability)):
            raise PageUnitError("invalid_page_capability")
        p.deadline = self.clock() + self.page_lease_s

    def close(self, page_id: str, capability: str) -> bool:
        p = self.pages.get(page_id)
        if p is None:
            return False
        if (not isinstance(capability, str) or not capability
                or not secrets.compare_digest(p.capability, capability)):
            raise PageUnitError("invalid_page_capability")
        p.closing = True
        if not p.permits:
            del self.pages[page_id]
        return True

    def reap(self) -> list[str]:
        """Mark pages with missed heartbeats; request permits reap elsewhere."""
        expired = []
        for page_id, p in list(self.pages.items()):
            if not p.closing and p.deadline <= self.clock():
                expired.append(page_id)
                self.close(page_id, p.capability)
        return expired

    def status(self, page_id: str) -> dict | None:
        p = self.pages.get(page_id)
        if p is None:
            return None
        return {"request_count": p.request_count, "inflight": len(p.permits),
                "child_inflight": sum(v == "child" for v in p.permits.values()),
                "closing": p.closing, "deadline": p.deadline}
