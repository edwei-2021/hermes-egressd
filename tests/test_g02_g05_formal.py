"""第 6 步 C-1：G02（token 信封）＋G05（期限∕FIFO）正式案（提案 §11）。

FakeClock 驅動 in-process Governor。全部流量與時間都是本機虛擬的，
不碰任何真實網站。

G02：全域 burst=1/2/8/240×min/max 費率×隨機請求間隔，每個前綴窗口的
     整數發證數都必須落在 B + r × T 信封內；桶級∕daily∕slot 個別驗；
     熔斷半開探測＝全域至多多扣一張、本機至多多一個槽。
G05：排队者各自在自己的期限終結（不互相污染）；發證絕不發生在期限
     點上；notify∕timeout∕收割交錯下每個等待者恰好一個終態。
"""
import math
import os
import queue
import random
import threading
import time

import pytest
import yaml

from egressd.audit import AuditLog
from egressd.core import Governor
from egressd.statestore import StateStore

SEED = 0x1A05


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def bucket(rate=6000.0, burst=1000, conc=8, daily=None, weight=1):
    return {"rate_per_min": rate, "burst": burst, "concurrency": conc,
            "daily": daily if daily is not None else 10 ** 9,
            "protected": False, "lease_s": 60.0, "gate_weight": weight}


def make(tmp_path, pol):
    tmp = str(tmp_path)
    pf = os.path.join(tmp, "policy.yaml")
    with open(pf, "w", encoding="utf-8") as f:
        f.write(yaml.safe_dump(pol))
    clk = Clock()
    audit = AuditLog(os.path.join(tmp, "a.jsonl"))
    store = StateStore(os.path.join(tmp, "state"), audit, clock=clk)
    return Governor(pf, audit, seed=1, store=store, clock=clk), clk


# ---------------- G02 ----------------

@pytest.mark.parametrize("gate_burst", [1, 2, 8, 240])
def test_g02_global_envelope_all_prefix_windows(tmp_path, gate_burst):
    """任意前綴窗口：整數發證 ≤ burst + rate × Δt（全域與每桶各自驗）。"""
    rng = random.Random(SEED)
    pol = {
        "version": 1, "lease_s": 60.0,
        "breaker": {"window_s": 60, "trip_count": 9999, "base_s": 1.0,
                    "max_s": 2.0, "jitter": 0},
        "egress_gate": {"rate_per_min": 60.0, "burst": gate_burst},
        "buckets": {"LO": bucket(rate=0.0001, burst=1),
                    "MID": bucket(rate=60.0, burst=50),
                    "HI": bucket(rate=600000.0, burst=50)},
        "domains": {"127.0.0.1": "MID"},
    }
    gov, clk = make(tmp_path, pol)
    t0 = clk.t
    total = 0
    per = {"LO": 0, "MID": 0, "HI": 0}
    for _ in range(300):
        clk.advance(rng.uniform(0.0, 0.5))
        name = rng.choice(list(per))
        out = gov.acquire(name, "m", timeout_s=0.0)
        if "permit" in out:
            total += 1
            per[name] += 1
            gov.complete(out["permit"]["permit_id"],
                         outcome={"http_status": 200})
        env = gate_burst + 60.0 / 60.0 * (clk.t - t0)
        assert total <= math.floor(env + 1e-9), \
            f"G02 全域信封破口：{total} > {env} @t={clk.t}"
        for b, cnt in per.items():
            cfg = pol["buckets"][b]
            e = cfg["burst"] + cfg["rate_per_min"] / 60.0 * (clk.t - t0)
            assert cnt <= math.floor(e + 1e-9), f"G02 桶 {b}：{cnt} > {e}"
    # min 費率桶：只有初始水位那張可發（信封內無補充）
    assert per["LO"] <= 1


