"""第 6 步 C-2：G03∕G04 補齊正式案（提案 §11）。

已釘項目（test_scheduler_gate.py）：AAABAAAB、等權交替、失格棄量子。
本檔補齊四案（全部本機假鐘，不碰任何真實網站）：
- 長窗收斂：權重 3:1 在 400 張窗口下 A:B 比例落在 3:1 ±5%；
- 多餘通知∕重複 pass 不改變 DRR 序列；
- 全桶被擋∕全局無水時排程 pass 有界返回（零延遲空轉反例）；
- 阻擋期間舊證仍可結帳、gate_state 仍可答（health 級查詢不被餓死）。
"""
from __future__ import annotations

import json
import time

import pytest

from egressd.audit import AuditLog
from egressd.core import Governor
from egressd.statestore import StateStore


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def mk_policy(rate=60.0, burst=1, weights=None, conc=8, trip=99,
              base_s=21600.0, max_s=172800.0):
    weights = weights or {"A": 3, "B": 1}
    buckets = {}
    for name, w in weights.items():
        buckets[name] = {"rate_per_min": 6000.0, "burst": 100,
                         "concurrency": conc, "daily": 10 ** 9,
                         "protected": False, "gate_weight": w}
    return {"version": 1, "lease_s": 120,
            "breaker": {"window_s": 60, "trip_count": trip,
                        "base_s": base_s, "max_s": max_s, "jitter": 0.0},
            "egress_gate": {"rate_per_min": rate, "burst": burst,
                            "max_waiters_total": 256,
                            "max_waiters_per_bucket": 64},
            "buckets": buckets,
            "domains": {"127.0.0.1": "A"}}


def make(tmp_path, pol):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(pol), encoding="utf-8")
    audit = AuditLog(tmp_path / "audit.jsonl")
    store = StateStore(tmp_path / "state", audit)
    clk = Clock()
    gov = Governor(str(p), audit, seed=1, store=store, clock=clk)
    return gov, clk


def enqueue(gov, bucket, deadline):
    with gov.cond:
        return gov._enqueue(gov.state[bucket], "op", None, deadline)


def grant_order(gov, clk, ws, n, noise=False):
    """泵出 n 張證，回傳依發證順序的桶名序列；noise＝夾多餘通知∕重複 pass。"""
    order, prev = [], set()
    while len(order) < n:
        with gov.cond:
            gov._scheduler_pass(clk.t)
            if noise:
                gov._notify()
                gov._scheduler_pass(clk.t)
        cur = {w.seq for w in ws if w.state == "GRANTED"}
        for s in sorted(cur - prev):
            order.append(next(w.bucket for w in ws if w.seq == s))
        prev = cur
        clk.advance(1.0)
    return order


# ---------- G03 長窗收斂 ----------

def test_g03_long_window_converges_to_weights(tmp_path):
    """A:B 權重 3:1，持續積壓下 400 張長窗比例收斂 3:1 ±5%。

    每張發證立刻 complete 釋放槽，並補新等待者維持積壓（提案 G03
    「持續有貨」前提）；費率給足，局部失格只來自槽∕游標輪轉。
    """
    gov, clk = make(tmp_path, mk_policy(rate=600000.0, burst=8))
    nxt = [0]

    def fill(n):
        return [enqueue(gov, "A" if (nxt[0] + i) % 4 != 3 else "B",
                        clk.t + 10 ** 6) for i in range(n)]
    nxt[0] = 640
    ws = fill(640)
    order = []
    prev: set = set()
    pumps = 0
    while len(order) < 400 and pumps < 5000:
        with gov.cond:
            gov._scheduler_pass(clk.t)
        cur = {w.seq for w in ws if w.state == "GRANTED"}
        newly = cur - prev
        for w in ws:
            if w.seq in newly:
                order.append(w.bucket)
                gov.complete(w.result["permit"]["permit_id"],
                             {"http_status": 200})   # 放槽，維持可發
        if newly:
            ws = [w for w in ws if w.state != "GRANTED"] + fill(len(newly))
        prev = {w.seq for w in ws if w.state == "GRANTED"}
        clk.advance(0.01)                  # 補全局水（10000/s×0.01＝100 滴）
        pumps += 1
    assert len(order) >= 400, f"泵 {pumps} 輪僅發 {len(order)} 張"
    ratio = order[:400].count("A") / order[:400].count("B")
    assert abs(ratio - 3.0) / 3.0 <= 0.05, f"長窗 A:B={ratio:.3f} 偏 3:1 逾 5%"
    gov.shutdown()


# ---------- G03 多餘通知不改序列 ----------

