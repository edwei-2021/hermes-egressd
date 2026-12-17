"""G06 優先序／拒因（提案 §12 G06）：真實 RPC 的排隊、插隊防護、拒因優先序。

客戶端映射（_DENY_MAP 全表）已由 tests/test_client_l02.py 覆蓋，本案對接
真實 daemon 的 server 端語意。零外部站點。
"""
import json
import socket
import threading
import time

import pytest

from conftest import DaemonCtl, base_policy


@pytest.fixture
def ctl(tmp_path):
    ds = []

    def make(**kw):
        d = DaemonCtl(tmp_path, **kw)
        ds.append(d)
        return d
    yield make
    for d in ds:
        d.kill9()


def bucket(**over):
    b = {"rate_per_min": 600000, "burst": 1000, "concurrency": 200,
         "protected": False}
    b.update(over)
    return b


def gate(**over):
    g = {"rate_per_min": 600000, "burst": 1000,
         "max_waiters_total": 256, "max_waiters_per_bucket": 128}
    g.update(over)
    return g


def acquire_waiter(d, out, idx, timeout_s, delay=0.0):
    """背景等待者：回包抵達序作為 FIFO 順序證據。"""
    def body():
        time.sleep(delay)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(30)
        try:
            s.connect(d.sock)
            s.sendall((json.dumps({"id": 1, "method": "acquire",
                                   "params": {"bucket": "fixture",
                                              "op": f"g06-{idx}",
                                              "timeout_s": timeout_s}})
                       + "\n").encode())
            buf = b""
            while not buf.endswith(b"\n"):
                c = s.recv(65536)
                if not c:
                    break
                buf += c
            out[idx] = (time.time(), json.loads(buf.decode("utf-8")))
        finally:
            s.close()
    t = threading.Thread(target=body)
    t.start()
    return t


def deny_reason(frame):
    r = frame.get("result", frame)
    if "deny" in r:
        return r["deny"]["reason"]
    if "error" in frame:
        return frame["error"]["code"]
    return None


def test_burst1_head_consumes_token_newcomer_global_rate_exhausted(ctl):
    d = ctl(policy=base_policy(buckets={"fixture": bucket()},
                               egress_gate=gate(burst=1, rate_per_min=60)))
    first = d.acquire(op="g06-head", timeout_s=0)
    assert "permit" in first, first                   # 唯一 token 被頭部吃掉
    out = {}
    t = acquire_waiter(d, out, 0, 8.0)                # head 排隊等回填
    time.sleep(0.15)
    st = d.result("gate_state")
    assert st["waiters_total"] >= 1
    # 同桶已有等待者：新到者即刻被擋（queued_ahead），不插隊
    n1 = d.acquire(op="g06-new", timeout_s=0)
    assert deny_reason(n1) == "queued_ahead", n1
    t.join(15)
    assert "permit" in out[0][1]["result"], out[0]    # 頭部等到 token＝消費
    # 空队列時的全新來客看到全域原因
    n2 = d.acquire(op="g06-new2", timeout_s=0)
    assert deny_reason(n2) == "global_rate_exhausted", n2


def test_burst128_bounded_pass_yields_and_fifo(ctl):
    """Burst 128＋>64 queued：註冊期慢補水(1/s)確保隊列堆積，斷言後快補水放乾。

    12-17 CI 假紅教訓：註冊與補水赛跑時，慢 runner 上 peak 會貼邊（實測 64）。
    改為註冊期 rate=60/min（1/s）→ 80 位註冊期間僅放 ~2 位，峰值 ~78，邊界穩。
    """
    d = ctl(policy=base_policy(buckets={"fixture": bucket()},
                               egress_gate=gate(burst=128,
                                                rate_per_min=60)))
    for i in range(400):                              # burst 排到見底
        f = d.acquire(op=f"g06-drain{i}", timeout_s=0)
        if deny_reason(f) == "global_rate_exhausted":
            break
    else:
        pytest.fail("128 burst 排不到零")
    out = {}
    ts = [acquire_waiter(d, out, i, 60.0) for i in range(80)]
    deadline = time.time() + 5
    peak = 0
    while time.time() < deadline:
        peak = max(peak, d.result("gate_state")["waiters_total"])
        if peak > 64:
            break
        time.sleep(0.01)
    assert peak > 64, f"提案要求 >64 queued，實測峰值 {peak}"
    # 排空進行中（有合格存量）：新來客（timeout 0）必須拿到 queued_ahead。
    # 補水瞬間 tokens 可能短暫≥1，於 2 秒窗口內必出現 queued_ahead 即合格。
    got = None
    deadline = time.time() + 2
    while time.time() < deadline:
        n = d.acquire(op="g06-jump", timeout_s=0)
        got = deny_reason(n)
        if got == "queued_ahead":
            break
        assert got in ("global_rate_exhausted", "no_slot") or \
            "permit" in n.get("result", n), n
        time.sleep(0.04)
    assert got == "queued_ahead", n
    # 註冊完成→改快補水把隊列放乾（提案：有合格工作時 bounded pass 持續發證）
    d.rewrite_policy(base_policy(buckets={"fixture": bucket()},
                                 egress_gate=gate(burst=128,
                                                  rate_per_min=6000)))
    d.result("state", {"bucket": "fixture"})   # 觸發 reload（gate_state 唯讀不觸發）
    for t in ts:
        t.join(60)
    granted = [i for i, (ts_, f) in out.items()
               if "permit" in f.get("result", f)]
    assert len(granted) == 80, len(granted)
    # 大場景只斷言「>64 queued＋不插隊」；全序由 test_same_bucket_fifo_deterministic
    # 用確定性註冊序驗（thread 微延遲無法保證入隊序，不作數）


