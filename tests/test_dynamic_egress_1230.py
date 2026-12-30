"""IP 輪替制 dynamic 出口（Ed 12-30 准「租售交叉跑、共用 350 頁/日/出口 IP、
重撥須同意」）。

覆蓋四條契約：
1. dynamic 桶：客戶端按實際 IP 宣告出口 → daemon 依名自動立帳，每顆 IP
   日額/熔斷/計數獨立、不連坐；同 IP 重現＝續帳（不重開）。
2. 出口識別格式閘：不合法名稱 fail-closed 拒絕（帳本爆炸/注入防護）。
3. 未宣告出口 → 落 @local（舊裸名時代帳本的延續身分）＋審計留痕。
4. 反饋規則 daily_after_block：該 IP 終身被標（403）後日額自動收，
   乾淨 IP 不連坐；status 顯示的是收後的有效日額。
另：政策校驗（dynamic 關鍵字、daily_after_block ≤ daily）。
"""
import pytest
import yaml

from conftest import base_policy
from egressd import policy as policy_mod
from egressd.policy import PolicyError

# 观察用全域熔斷：門檻拉高，讓 403 只計終身案底、不觸熔斷（降額測專用）
BR = {"window_s": 60, "trip_count": 9, "forbidden_window_s": 600,
      "forbidden_trip_count": 9, "base_s": 1.0, "max_s": 4.0, "jitter": 0}


def _dyn(**over):
    cfg = {"rate_per_min": 60000, "burst": 50, "concurrency": 4,
           "daily": 10000, "egresses": "dynamic"}
    cfg.update(over)
    return base_policy(buckets={"dx": cfg}, breaker=BR)


# ---------- 政策校驗 ----------
def test_policy_dynamic_validations(tmp_path):
    def load(buckets):
        f = tmp_path / "p.yaml"
        f.write_text(yaml.safe_dump(base_policy(buckets=buckets)),
                     encoding="utf-8")
        return policy_mod.load(str(f))

    good = {"rate_per_min": 60, "burst": 1, "egresses": "dynamic"}
    assert load({"dx": good})[0]["buckets"]["dx"]["egresses"] == "dynamic"
    # dynamic 不是出口名、是模式：list 混入 'dynamic' 仍屬非法
    with pytest.raises(PolicyError):
        load({"dx": {**good, "egresses": ["local", "dynamic"]}})
    # daily_after_block：需正整數、且 ≤ daily（被標後只能收不能放）
    assert load({"dx": {**good, "daily": 350,
                        "daily_after_block": 250}})[0]
    for bad in ({**good, "daily": 350, "daily_after_block": 351},
                {**good, "daily": 350, "daily_after_block": 0},
                {**good, "daily": 350, "daily_after_block": 2.5}):
        with pytest.raises(PolicyError):
            load({"dx": bad})


# ---------- 動態立帳與帳本隔離 ----------
def test_dynamic_spawn_separate_ledgers(daemon_factory):
    d = daemon_factory(policy=_dyn(daily=2, daily_after_block=2))
    r1 = d.acquire(bucket="dx", egress="ip-aaaaaaaaaaaa")
    assert r1["permit"]["bucket"] == "dx@ip-aaaaaaaaaaaa"
    d.wait_for_event("egress_instance_born")
    d.complete(r1["permit"]["permit_id"])
    # 第二顆 IP：獨立立帳——第一顆已用 1/2，不佔它額度
    r2 = d.acquire(bucket="dx", egress="ip-bbbbbbbbbbbb")
    assert r2["permit"]["bucket"] == "dx@ip-bbbbbbbbbbbb"
    d.complete(r2["permit"]["permit_id"])
    # ip-a 用滿 2/2 → 日額拒；ip-b 只 1/2 → 仍放行（不連坐）
    r3 = d.acquire(bucket="dx", egress="ip-aaaaaaaaaaaa")
    d.complete(r3["permit"]["permit_id"])
    e = d.acquire(bucket="dx", egress="ip-aaaaaaaaaaaa", timeout_s=0.3)
    assert e["deny"]["reason"] == "daily_budget"
    r4 = d.acquire(bucket="dx", egress="ip-bbbbbbbbbbbb")
    assert r4["permit"]["bucket"] == "dx@ip-bbbbbbbbbbbb"
    # 同 IP 再見＝續同一本帳（帳本接續、非重開：used 延續累計）
    st = d.result("state", {"bucket": "dx@ip-aaaaaaaaaaaa"})
    assert st["daily"]["used"] == 2