def test_g03_spurious_notify_preserves_sequence(tmp_path):
    """多餘 notify∕重複 pass 前後，DRR 序列逐位相同（AAABAAAB 基準）。"""
    pol = mk_policy(rate=60.0, burst=1)     # 每 1 秒補 1 全局水
    gov, clk = make(tmp_path, pol)
    ws = [enqueue(gov, "A" if i % 2 == 0 else "B", clk.t + 10 ** 6)
          for i in range(16)]

    def pump8(noise: bool):
        order, prev = [], set()
        for _ in range(8):
            with gov.cond:
                gov._scheduler_pass(clk.t)
                if noise:
                    gov._notify()
                    gov._scheduler_pass(clk.t)
            cur = {w.seq for w in ws if w.state == "GRANTED"}
            newly = sorted(cur - prev)
            assert len(newly) == 1, f"每輪應恰一張，實得 {newly}"
            order.append(next(w.bucket for w in ws if w.seq == newly[0]))
            prev = cur
            clk.advance(1.0)
        return order

    base = pump8(noise=False)
    assert base == ["A", "A", "A", "B", "A", "A", "A", "B"]
    again = tmp_path / "again"
    again.mkdir()
    gov2, clk2 = make(again, pol)
    ws2 = [enqueue(gov2, "A" if i % 2 == 0 else "B", clk2.t + 10 ** 6)
           for i in range(16)]
    noisy = pump8_gov(gov2, clk2, ws2)
    assert noisy == base, "多餘通知∕重複 pass 改變了發證序列"
    gov.shutdown()
    gov2.shutdown()


def pump8_gov(gov, clk, ws):
    order, prev = [], set()
    for _ in range(8):
        with gov.cond:
            gov._scheduler_pass(clk.t)
            gov._notify()                    # 提案 §11：多餘通知不得改變序列
            gov._scheduler_pass(clk.t)       # 重複 pass 不得多發
        cur = {w.seq for w in ws if w.state == "GRANTED"}
        newly = sorted(cur - prev)
        assert len(newly) == 1, f"重複 pass 多發了證：{newly}"
        order.append(next(w.bucket for w in ws if w.seq == newly[0]))
        prev = cur
        clk.advance(1.0)
    return order


# ---------- G04 全擋：有界 pass、不空轉 ----------

def test_g04_all_blocked_passes_are_bounded(tmp_path):
    """全桶熔斷∕全局無水→2000 次 pass 有界返回，不零延遲忙等。"""
    pol = mk_policy(rate=0.0001, burst=1, trip=1, base_s=3600.0, max_s=7200.0)
    gov, clk = make(tmp_path, pol)
    gov.acquire("A", "seed", timeout_s=0.0)          # 用掉初始水
    wsA = []
    for _ in range(4):
        wsA.append(enqueue(gov, "A", clk.t + 10 ** 6))
        enqueue(gov, "B", clk.t + 10 ** 6)
    with gov.cond:
        gov._on_throttle(gov.state["A"], False)      # A 熔斷（冷卻 1h）
    t0 = time.monotonic()
    for _ in range(2000):
        with gov.cond:
            gov._scheduler_pass(clk.t)               # A 熔斷、B 無水：應即刻返回
    spent = time.monotonic() - t0
    assert spent < 5.0, f"2000 次空轉 pass 耗 {spent:.2f}s＝疑似忙等"
    st = gov.gate_state()
    # 契約：硬阻断（熔斷）不让人傻等——A 的等待者被即刻拒；
    # B 只是暫無水（可重試類）→ 4 人仍在佇列。
    assert st["waiters"].get("B", 0) == 4
    a_ws = [w for w in wsA]
    assert all(w.state != "WAITING" and
               w.result["deny"]["reason"] == "breaker_open" for w in a_ws)
    gov.shutdown()


# ---------- G04 阻擋期間仍可結帳∕查詢 ----------

def test_g04_complete_and_state_answerable_while_blocked(tmp_path):
    """熔斷期間：新證一律擋、舊證照樣 complete、gate_state 仍可答。"""
    pol = mk_policy(rate=0.0001, burst=1, trip=1, base_s=3600.0, max_s=7200.0,
                    weights={"A": 3})
    pol["domains"] = {"127.0.0.1": "A"}
    gov, clk = make(tmp_path, pol)
    p = gov.acquire("A", "W1", timeout_s=0.0)
    assert "permit" in p
    pid = p["permit"]["permit_id"]
    with gov.cond:
        gov._on_throttle(gov.state["A"], False)      # 熔斷：新證全擋
    assert "deny" in gov.acquire("A", "W2", timeout_s=0.0)
    assert gov.state["A"].open_until is not None     # 權威帳：open
    assert gov.complete(pid, {"http_status": 200})["ok"] is True
    assert len(gov.state["A"].permits) == 0          # 舊證已結帳
    st = gov.gate_state()
    assert st["enabled"] is True and "journal_ok" in st   # 查詢仍可答
    gov.shutdown()
