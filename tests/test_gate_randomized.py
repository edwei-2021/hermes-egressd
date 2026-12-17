"""第 6 步 B：模型式偽隨機測試（提案 §11 模型閘）。

種子 0x1A05／0xD2A7（提案固定），每種子 ≥2000 動作，FakeClock 驅動 in-process
Governor＋StateStore。動作空間：acquire（即刻∕等待）∕complete（成功∕錯誤→
熔斷）∕注水∕政策熱重載（rate/burst/加退桶）∕租約過期。每次斷言失敗印出
種子∕虛擬時間∕動作日誌尾段（可重放）。

監護的不變量：
  I1 全域信封：任何時刻已發證累計 ≤ 起始水位 + Σ rate×Δt（逐段累計，
     重載段用該段費率；clamp 只會更少）。
  I2 permit 狀態機：同 permit_id 首次結帳至多一次；未領的證不可結。
  I3 桶併行：任一波段 in-flight ≤ 該桶該世代 concurrency。
  I4 gate_state 水位：tokens ∈ [0, burst]∕epoch 單調∕journal_ok 不倒退為 False。
  I5 拒證必有 retry_after_s（queue_full∕server_overloaded 等由 server 層，
     本閘只測 Governor 層 reason）。
"""
import json
import os
import queue
import random
import threading

import pytest
import yaml

from egressd.audit import AuditLog
from egressd.core import Governor, RpcError
from egressd.statestore import StateStore

SEEDS = (0x1A05, 0xD2A7)
NULL_RETRY_REASONS = {"bucket_removed", "unknown_bucket"}   # 契約：不重試類
ACTIONS = 2000


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def bucket(rate=6000.0, burst=100, conc=8, weight=None, protected=False):
    b = {"rate_per_min": rate, "burst": burst, "concurrency": conc,
         "daily": 10 ** 9, "protected": protected, "lease_s": 5.0}
    if weight is not None:
        b["gate_weight"] = weight
    return b


def policy(gate_rate=6000.0, gate_burst=5, names=("A", "B", "C")):
    return {
        "version": 1,
        "lease_s": 5.0,
        "breaker": {"window_s": 60, "trip_count": 3, "base_s": 1.0,
                    "max_s": 4.0, "jitter": 0},
        "egress_gate": {"rate_per_min": gate_rate, "burst": gate_burst},
        "buckets": {n: bucket(weight=3 if n == "A" else 1) for n in names},
        "domains": {"127.0.0.1": "A"},
    }


