"""人工放額 daily_override（Ed 鐵律 12-31：自家額度閘必能被人工覆寫，
風險告知不阻止；只抬日額閘，rate／熔斷不動）。"""
from datetime import datetime, timedelta, timezone

from conftest import base_policy

BRX = {"window_s": 60, "trip_count": 2, "base_s": 3600.0, "max_s": 7200.0,
       "jitter": 0}


def _future(hours=2):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _past(minutes=5):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _use(d, bucket, n):
    for _ in range(n):
        d.complete(d.permit(bucket=bucket))


def test_override_extends_and_disable_reverts(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "cap": {"rate_per_min": 60000, "burst": 10, "daily": 3}}))
    _use(d, "cap", 3)
    assert d.acquire(bucket="cap", timeout_s=0.1)["deny"]["reason"] \
        == "daily_budget"
    r = d.result("daily_override", {"bucket": "cap", "extra_daily": 2,
                                    "until": _future(), "reason": "測試放額"})
    assert r["override"]["extra_daily"] == 2
    _use(d, "cap", 2)                           # 放額 2 筆放行
    assert d.acquire(bucket="cap", timeout_s=0.1)["deny"]["reason"] \
        == "daily_budget"                       # 放額用盡回到原閘
    assert d.result("daily_override", {"disable": True})["override"] is None
    assert d.acquire(bucket="cap", timeout_s=0.1)["deny"]["reason"] \
        == "daily_budget"
    evs = d.events()
    assert "budget_override_set" in evs and "budget_override_removed" in evs


def test_override_expired_fail_closed(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "cap": {"rate_per_min": 60000, "burst": 10, "daily": 1}}))
    _use(d, "cap", 1)
    d.result("daily_override", {"bucket": "cap", "extra_daily": 1,
                                "until": _past(), "reason": "設到過去時間"})
    assert d.acquire(bucket="cap", timeout_s=0.1)["deny"]["reason"] \
        == "daily_budget"


def test_override_invalid_rejected(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "cap": {"rate_per_min": 60000, "burst": 10, "daily": 10}}))
    base = {"bucket": "cap", "until": _future()}
    for bad in ({"extra_daily": 11, "reason": "超過 daily 上限"},
                {"extra_daily": 0, "reason": "零"},
                {"extra_daily": 5},
                {"extra_daily": 5, "reason": "   "},
                {"extra_daily": 5, "reason": "沒有時區",
                 "until": "2030-01-01T00:00:00"},
                {"bucket": "ghost", "extra_daily": 5, "reason": "不存在"}):
        p = dict(base, **bad)
        p.setdefault("bucket", "cap")
        err = d.error("daily_override", p)
        assert err["code"] == "override_invalid", p
    st = d.result("state", {"bucket": "cap"})
    assert st["daily"]["limit"] == 10            # 非法放額不得抬閘
    assert "budget_override_rejected" not in d.events()  # 拒絕在 RPC 層、不落檔


def test_override_survives_restart(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={
        "cap": {"rate_per_min": 60000, "burst": 10, "daily": 2}}))
    _use(d, "cap", 2)
    d.result("daily_override", {"bucket": "cap", "extra_daily": 2,
                                "until": _future(), "reason": "跨重啟續存"})
    d.stop()
    d2 = d.reopen()
    _use(d2, "cap", 2)                           # 放額在重啟後仍有效
    assert d2.acquire(bucket="cap", timeout_s=0.1)["deny"]["reason"] \
        == "daily_budget"
    assert "budget_override_loaded" in d2.events()   # 開機讀檔見審計


def test_override_does_not_touch_breaker(daemon_factory):
    """放額只抬日額：熔斷照樣擋（「不得阻止」僅指額度閘本體；
    身分級錯誤的停手權限不在可覆寫範圍——要停熔斷用 breaker_reset）。"""
    br = dict(BRX, forbidden_trip_count=1, soft_lock_s=3000.0)
    d = daemon_factory(policy=base_policy(
        breaker=BRX,
        buckets={"cap": {"rate_per_min": 60000, "burst": 10, "daily": 100,
                         "breaker": br}}))
    d.result("daily_override", {"bucket": "cap", "extra_daily": 50,
                                "until": _future(), "reason": "只放額"})
    pid = d.permit(bucket="cap")
    d.complete(pid, http_status=403)             # 被標記→板凳熔斷
    deny = d.acquire(bucket="cap", timeout_s=0.1)["deny"]
    assert deny["reason"] == "breaker_open"      # 日額放再多也不繞熔斷
