"""H1-05 全域出口閘：全局令牌餘額＋整數定點序列化（SPEC §6.7.7／提案 §8）。

精度正典：落盤一律 10^12 定點整數（600k/min 下 float repr 漂移與 6 位小數
量化誤差都不可接受）。runtime 用 float 餘額＋monotonic 補水；重啟一律
**保守 rebase**：挾到新 burst、補水基準改啟動時刻——停機與牆鐘跳變不補水。
"""
from __future__ import annotations

import time

FIXED_SCALE = 10 ** 12


def fx(x: float) -> int:
    """token 餘額 → 定點整數（落盤正典）。"""
    return int(round(float(x) * FIXED_SCALE))


def unfx(v: int) -> float:
    return int(v) / FIXED_SCALE


class GateState:
    """全局閘餘額。所有變更都在 Governor._lock 內；本類別不自帶鎖。"""

    def __init__(self, now=time.monotonic):
        self._now = now            # 與治理器同基準（可注入假時鐘）
        self.enabled = False
        self.epoch = 0                 # 0＝從未啟用（首次 GEP 必為 1）
        self.rate_per_min: float | None = None
        self.burst: int | None = None
        self.tokens: float | None = None
        self.last_refill = self._now()
        self.denied = 0                # 跨停用保留；快照持久
        self.policy_sha256: str | None = None
        self.journal_ok = True         # 日誌寫入失敗 → False（fail-closed）

    # ---------- 补水／扣帳 ----------
    def refill(self, now: float | None = None) -> None:
        if (not self.enabled or self.rate_per_min is None
                or self.tokens is None or self.burst is None):
            return
        now = self._now() if now is None else now
        dt = max(0.0, now - self.last_refill)
        self.last_refill = now
        if dt:
            self.tokens = min(float(self.burst),
                              self.tokens + dt * self.rate_per_min / 60.0)

    def can_grant(self, now: float | None = None) -> bool:
        """只讀檢查：有無 1 令牌可領（不扣）。"""
        self.refill(now)
        return self.tokens is not None and self.tokens >= 1.0

    def try_debit(self, now: float | None = None) -> bool:
        self.refill(now)
        if self.tokens is not None and self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False

    def peek_tokens(self, now=None):
        """唯讀投影餘額：絕不改寫存量水位（SPEC §6.7.4）。"""
        if not self.enabled or self.tokens is None:
            return None
        t = self.last_refill if now is None else now
        dt = max(0.0, t - self.last_refill)
        return min(float(self.burst),
                   self.tokens + dt * float(self.rate_per_min) / 60.0)

    def seconds_to_next(self, now=None) -> float:
        """補滿 1 令牌所需秒數（retry_after 進位用）。停用回 0。"""
        if not self.enabled:
            return 0.0
        self.refill(now)
        if self.tokens is None or self.rate_per_min is None:
            return 0.0
        need = 1.0 - self.tokens
        return 0.0 if need <= 0 else need * 60.0 / self.rate_per_min

    # ---------- 生命週期 ----------
    def enable(self, rate: float, burst: int, sha256: str,
               epoch: int) -> None:
        self.enabled = True
        self.rate_per_min = float(rate)
        self.burst = int(burst)
        self.tokens = float(burst)     # 启用即滿新 burst
        self.last_refill = self._now()
        self.policy_sha256 = sha256
        self.epoch = epoch

    def disable(self, sha256: str, epoch: int) -> None:
        self.enabled = False
        self.rate_per_min = None
        self.burst = None
        self.tokens = None
        self.policy_sha256 = sha256    # 最後落帳值留供 gate_state 對帳
        self.epoch = epoch

    def rebase_startup(self, mono_now: float | None = None) -> None:
        """保守重啟規則（提案 §8）：挾到 burst、基準=啟動時刻、不補停機水。"""
        if self.enabled and self.burst is not None and self.tokens is not None:
            self.tokens = min(float(self.burst), self.tokens)
        self.last_refill = self._now() if mono_now is None else mono_now
