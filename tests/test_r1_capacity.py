"""R1（12-17 專家包）真 daemon 驗收：容量守衛 × 預留部署。

①無預留（64/128 起手）熱啟用 256-waiter 預設閘 → restart_required、
   舊政策續跑、policy_get 報的容量與實際分配一致（SPEC §6.7.2）。
②預留 280/640 部署下，默認 256-waiter 飽和：超出者收 queue_full
   （不是 server_overloaded）——提案 §2 容量算術 workers=total+24
   在真實 socket 面成立。
只打 127.0.0.1 的 daemon socket，無外部網路。
"""
import collections
import threading

import conftest  # noqa: F401  daemon 肅清 fixture
from conftest import base_policy

BANK_LOCK = threading.Lock()


def _no_server_policy():
    p = base_policy()
    p.pop("server")            # 未顯式預留：停用起手 effective 64/128
    return p


def test_hot_enable_without_reservation_rejected_real_socket(daemon_factory):
    d = daemon_factory(policy=_no_server_policy())
    pol = d.result("policy_get")["policy"]
    assert pol["server"]["max_workers"] == 64
    assert pol["server"]["max_connections"] == 128
    assert d.result("gate_state")["enabled"] is False

    # 熱啟用預設 256-waiter 閘：進程只照 64/128 分配了 48 acquire 工作緒
    gated = _no_server_policy()
    gated["egress_gate"] = {"rate_per_min": 60, "burst": 2}
    d.rewrite_policy(gated)
    d.result("policy_get")            # policy_get 內含 reload_if_changed：觸發重载
    d.wait_for_event("policy_reload_failed", timeout=10)
    assert d.result("gate_state")["enabled"] is False    # 舊政策續跑
    pol2 = d.result("policy_get")["policy"]
    # 報告面與實際分配一致：整檔拒絕後不得出現 280/640 謊言
    assert pol2["server"]["max_workers"] == 64
    assert pol2["server"]["max_connections"] == 128
    # 服務未受影響
    assert "permit" in d.result("acquire", {"bucket": "fixture", "op": "op"})


def test_reserved_280_640_default_gate_saturation_is_queue_full(daemon_factory):
    p = base_policy()          # 工廠已顯式預留 280/640（提案 §2 運轉姿態）
    p["egress_gate"] = {"rate_per_min": 1, "burst": 1}   # 默認 256 waiters
    d = daemon_factory(policy=p)
    gs = d.result("gate_state")
    assert gs["enabled"] is True
    # 默認 256 waiters：正規化政策面為容量正典（gate_state 不重複報容量）
    assert d.result("policy_get")["policy"]["egress_gate"][
        "max_waiters_total"] == 256

    n = 270                    # 1 證 + 256 WAITING + 14 個應收 queue_full
    counts = collections.Counter()
    other = []

    def one(i):
        r = d.rpc("acquire", {"bucket": "fixture", "op": f"op{i}",
                              "timeout_s": 8.0}, timeout=40)
        if "permit" in r.get("result", {}):
            kind = "pass"
        elif "result" in r and r["result"].get("deny"):
            kind = r["result"]["deny"]["reason"]
        elif "error" in r:
            kind = f"error:{r['error']['code']}"
        else:
            kind = "unknown"
        with BANK_LOCK:
            if kind in ("pass", "queue_full", "server_overloaded",
                        "wait_timeout"):
                counts[kind] += 1
            else:
                other.append(kind)

    ts = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(90)
    assert not other, other[:5]
    assert counts["server_overloaded"] == 0, counts   # 預留足夠：不得誤報過載
    assert counts["pass"] == 1                        # burst=1、rate=1/min
    assert counts["queue_full"] >= 1                  # 超出 256 者 = queue_full
    assert counts["wait_timeout"] >= 1              # 排隊者到時限正常離隊
    pol = d.result("policy_get")["policy"]
    assert pol["server"]["max_workers"] == 280
    assert pol["server"]["max_connections"] == 640
