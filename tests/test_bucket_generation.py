"""第 5 步 B（提案 §9＋§11）：桶 (name, generation) 退役帳簿。

紅基準（本刀之前代碼實測失敗點）：
  1. 桶退役後重新加名＝舊帳簿直接沿用：在途 permit 錯世代之間亂竄；
  2. 退役無 bucket_removed 遣散路徑（等待者等到 wait_timeout）；
  3. 舊名 late complete 落到新世代帳簿 → 熔斷/槽位重複計入；
  4. 重啟後退役世代帳簿整個消失 → 在途 permit 成孤兒。
"""
import json
import threading
import time

import pytest

from egressd import core
from egressd.audit import AuditLog
from egressd.core import Governor, RpcError
from egressd.statestore import NullStore, StateStore


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def bkt(rate=60000.0, burst=1000, conc=8, lease=10, protected=False):
    return {"rate_per_min": rate, "burst": burst, "concurrency": conc,
            "daily": 1000000, "protected": protected, "lease_s": lease}


def write_policy(path, buckets):
    pol = {"version": 1, "lease_s": 3.0,
           "breaker": {"window_s": 60, "trip_count": 2, "base_s": 1.0,
                       "max_s": 4.0, "jitter": 0},
           "buckets": buckets, "domains": {}}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(pol, f, ensure_ascii=False)


@pytest.fixture
def env(tmp_path):
    p = tmp_path / "p.json"
    write_policy(str(p), {"A": bkt(burst=1, conc=1, lease=10),
                          "B": bkt()})
    clk = Clock()
    audit = AuditLog(str(tmp_path / "audit.jsonl"))
    gov = Governor(policy_path=str(p), audit=audit, seed=1,
                   store=NullStore(), clock=clk)
    return {"p": str(p), "clk": clk, "audit": audit, "gov": gov,
            "tmp": tmp_path}


def reload(env):
    env["gov"].reload_if_changed(force_audit=True)


def test_retire_cancels_waiters_and_ledger_is_separate(env):
    gov = env["gov"]
    pid = gov.acquire("A", "op")["permit"]["permit_id"]
    out = {}

    def wait():
        out.update(gov.acquire("A", "op", timeout_s=120).get("deny", {}))

    th = threading.Thread(target=wait, daemon=True)
    th.start()
    time.sleep(0.3)                       # 確認已入列
    write_policy(env["p"], {"B": bkt()})  # A 退役
    reload(env)
    th.join(3)
    assert not th.is_alive()
    assert out.get("reason") == "bucket_removed"
    assert out.get("retry_after_s") is None    # 重試無意義
    # 舊名拒發新證
    with pytest.raises(RpcError) as ei:
        gov.acquire("A", "op")
    assert ei.value.code == "unknown_bucket"
    # 在途 permit 對退役世代結案：正常結帳（未過期＝非 late），不動現行桶
    r = gov.complete(pid, outcome={"http_status": 200})
    assert r["ok"] and r["retired"] and not r["late"]
    assert gov.state["B"].counters["completed"] == 0
    # 同名重加＝新世代；舊 permit 對新世代不可見
    write_policy(env["p"], {"A": bkt(), "B": bkt()})
    reload(env)
    assert gov.state["A"].generation == 2
    assert "permit" in gov.acquire("A", "op")
    # 舊 permit 再結案：落回 gen1 冪等（duplicate），絕不錯計到新世代熔斷
    r2 = gov.complete(pid, outcome={"http_status": 500})
    assert r2["ok"] and r2["duplicate"]
    assert gov.retired[("A", 1)].counters["completed"] == 1   # 不重複計數
    assert gov.state["A"].counters["errors"] == 0   # 不錯扣新世代熔斷


