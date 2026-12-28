"""出口維度 B 案（docs/REQ-egress-dimension.md，Ed 12-28 開工令）。

覆蓋 Ed 三條口徑：
1. {桶×出口} 每組合獨立個體——節拍/日額/熔斷/計數零共享、熔斷不連坐、
   日額「每對各自」；未宣告出口的桶單一個體、不標出口（歸屬擱置）。
2. 跨出口同時性警報：同桶不同出口各自 ≥1 筆 403/429、時間差 ≤900 秒
   → 一則 cross_egress_alert；同窗口反覆互中不洗版（Ed 親定判準）。
3. 遷移：熱重載與重播重啟都把舊單一個體的熔斷＋日額抄給每對（保守：
   拆對不讓當日預算翻倍），計數器∕在途證只給主對（清單首位出口）。
"""
import pytest
import yaml

from conftest import base_policy
from egressd import policy as policy_mod
from egressd.policy import PolicyError

# 觀察用全域熔斷：門檻拉高，讓 403/429 只記事件簿、不觸熔斷（警報測專用）
BR = {"window_s": 60, "trip_count": 9, "forbidden_window_s": 600,
      "forbidden_trip_count": 9, "base_s": 1.0, "max_s": 4.0, "jitter": 0}


def _xb(**over):
    cfg = {"rate_per_min": 60000, "burst": 50, "concurrency": 4,
           "daily": 10000, "egresses": ["local", "float"]}
    cfg.update(over)
    return base_policy(buckets={"xb": cfg}, breaker=BR)


# 鎖測／遷移用：板凳(3000s) < 硬鎖 base(3600s)（政策校驗鐵律），同生產尺度
BRX = dict(BR, base_s=3600.0, max_s=7200.0)


# ---------- 政策校驗 ----------
def test_policy_egress_validation(tmp_path):
    def load(buckets):
        p = base_policy(buckets=buckets)
        f = tmp_path / "p.yaml"
        f.write_text(yaml.safe_dump(p), encoding="utf-8")
        return policy_mod.load(str(f))

    good = {"rate_per_min": 60, "burst": 1, "egresses": ["local", "float"]}
    assert load({"xb": good})[0]["buckets"]["xb"]["egresses"] == \
        ["local", "float"]
    for bad in ({**good, "egresses": "local"},          # 非清單
                {**good, "egresses": []},               # 空清單
                {**good, "egresses": ["local", "local"]},  # 重複
                {**good, "egresses": ["fixed"]}):       # 未知出口名
        with pytest.raises(PolicyError):
            load({"xb": bad})
    # 桶名保留字 '@'：實例鍵 bucket@egress 的專用分隔符
    with pytest.raises(PolicyError):
        load({"b@a": {"rate_per_min": 60, "burst": 1}})


# ---------- 個體拆分與出口判定 ----------
def test_instance_split_and_egress_resolution(daemon_factory):
    d = daemon_factory(policy=_xb())
    st = d.result("state", {"bucket": "xb"})
    assert set(st) == {"xb@local", "xb@float"}        # 基名不再是個體
    assert st["xb@local"]["egress"] == "local"
    assert st["xb@local"]["base"] == "xb"
    # 單對檢視仍可用（實例鍵直查）
    assert d.result("state", {"bucket": "xb@float"})["base"] == "xb"
    # 未宣告出口 → 落政策清單首位（local＝原單一個體延續身分）＋留痕
    r = d.acquire(bucket="xb")
    assert r["permit"]["bucket"] == "xb@local"
    d.wait_for_event("egress_defaulted")
    # 宣告 float → float 個體
    r2 = d.acquire(bucket="xb", egress="float")
    assert r2["permit"]["bucket"] == "xb@float"
    d.complete(r["permit"]["permit_id"])
    d.complete(r2["permit"]["permit_id"])
    # 宣告未開放出口 → fail-closed 拒絕
    e = d.error("acquire", {"bucket": "xb", "op": "t", "egress": "wan"})
    assert e["class"] == "DENY_POLICY" and e["code"] == "unknown_egress"
    # 未宣告出口的桶（歸屬擱置，Ed 裁）帶 egress → 拒絕
    e2 = d.error("acquire", {"bucket": "fixture", "op": "t", "egress": "local"})
    assert e2["code"] == "egress_not_allowed"


# ---------- 熔斷不連坐＋人工復位 ----------
def test_breaker_no_collective_punishment(daemon_factory):
    br = dict(BRX, forbidden_trip_count=1, soft_lock_s=3000.0)
    cfg = {"rate_per_min": 60000, "burst": 50, "concurrency": 4,
           "daily": 10000, "egresses": ["local", "float"], "breaker": br}
    d = daemon_factory(policy=base_policy(buckets={"xb": cfg}, breaker=BRX))
    pid = d.permit(bucket="xb", egress="local")
    d.complete(pid, http_status=403)                  # 一次 403 → 板凳
    st = d.result("state", {"bucket": "xb@local"})["breaker"]
    assert st["open"] is True and st["soft_open"] is True
    # 不連坐：另一出口照常領證
    r = d.acquire(bucket="xb", egress="float")
    assert "permit" in r
    d.complete(r["permit"]["permit_id"])
    # 本組合拒絕
    assert d.acquire(bucket="xb", egress="local")["deny"]["reason"] == \
        "breaker_open"
    # 人工復位給基名＝清該桶所有組合（熔斷各管各，復位要能一次清）
    d.rpc("breaker_reset", {"bucket": "xb", "reason": "測試收口"}, admin=True)
    for pair in ("xb@local", "xb@float"):
        st = d.result("state", {"bucket": pair})["breaker"]
        assert st["open"] is False and st["level"] == 0
    # 逐對復位：先鎖 local，只復位 local
    pid = d.permit(bucket="xb", egress="local")
    d.complete(pid, http_status=403)
    d.rpc("breaker_reset", {"bucket": "xb", "egress": "float",
                            "reason": "不該動 local"}, admin=True)
    assert d.result("state", {"bucket": "xb@local"})["breaker"]["open"] is True
    d.rpc("breaker_reset", {"bucket": "xb", "egress": "local",
                            "reason": "測試收口"}, admin=True)
    assert d.result("state", {"bucket": "xb@local"})["breaker"]["open"] is False