def test_dynamic_egress_format_gate(daemon_factory):
    d = daemon_factory(policy=_dyn())
    for bad in ("bad name", "a@b", "@x", "ip-" + "z" * 62, "日本語"):
        e = d.error("acquire", {"bucket": "dx", "op": "t", "egress": bad})
        assert e["class"] == "DENY_POLICY" and e["code"] == "unknown_egress", bad
    # 合法：點、底線、連字（IPv4 直用也行，但慣例是 ip-<指紋>）
    assert d.acquire(bucket="dx", egress="ip-1.2_3-4")["permit"]


def test_dynamic_default_falls_to_local(daemon_factory):
    d = daemon_factory(policy=_dyn())
    st = d.result("state", {"bucket": "dx"})
    assert set(st) == {"dx@local"}              # 保底預設實例
    r = d.acquire(bucket="dx")                  # 未宣告 → @local 舊帳延續
    assert r["permit"]["bucket"] == "dx@local"
    d.wait_for_event("egress_defaulted")


# ---------- 反饋規則：被標自動收，乾淨 IP 不連坐 ----------
def test_daily_after_block_downgrade(daemon_factory):
    d = daemon_factory(policy=_dyn(daily=3, daily_after_block=1))
    # ip-a 吃一次 403（熔斷門檻已拉高不觸鎖，只留終身案底）
    r = d.acquire(bucket="dx", egress="ip-aaaaaaaaaaaa")
    d.complete(r["permit"]["permit_id"], http_status=403)
    # ip-a 案底生效：有效日額收 1、已用 1 → 即刻 daily_budget
    e = d.acquire(bucket="dx", egress="ip-aaaaaaaaaaaa", timeout_s=0.3)
    assert e["deny"]["reason"] == "daily_budget"
    st_a = d.result("state", {"bucket": "dx@ip-aaaaaaaaaaaa"})
    assert st_a["daily"]["limit"] == 1          # status 顯示收後值
    # ip-b 乾淨：仍拿滿 3 頁才收（不連坐）
    for _ in range(3):
        rb = d.acquire(bucket="dx", egress="ip-bbbbbbbbbbbb")
        d.complete(rb["permit"]["permit_id"], http_status=200)
    st_b = d.result("state", {"bucket": "dx@ip-bbbbbbbbbbbb"})
    assert st_b["daily"]["limit"] == 3 and st_b["daily"]["used"] == 3
    e2 = d.acquire(bucket="dx", egress="ip-bbbbbbbbbbbb", timeout_s=0.3)
    assert e2["deny"]["reason"] == "daily_budget"   # 正常用盡，非降額


# ---------- 生命週期：政策熱重載不清 dynamic IP 帳 ----------
def test_dynamic_instances_survive_policy_reload(daemon_factory):
    d = daemon_factory(policy=_dyn(daily=5))
    r = d.acquire(bucket="dx", egress="ip-aaaaaaaaaaaa")
    d.complete(r["permit"]["permit_id"])
    used0 = d.result("state", {"bucket": "dx@ip-aaaaaaaaaaaa"})["daily"]["used"]
    assert used0 == 1
    # 熱重載（正典套路：rewrite_policy + 觸發重載的 RPC）
    d.rewrite_policy(_dyn(daily=6))
    d.result("policy_get", {})
    d.wait_for_event("policy_reload", timeout=8)
    st = d.result("state", {"bucket": "dx@ip-aaaaaaaaaaaa"})
    assert st["daily"]["used"] == used0         # 帳本存活（未退役清零）