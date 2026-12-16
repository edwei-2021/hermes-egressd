"""第 3 步紅基線：DRR 調度器、等待者終態機、future-only 喚醒（提案 §4–§6）。

紅基線理由：本刀之前 core.py 是 sleep(0.02) 輪詢——沒有 Waiter 終態、
沒有持久 active visit、沒有權重公平、gate_state() 不存在，以下每案在
舊代碼都過不了（import Waiter 就直接失敗）。時間一律注入假時鐘
（Governor(clock=...)），期限∕補水∕租約與調度同基準。
"""
from __future__ import annotations

import json
import threading

import pytest

from egressd.audit import AuditLog
from egressd.core import Governor, Waiter
from egressd.statestore import StateError, StateStore


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def gate_policy(rate=60.0, burst=1, gate=True, weights=None, daily=None,
                cap_bucket=32, cap_total=256, concurrency=8):
    weights = weights or {"A": 3, "B": 1}
    buckets = {}
    for name, w in weights.items():
        buckets[name] = {"rate_per_min": 6000.0, "burst": 100,
                         "concurrency": concurrency,
                         "daily": (daily or {}).get(name),
                         "protected": False, "gate_weight": w}
    pol = {"version": 1, "lease_s": 120,
           "breaker": {"window_s": 60, "trip_count": 2, "base_s": 21600,
                        "max_s": 172800, "jitter": 0.2},
           "buckets": buckets,
           "domains": {"127.0.0.1": "A"}}
    if gate:   # 正典：egress_gate 出現即啟用（無 enabled 鍵，l0.2 驗證器）
        pol["egress_gate"] = {"rate_per_min": rate, "burst": burst,
                              "max_waiters_total": cap_total,
                              "max_waiters_per_bucket": cap_bucket}
    return pol


@pytest.fixture()
def boot(tmp_path):
    def _boot(pol, clock=None):
        p = tmp_path / "policy.json"
        p.write_text(json.dumps(pol), encoding="utf-8")
        audit = AuditLog(tmp_path / "audit.jsonl")
        store = StateStore(tmp_path / "state", audit)
        clk = clock or Clock()
        gov = Governor(str(p), audit, seed=1, store=store, clock=clk)
        return gov, clk
    return _boot


def enqueue(gov, bucket, deadline):
    with gov.cond:
        return gov._enqueue(gov.state[bucket], "op", None, deadline)


# ---------- §5 權重公平 ----------

def test_aaabaaab_weighted_fairness(boot):
    """A:B=3:1 持續有貨：前 8 張發證必為 AAABAAAB（提案 §5 明文反例基準）。"""
    gov, clk = boot(gate_policy(rate=60.0, burst=1))       # 每 1 秒補 1 全局水
    # 持續積壓：A、B 各 8 件（提案 §144 情境＝兩桶都有貨）
    ws = [enqueue(gov, "A", clk.t + 1000) if i % 2 == 0 else
          enqueue(gov, "B", clk.t + 1000) for i in range(16)]
    order = []
    prev: set = set()
    for _ in range(8):
        gov._scheduler_pass(clk.t)
        now_g = {w.seq for w in ws if w.state == "GRANTED"}
        newly = now_g - prev
        assert len(newly) == 1, f"第 {len(order)+1} 輪應恰一張發證，實得 {newly}"
        seq = next(iter(newly))
        order.append(next(w.bucket for w in ws if w.seq == seq))
        prev = now_g
        clk.advance(1.0)
    assert order == ["A", "A", "A", "B", "A", "A", "A", "B"]


def test_quantum_discarded_when_ineligible(boot):
    """桶失格→丟棄餘下量子：A 每日額度 1，不得囤 quantum 之後連發。"""
    gov, clk = boot(gate_policy(rate=6000.0, burst=10,
                                daily={"A": 1}))
    a1 = enqueue(gov, "A", clk.t + 1000)
    a2 = enqueue(gov, "A", clk.t + 1000)
    b1 = enqueue(gov, "B", clk.t + 1000)
    gov._scheduler_pass(clk.t)
    assert a1.state == "GRANTED"
    assert b1.state == "GRANTED"          # 失格的 A 不帶量子，B 照領
    assert a2.state == "WAITING"
    gov._scheduler_pass(clk.t)            # 下一輪開頭：硬阻断剔除
    assert a2.state == "DENIED" and a2.result["deny"]["reason"] == "daily_budget"


def test_equal_weights_alternate(boot):
    gov, clk = boot(gate_policy(rate=60.0, burst=1,
                                weights={"A": 1, "B": 1}))
    ws = [enqueue(gov, "A", clk.t + 1000) if i % 2 == 0
          else enqueue(gov, "B", clk.t + 1000) for i in range(4)]
    order = []
    for _ in range(4):
        gov._scheduler_pass(clk.t)
        order.append([w.bucket for w in ws if w.state == "GRANTED"][-1])
        clk.advance(1.0)
    assert order in (["A", "B", "A", "B"], ["B", "A", "B", "A"])


# ---------- §3 拒證分階段 ----------

def test_newcomer_queue_full_reasons(boot):
    """頭部被槽位卡死、FIFO 仍在→timeout=0 回 queued_ahead（FIFO 獨立可達）。"""
    gov, clk = boot(gate_policy(rate=6000.0, burst=10, concurrency=1))
    assert gov.acquire("A", "op", timeout_s=0.0).get("permit")   # 佔滿唯一槽位
    enqueue(gov, "A", clk.t + 100)                                # 排隊頭部發不出去
    out = gov.acquire("A", "op", timeout_s=0.0)
    assert out["deny"]["reason"] == "queued_ahead"
    assert out["deny"]["retry_after_s"] == 0.5