# ---------- 日額每對各自 ----------
def test_daily_quota_is_per_pair(daemon_factory):
    d = daemon_factory(policy=_xb(daily=2))
    d.complete(d.permit(bucket="xb", egress="local"))
    d.complete(d.permit(bucket="xb", egress="local"))
    assert d.acquire(bucket="xb", egress="local")["deny"]["reason"] == \
        "daily_budget"
    # 無匯總池：float 的額度一分未動
    d.complete(d.permit(bucket="xb", egress="float"))


# ---------- 跨出口同時性警報（Ed 定稿判準）----------
def test_cross_egress_alert_window_and_dedup(daemon_factory):
    d = daemon_factory(policy=_xb())
    # 第一筆：單邊事件不發警報
    d.complete(d.permit(bucket="xb", egress="local"), http_status=403)
    assert "cross_egress_alert" not in d.events()
    # 900 秒窗內另一出口也中 → 一則警報
    d.complete(d.permit(bucket="xb", egress="float"), http_status=429)
    d.wait_for_event("cross_egress_alert")
    alerts = [x for x in d.audit() if x["event"] == "cross_egress_alert"]
    assert len(alerts) == 1 and alerts[0]["bucket"] == "xb"
    assert alerts[0]["window_s"] == 900.0
    assert {alerts[0]["egress_a"], alerts[0]["egress_b"]} == {"local", "float"}
    # 同窗口反覆互中：不洗版
    d.complete(d.permit(bucket="xb", egress="local"), http_status=429)
    d.complete(d.permit(bucket="xb", egress="float"), http_status=403)
    alerts = [x for x in d.audit() if x["event"] == "cross_egress_alert"]
    assert len(alerts) == 1


# ---------- 遷移：熱重載 ----------
def test_pair_migration_hot_reload(daemon_factory):
    br = dict(BRX, forbidden_trip_count=1, soft_lock_s=3000.0)
    cfg0 = {"rate_per_min": 60000, "burst": 50, "concurrency": 4,
            "daily": 100, "breaker": br}
    d = daemon_factory(policy=base_policy(buckets={"xb": cfg0}, breaker=BRX))
    d.complete(d.permit(bucket="xb"), http_status=403)   # 單一個體蹲板凳
    # 熱重載宣告 egresses：拆對＋遷移繼承
    d.rewrite_policy(base_policy(
        buckets={**{"xb": dict(cfg0, egresses=["local", "float"])}},
        breaker=BRX))
    st = d.result("state", {"bucket": "xb"})
    assert set(st) == {"xb@local", "xb@float"}
    for pair in ("xb@local", "xb@float"):
        assert st[pair]["breaker"]["open"] is True       # 熔斷抄給每對（保守）
        assert st[pair]["daily"]["used"] == 1            # 日額不翻倍
    assert st["xb@local"]["counters"]["acquired"] == 1     # 計數只歸主對
    assert st["xb@float"]["counters"]["acquired"] == 0
    d.wait_for_event("egress_pair_migrated")


# ---------- 遷移：重啟重播（舊快照／journal 無出口欄）----------
def test_pair_migration_restart_replay(daemon_factory):
    br = dict(BRX, forbidden_trip_count=1, soft_lock_s=3000.0)
    cfg0 = {"rate_per_min": 60000, "burst": 50, "concurrency": 4,
            "daily": 100, "breaker": br}
    d = daemon_factory(policy=base_policy(buckets={"xb": cfg0}, breaker=BRX))
    d.complete(d.permit(bucket="xb"), http_status=403)   # 熔斷＋日額入帳
    # 政策換成拆對版後優雅關機→重啟（同一 state-dir／audit 檔，最終快照落盤）
    d.rewrite_policy(base_policy(
        buckets={**{"xb": dict(cfg0, egresses=["local", "float"])}},
        breaker=BRX))
    d.stop()
    d2 = d.reopen()
    d2.wait_for_event("egress_pair_restored")
    st = d2.result("state", {"bucket": "xb"})
    assert set(st) == {"xb@local", "xb@float"}
    for pair in ("xb@local", "xb@float"):
        assert st[pair]["breaker"]["open"] is True
        assert st[pair]["daily"]["used"] == 1
    assert st["xb@local"]["counters"]["acquired"] == 1
    assert st["xb@float"]["counters"]["acquired"] == 0