def test_g02_daily_and_slot_bounds(tmp_path):
    """daily 用盡→daily_budget；日切重置；slot 滿→即刻 acquire 吃 no_slot。"""
    pol = {
        "version": 1, "lease_s": 60.0,
        "breaker": {"window_s": 60, "trip_count": 9999, "base_s": 1.0,
                    "max_s": 2.0, "jitter": 0},
        "egress_gate": {"rate_per_min": 600000.0, "burst": 10000},
        "buckets": {"D": bucket(rate=600000.0, daily=5),
                    "S": bucket(rate=600000.0, conc=1)},
        "domains": {"127.0.0.1": "D"},
    }
    gov, clk = make(tmp_path, pol)
    pids = []
    for _ in range(5):
        out = gov.acquire("D", "m", timeout_s=0.0)
        assert "permit" in out
        pids.append(out["permit"]["permit_id"])
    d = gov.acquire("D", "m", timeout_s=0.0)
    assert d["deny"]["reason"] == "daily_budget"
    assert 0 < d["deny"]["retry_after_s"] <= 86400
    for p in pids:                     # 歸證釋放後再試
        gov.complete(p, outcome={"http_status": 200})
    # daily 窗口＝真實日曆日（core._today() 用系統時鐘，假鐘推不動），
    # 故以改寫 b.date 模擬日切，驗 _rollover 重置計數。
    gov.state["D"].date = "2000-01-01"
    assert "permit" in gov.acquire("D", "m", timeout_s=0.0)
    held = gov.acquire("S", "m", timeout_s=0.0)
    assert "permit" in held
    d2 = gov.acquire("S", "m", timeout_s=0.0)
    assert d2["deny"]["reason"] == "no_slot"


def test_g02_half_open_probe_debits_once(tmp_path):
    """半開探測：同時至多一張探測證（全域只扣一次、本機只多一個槽）。"""
    pol = {
        "version": 1, "lease_s": 60.0,
        "breaker": {"window_s": 60, "trip_count": 2, "base_s": 10.0,
                    "max_s": 60.0, "jitter": 0},   # base<max：不至於 give_up
        "egress_gate": {"rate_per_min": 600000.0, "burst": 10000},
        "buckets": {"A": bucket(rate=600000.0, conc=4)},
        "domains": {"127.0.0.1": "A"},
    }
    gov, clk = make(tmp_path, pol)
    for _ in range(2):                 # 窗內兩次 429 → 熔斷（契約：429 計數）
        p = gov.acquire("A", "m", timeout_s=0.0)["permit"]["permit_id"]
        gov.complete(p, outcome={"http_status": 429})
    d = gov.acquire("A", "m", timeout_s=0.0)
    assert d["deny"]["reason"] == "breaker_open"
    clk.advance(10.5)                  # 冷卻結束 → 半開
    probe = gov.acquire("A", "m", timeout_s=0.0)
    assert "permit" in probe and probe["permit"]["probe"] is True
    d2 = gov.acquire("A", "m", timeout_s=0.0)
    assert d2["deny"]["reason"] == "breaker_open"   # 探測未決，其餘不開
    st = gov.state["A"]
    assert st.probe_outstanding is True and st.active_probe_id is not None
    probes = [p for p in st.permits.values() if p["probe"]]
    assert len(probes) == 1            # 本機槽位只被探測多佔一個


# ---------------- G05 ----------------

def test_g05_each_waiter_dies_on_its_own_deadline(tmp_path):
    """W1=10s 在前、W2=0.1s 在後：W2 先在自己的期限終態，W1 必須仍在隊。"""
    pol = {
        "version": 1, "lease_s": 60.0,
        "breaker": {"window_s": 60, "trip_count": 9999, "base_s": 1.0,
                    "max_s": 2.0, "jitter": 0},
        "egress_gate": {"rate_per_min": 0.0001, "burst": 1},
        "buckets": {"A": bucket(rate=0.0001)},
        "domains": {"127.0.0.1": "A"},
    }
    gov, clk = make(tmp_path, pol)
    drain = gov.acquire("A", "m", timeout_s=0.0)   # 抽乾全域水位
    assert "permit" in drain
    wq = queue.Queue()
    threading.Thread(target=lambda: wq.put(
        ("W1", gov.acquire("A", "W1", timeout_s=10.0))), daemon=True).start()
    time.sleep(0.05)                   # 確保 W1 先入隊（FIFO 基準）
    threading.Thread(target=lambda: wq.put(
        ("W2", gov.acquire("A", "W2", timeout_s=0.1))), daemon=True).start()
    time.sleep(0.1)                    # 兩個等待者都已入隊

    def pump(seconds):
        """假鐘推進＋官方收割∕排程步（持鎖直呼叫，同 core:468 註明用法）。"""
        got = {}
        t1 = clk.t + seconds
        while clk.t < t1:
            clk.advance(0.05)
            with gov.cond:
                gov._expire_due(clk.t)
                gov._scheduler_pass(clk.t)
            time.sleep(0.002)          # 讓被喚醒的等待者緒有真實時間寫回佇列
            while True:
                try:
                    tag, r = wq.get_nowait()
                    got[tag] = r
                except queue.Empty:
                    break
        return got

    got = pump(0.3)                    # W2 在自己的期限終結
    assert "W2" in got and got["W2"]["deny"]["reason"] == "wait_timeout"
    assert "W1" not in got
    assert gov.gate_state()["waiters"]["A"] == 1   # W1 仍在隊
    got.update(pump(11.0))             # W1 在自己的期限終結
    assert got["W1"]["deny"]["reason"] == "wait_timeout"
    assert gov.gate_state()["waiters"]["A"] == 0
    gov.complete(drain["permit"]["permit_id"], outcome={"http_status": 200})