def test_reap_survives_retirement(env):
    gov = env["gov"]
    pid = gov.acquire("A", "op")["permit"]["permit_id"]   # lease 10s（假鐘）
    write_policy(env["p"], {"B": bkt()})
    reload(env)
    env["clk"].advance(11)
    gov._reap_all()
    rb = gov.retired[("A", 1)]
    assert rb.closed and rb.closed[0]["permit_id"] == pid
    assert rb.closed[0]["reaped"] and not rb.closed[0]["settled"]
    # 過期後才回的結案：仍算到退役世代帳上
    r = gov.complete(pid, outcome={"http_status": 200})
    assert r["ok"] and r["late"] and r["retired"]


def test_generation_cap_is_validation_failure(env, monkeypatch):
    gov = env["gov"]
    for buckets in ({"B": bkt()},                    # 退 gen1
                    {"A": bkt(), "B": bkt()},        # 加 gen2
                    {"B": bkt()},                    # 退 gen2
                    {"A": bkt(), "B": bkt()}):       # 加 gen3
        write_policy(env["p"], buckets)
        reload(env)
    assert gov._gen_used["A"] == 3
    assert gov.state["A"].generation == 3
    monkeypatch.setattr(core, "MAX_GENERATIONS_PER_NAME", 3)
    write_policy(env["p"], {"B": bkt()})              # 退 gen3（合法）
    reload(env)
    write_policy(env["p"], {"A": bkt(), "B": bkt()})  # 要 gen4：超限
    reload(env)
    assert "A" not in gov.state                       # 現行政策不變
    assert ("A", 3) in gov.retired
    txt = open(env["audit"].path, encoding="utf-8").read()
    assert "policy_reload_failed" in txt


def test_restart_keeps_retired_ledger(env, tmp_path):
    d = tmp_path / "state"
    audit = env["audit"]
    store1 = StateStore(str(d), audit)
    try:
        gov1 = Governor(policy_path=env["p"], audit=audit, seed=1,
                        store=store1, clock=Clock())
        store1.load(gov1)
        pid = gov1.acquire("A", "op")["permit"]["permit_id"]
        write_policy(env["p"], {"B": bkt()})
        gov1.reload_if_changed(force_audit=True)
        store1.write_snapshot(gov1, truncate_journal=False)
    finally:
        store1.close()
    # 重啟（政策已無 A）
    audit2 = AuditLog(str(tmp_path / "audit2.jsonl"))
    store2 = StateStore(str(d), audit2)
    try:
        gov2 = Governor(policy_path=env["p"], audit=audit2, seed=1,
                        store=store2, clock=Clock())
        store2.load(gov2)
        assert ("A", 1) in gov2.retired
        r = gov2.complete(pid, outcome={"http_status": 200})
        assert r["ok"] and r["retired"]
        with pytest.raises(RpcError) as ei:
            gov2.acquire("A", "op")
        assert ei.value.code == "unknown_bucket"
    finally:
        store2.close()


def test_replay_of_removed_bucket_permit_not_orphaned(env, tmp_path):
    """崩潰窗口（退役前快照未寫）：日誌重放把已刪名的 permit 接進合成世代。"""
    d = tmp_path / "state2"
    audit = env["audit"]
    store1 = StateStore(str(d), audit)
    try:
        gov1 = Governor(policy_path=env["p"], audit=audit, seed=1,
                        store=store1, clock=Clock())
        store1.load(gov1)
        pid = gov1.acquire("A", "op")["permit"]["permit_id"]   # EV_ACQ 落日誌
    finally:
        store1.close()
    write_policy(env["p"], {"B": bkt()})   # 政策刪 A（未跑過 reload）
    audit2 = AuditLog(str(tmp_path / "audit3.jsonl"))
    store2 = StateStore(str(d), audit2)
    try:
        gov2 = Governor(policy_path=env["p"], audit=audit2, seed=1,
                        store=store2, clock=Clock())
        store2.load(gov2)
        assert any(n == "A" for (n, _) in gov2.retired)    # 合成世代接帳
        r = gov2.complete(pid, outcome={"http_status": 200})
        assert r["ok"] and r["retired"]
    finally:
        store2.close()