def test_burst1_newcomer_global_exhausted(boot):
    """提案 §144：burst=1，較老等待者吃掉唯一令牌→新來者 global_rate_exhausted。"""
    gov, clk = boot(gate_policy(rate=0.0001, burst=1))
    w = enqueue(gov, "A", clk.t + 100)
    out = gov.acquire("B", "op", timeout_s=0.0)
    assert w.state == "GRANTED"                    # 先替在先者跑 pass
    assert out["deny"]["reason"] == "global_rate_exhausted"


def test_queue_full_capacity(tmp_path):
    """每桶容量 1：第二個要排隊者立即 queue_full，第一个照樣等。"""
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(gate_policy(rate=0.0001, burst=1, cap_bucket=1)),
                 encoding="utf-8")
    audit = AuditLog(tmp_path / "audit.jsonl")
    store = StateStore(tmp_path / "state", audit)
    gov = Governor(str(p), audit, seed=1, store=store)   # 實鐘：真的會等
    # 先把唯一全局水用掉，讓後續都走排隊路徑
    assert gov.acquire("A", "op", timeout_s=0.0).get("permit")
    results = []
    t = threading.Thread(target=lambda: results.append(
        gov.acquire("A", "op", timeout_s=1.0)), daemon=True)
    t.start()
    import time as _t
    for _ in range(200):
        if gov.waiters_total >= 1:
            break
        _t.sleep(0.01)
    assert gov.waiters_total == 1
    out = gov.acquire("A", "op", timeout_s=5.0)
    assert out["deny"]["reason"] == "queue_full"
    t.join(5)
    assert results and results[0]["deny"]["reason"] == "wait_timeout"


# ---------- §4 終態機 ----------

def test_waiter_deadline_terminal_once(boot):
    gov, clk = boot(gate_policy(rate=0.0001, burst=1))
    w = enqueue(gov, "A", clk.t + 1.0)
    gov._scheduler_pass(clk.t + 2.0)
    assert w.state == "TIMED_OUT"
    assert w.result["deny"]["reason"] == "wait_timeout"
    assert gov.waiter_map == {} and gov.waiters_total == 0
    gov._expire_due(clk.t + 3.0)                    # 重複喚醒＝無操作
    assert w.state == "TIMED_OUT"


def test_nonhead_deadline_expires(boot):
    """期限堆含全部 WAITING：非頭部逾時也要恰一次離隊。"""
    gov, clk = boot(gate_policy(rate=0.0001, burst=1))
    w1 = enqueue(gov, "A", clk.t + 10.0)            # 頭部，晚到期
    w2 = enqueue(gov, "A", clk.t + 2.0)             # 非頭部，先到期
    gov._scheduler_pass(clk.t + 3.0)
    assert w2.state == "TIMED_OUT"                  # 非頭部照樣恰一次離隊
    assert w1.state == "GRANTED"                    # 剩餘全局水給頭部
    assert gov.waiters_total == 0


def test_journal_failure_requeues_fail_closed(boot):
    """寫帳失敗：不發布證、原封回隊、向上抛（fail-closed）。"""
    gov, clk = boot(gate_policy(rate=6000.0, burst=5))
    w = enqueue(gov, "A", clk.t + 100)

    def boom(*a, **k):
        raise StateError("io", "磁碟壞了")
    gov.store.append = boom
    with pytest.raises(StateError):
        gov._scheduler_pass(clk.t)
    assert w.state == "WAITING"
    assert gov.waiters_total == 1 and list(gov.wait_q["A"]) == [w]
    assert w.result is None                          # 證未發布


# ---------- §6 future-only 喚醒 ----------

def test_next_wake_no_zero_delay_when_gate_full(boot):
    """全局已滿＋本地全通：唯一有用事件＝最早期限，不得排零延遲全域補水。"""
    gov, clk = boot(gate_policy(rate=600000.0, burst=10))
    enqueue(gov, "A", clk.t + 100.0)
    w = gov._next_wake(clk.t)
    assert abs(w - 100.0) < 1e-9


def test_next_wake_global_refill_when_needed(boot):
    gov, clk = boot(gate_policy(rate=60.0, burst=1))
    w = enqueue(gov, "A", clk.t + 100.0)
    gov._scheduler_pass(clk.t)                       # 花掉唯一全局水
    assert w.state == "GRANTED"
    w2 = enqueue(gov, "A", clk.t + 100.0)
    delay = gov._next_wake(clk.t)
    assert 0.0 < delay <= 1.0 + 1e-9                 # 全域 1 秒/-token 有意義


# ---------- gate_state() §6.7.4 ----------

def test_gate_state_shapes(boot):
    gov, clk = boot(gate_policy(rate=60.0, burst=5))
    gs = gov.gate_state()
    assert gs["enabled"] is True and gs["epoch"] == 1
    assert gs["tokens"] is not None and gs["journal_ok"] is True
    stored = gov.gate.tokens
    gs2 = gov.gate_state()                           # 唯讀：不改存量水位
    assert gov.gate.tokens == stored
    assert gs2["waiters_total"] == 0 and gs2["waiters"] == {}
    # 停用後同形、rate/burst/tokens 為 null、denied 保留
    gov.store.transition(gov, "disable", sha256=gov.policy_sha256,
                         effective=gov.policy, post_tokens=None)
    gs3 = gov.gate_state()
    assert gs3["enabled"] is False and gs3["epoch"] == 2
    assert gs3["rate_per_min"] is None and gs3["tokens"] is None
    assert gs3["waiters_total"] == 0 and gs3["journal_ok"] is True