def test_g05_grant_never_at_deadline_point(tmp_path):
    """水位補充讓等待者獲發：發證虛擬時刻必須嚴格小於其期限點。"""
    pol = {
        "version": 1, "lease_s": 60.0,
        "breaker": {"window_s": 60, "trip_count": 9999, "base_s": 1.0,
                    "max_s": 2.0, "jitter": 0},
        "egress_gate": {"rate_per_min": 60.0, "burst": 1},   # 1 張/秒
        "buckets": {"A": bucket(rate=600000.0)},
        "domains": {"127.0.0.1": "A"},
    }
    gov, clk = make(tmp_path, pol)
    drain = gov.acquire("A", "m", timeout_s=0.0)   # 用掉 burst=1
    assert "permit" in drain
    gov.complete(drain["permit"]["permit_id"], outcome={"http_status": 200})
    deadline_at = clk.t + 3.0
    wq = queue.Queue()
    threading.Thread(target=lambda: wq.put(gov.acquire("A", "W", timeout_s=3.0)),
                     daemon=True).start()
    time.sleep(0.1)                    # 等待者已入隊
    granted = None
    r = None
    while clk.t < deadline_at + 1.0:   # 注水泵：發證只可能出現在期限點之前
        clk.advance(0.05)
        with gov.cond:
            gov._expire_due(clk.t)
            gov._scheduler_pass(clk.t)
        time.sleep(0.002)              # 等待者緒真實喚醒窗
        try:
            r = wq.get_nowait()
            granted = clk.t
            break
        except queue.Empty:
            continue
    assert granted is not None, "G05：等待者未獲發證"
    assert r is not None and "permit" in r and granted < deadline_at


def test_g05_exactly_one_terminal_result_per_waiter(tmp_path):
    """notify∕timeout∕注水交錯：20 個等待者各自恰好一個終態、無重複。"""
    rng = random.Random(SEED)
    pol = {
        "version": 1, "lease_s": 60.0,
        "breaker": {"window_s": 60, "trip_count": 9999, "base_s": 1.0,
                    "max_s": 2.0, "jitter": 0},
        "egress_gate": {"rate_per_min": 120.0, "burst": 2},
        "buckets": {"A": bucket(rate=600000.0)},
        "domains": {"127.0.0.1": "A"},
    }
    gov, clk = make(tmp_path, pol)
    wq = queue.Queue()
    for i in range(20):
        to = rng.uniform(0.2, 1.2)
        threading.Thread(target=lambda to=to, i=i: wq.put(
            (i, gov.acquire("A", f"op{i}", timeout_s=to))), daemon=True).start()
    t_end = clk.t + 2.0
    results = []
    while len(results) < 20:           # 注水∕到期∕排程交錯泵
        clk.advance(0.05)
        with gov.cond:
            gov._expire_due(clk.t)
            gov._scheduler_pass(clk.t)
        time.sleep(0.002)              # 等待者緒真實喚醒窗
        while True:
            try:
                results.append(wq.get_nowait())
            except queue.Empty:
                break
        assert clk.t < t_end + 5.0, f"G05 只收回 {len(results)}/20"
    tags = sorted(t for t, _ in results)
    assert tags == list(range(20))     # 恰好每人一筆、不重不漏
    for _, r in results:
        assert ("permit" in r) or (r["deny"]["reason"]
                                   in ("wait_timeout", "rate_exhausted",
                                       "queued_ahead", "no_slot",
                                       "global_rate_exhausted"))
    assert gov.gate_state()["waiters"]["A"] == 0