def test_same_bucket_fifo_deterministic(ctl):
    """逐一看板註冊（waiters_total 每次 +1 才發下一位）→ 發證序必須同序。"""
    d = ctl(policy=base_policy(buckets={"fixture": bucket()},
                               egress_gate=gate(burst=1, rate_per_min=60)))
    assert "permit" in d.acquire(op="g06-head", timeout_s=0)  # tokens 0
    out = {}
    ts = []
    for i in range(5):
        expect = i                      # 前 i 位已在隊
        t = acquire_waiter(d, out, i, 15.0)
        ts.append(t)
        deadline = time.time() + 3
        seen = False
        while time.time() < deadline:
            wt = d.result("gate_state")["waiters"].get("fixture", 0) \
                if isinstance(d.result("gate_state")["waiters"], dict) else 0
            if wt >= expect + 1:
                seen = True
                break
            time.sleep(0.01)
        assert seen, f"第 {i} 位等待者未入隊"
    for t in ts:
        t.join(20)
    seq = []
    for ev in d.audit():
        if ev.get("event") == "acquire_ok" and str(ev.get("op", "")).startswith("g06-"):
            tag = str(ev["op"])[4:]
            if tag.isdigit():
                seq.append(int(tag))
    assert seq == sorted(seq), f"FIFO 被插隊（server 稽核序）：{seq}"
    assert len(seq) == 5, seq


def test_positive_timeout_queue_full(ctl):
    d = ctl(policy=base_policy(buckets={"fixture": bucket()},
                               egress_gate=gate(burst=1, rate_per_min=6,
                                                max_waiters_per_bucket=2)))
    assert "permit" in d.acquire(op="g06-1", timeout_s=0)
    out = {}
    ts = [acquire_waiter(d, out, i, 9.0, delay=0.05 * i) for i in range(2)]
    deadline = time.time() + 4
    while time.time() < deadline:
        if d.result("gate_state")["waiters_total"] >= 2:
            break
        time.sleep(0.05)
    t0 = time.monotonic()
    third = d.acquire(op="g06-3rd", timeout_s=0.5)    # 正值逾時＋隊列已滿
    assert deny_reason(third) == "queue_full", third
    assert time.monotonic() - t0 < 0.4                # 即刻拒，不佔等待
    for t in ts:
        t.join(12)


def test_local_rate_precedence_over_global(ctl):
    pol = base_policy(
        buckets={"fixture": bucket(rate_per_min=60, burst=1)},
        egress_gate=gate(burst=8, rate_per_min=600000))
    d = ctl(policy=pol)
    assert "permit" in d.acquire(op="g06-l1", timeout_s=0)
    n = d.acquire(op="g06-l2", timeout_s=0)
    # 區域桶額度耗盡優先暴露（全域明明還有水）
    assert deny_reason(n) == "rate_exhausted", n


def test_no_slot_precedence(ctl):
    pol = base_policy(buckets={"fixture": bucket(concurrency=1)},
                      egress_gate=gate(burst=8, rate_per_min=600000))
    d = ctl(policy=pol, lease_s=120)
    assert "permit" in d.acquire(op="g06-c1", timeout_s=0)
    n = d.acquire(op="g06-c2", timeout_s=0)
    assert deny_reason(n) == "no_slot", n


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