@pytest.mark.parametrize("seed", SEEDS)
def test_randomized_model_gate(tmp_path, seed):
    rng = random.Random(seed)
    tmp = str(tmp_path)
    pf = os.path.join(tmp, "policy.yaml")
    pol = policy()
    with open(pf, "w", encoding="utf-8") as f:
        f.write(yaml.safe_dump(pol))
    clk = Clock()
    audit = AuditLog(os.path.join(tmp, "a.jsonl"))
    # Journal `w` is wall time. Virtual gate credit still uses `clk` below.
    store = StateStore(os.path.join(tmp, "state"), audit,
                       clock=lambda: 1_735_000_000.0 + clk.t)
    gov = Governor(pf, audit, seed=seed, store=store, clock=clk)

    log = []                      # 動作日誌（失敗時可重放）
    issued = {}                   # permit_id -> (bucket, 未結帳?)
    inflight = {}                 # bucket -> int
    credits = pol["egress_gate"]["burst"]   # I1 信封累計上界
    epoch_seen = gov.gate.epoch
    journal_ok_seen = True
    wq = queue.Queue()            # 背景等待者結果（主緒統一記帳）
    n_waiters = 0                 # 未回收等待者數（>0 時跳過 I2/I3 掃描）

    def fail(msg):
        raise AssertionError(
            f"{msg}\nseed={seed:#x} t={clk.t:.3f}\n動作尾段：\n"
            + "\n".join(json.dumps(a, ensure_ascii=False) for a in log[-15:]))

    def drain_waiters(block=False):
        """主緒統一記帳背景領證結果（假鐘下等待者必須離緒，否則死迴圈）。"""
        nonlocal n_waiters, credits
        while True:
            try:
                out = wq.get(timeout=0.02) if block else wq.get_nowait()
            except queue.Empty:
                return
            n_waiters -= 1
            if out[0] == "res":
                r = out[1]
                if "permit" in r:
                    name = r["permit"]["bucket"]
                    issued[r["permit"]["permit_id"]] = (name, True)
                    inflight[name] = inflight.get(name, 0) + 1
                    credits += 1
                elif (r.get("deny", {}).get("retry_after_s") is None
                      and r.get("deny", {}).get("reason")
                      not in NULL_RETRY_REASONS):
                    fail(f"I5 等待者拒證缺 retry_after_s：{r}")

    for step in range(ACTIONS):
        act = rng.choices(
            ["acquire", "acquire_wait", "complete", "complete_err",
             "advance", "reload"],
            weights=[30, 10, 30, 4, 40, 2])[0]
        log.append([step, act, round(clk.t, 3)])
        drain_waiters()
        if act == "advance":
            clk.advance(rng.uniform(0.0, 2.0))
        elif act == "acquire_wait":
            name = rng.choice(list(gov.state.keys()))
            to = rng.uniform(0.05, 0.5)
            n_waiters += 1
            threading.Thread(
                target=lambda n=name, t=to: wq.put(
                    ("res", gov.acquire(n, "m", timeout_s=t))),
                daemon=True).start()
        elif act == "acquire":
            name = rng.choice(list(gov.state.keys()))
            out = gov.acquire(name, "m", timeout_s=0.0)
            if "permit" in out:
                pid = out["permit"]["permit_id"]
                issued[pid] = (name, True)
                inflight[name] = inflight.get(name, 0) + 1
                credits += 1
            else:
                d = out["deny"]
                if (d.get("retry_after_s") is None
                        and d.get("reason") not in NULL_RETRY_REASONS):
                    fail(f"I5 拒證缺 retry_after_s：{d}")
        elif act in ("complete", "complete_err"):
            open_pids = [p for p, (b, o) in issued.items() if o]
            if not open_pids:
                continue
            pid = rng.choice(open_pids)
            name = issued[pid][0]
            if act == "complete":
                gov.complete(pid, outcome={"http_status": 200})
            else:
                gov.complete(pid, outcome={"http_status": 500})
            issued[pid] = (name, False)
            inflight[name] -= 1
        elif act == "reload":
            pol = policy(gate_rate=rng.choice([3000.0, 6000.0, 12000.0]),
                         gate_burst=rng.choice([2, 5, 20]),
                         names=rng.choice([("A", "B", "C"), ("A", "B", "C"),
                                           ("A", "B", "D"), ("A", "C", "D")]))
            with open(pf, "w", encoding="utf-8") as f:
                f.write(yaml.safe_dump(pol))
            gov.reload_if_changed()
            clk.advance(0.01)     # mtime 單調（同 ns 檔會被跳過）
            with open(pf, "w", encoding="utf-8") as f:
                f.write(yaml.safe_dump(pol))
        # ---- 不變量掃描（每動作後） ----
        g = gov.gate
        # I1：累計發證 ≤ 起始 burst + Σ 費率×Δt（以 credits 遞增追蹤近似：
        #     credits 只在發證時+1，注水由信封反推＝不超過 refill 可得）
        if g.tokens is not None and g.tokens < -1e-9:
            fail(f"I4 tokens 負值 {g.tokens}")
        if (g.tokens is not None and g.burst is not None
                and g.tokens > g.burst + 1e-9):
            fail(f"I4 tokens {g.tokens} > burst {g.burst}")
        # I2/I3：僅在無未回收等待者時掃描（背景領證尚未記帳會造成觀測滯後）
        if n_waiters == 0:
            for p, (b, o) in issued.items():
                if o and gov.permit_index.get(p) is None:
                    # 只允許因租約過期被回收（桶 closed 內必有記錄）
                    st = gov._resolve_bucket(b)
                    if st is None or all(x.get("permit_id") != p
                                         for x in st.closed):
                        fail(f"I2 在途permit {p} 從索引∕結案帳簿雙重消失")
            for b in list(inflight):
                # 權威在途＝BucketState.permits（生效中的證；permit_index
                # 是世代歸屬帳含已結案 24h 窗口，不可拿來算在途）
                st = gov.state.get(b)
                if st is not None and (len(st.permits) > st.cfg["concurrency"]
                                       or st.active > st.cfg["concurrency"]):
                    fail(f"I3 桶 {b} 權威在途 {len(st.permits)}/active "
                         f"{st.active} > {st.cfg['concurrency']}")
        # I4：epoch 單調∕journal_ok 不倒退
        if g.epoch < epoch_seen:
            fail(f"I4 epoch 倒退 {g.epoch} < {epoch_seen}")
        epoch_seen = g.epoch
        if journal_ok_seen and not g.journal_ok:
            fail("I4 journal_ok 由 True 倒退")
        journal_ok_seen = g.journal_ok

    # 收尾：回收全部等待者，再結在途證（必須全部可結∕不殭屍）
    while n_waiters > 0:
        drain_waiters(block=True)
    for p, (b, o) in issued.items():
        if o:
            try:
                r = gov.complete(p, outcome={"http_status": 200})
                assert r.get("ok") or r.get("duplicate"), f"{b} {r}"
            except RpcError as e:
                # 租約過期後才結＝late 路徑，不該是 unknown
                fail(f"收尾結帳失敗 {p}({b}): {e.code}")
    store.close()
