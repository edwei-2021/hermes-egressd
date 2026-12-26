"""403 被標記熔斷（Ed 12-22 定案；12-22 591 事件正典回歸）。

事件：591 單日 495 筆被標，46×403 全程只記帳不熔斷，首次 403（16:16:29）後
又發 50 筆——403 是身分訊號不是限速訊號，舊窗（429/60s）接不住間發的 403。
本檔驗收：forbidden 獨立窗計數、達 trip 熔斷、探測 403 升級、429/403 分账、
protected fail-closed、計數器入冊。僅本地假對象（零外部站點，合規紅線）。
"""
import time

from conftest import base_policy


def _fb_daemon(daemon_factory, name="fb", protected=False, **breaker):
    br = {"window_s": 60, "trip_count": 2, "base_s": 1.0, "max_s": 8.0,
          "jitter": 0, "forbidden_window_s": 600, "forbidden_trip_count": 3}
    br.update(breaker)
    # lease 30s：共用主機超售時 RPC 排隊可能超過模板預設 3s，permit 被
    # reaper 誤回收 → complete(403) 丟失 → 窗內計數少 1 不跳闸（CI 偶發根因）。
    cfg = {"rate_per_min": 60000, "burst": 50, "lease_s": 30, "breaker": br}
    if protected:
        cfg["protected"] = True
    return daemon_factory(policy=base_policy(buckets={name: cfg}))


def _hit(d, bucket, hs):
    pid = d.permit(bucket=bucket)
    d.result("complete", {"permit_id": pid, "outcome": {"http_status": hs}})


def test_403_trips_after_three_in_window(daemon_factory):
    """窗內 3 次 403 → 熔斷（reason=forbidden_403），之後領證一律拒。"""
    d = _fb_daemon(daemon_factory)
    _hit(d, "fb", 403)
    _hit(d, "fb", 403)
    st = d.result("state", {"bucket": "fb"})
    assert st["breaker"]["open"] is False          # 2 次未達 trip
    _hit(d, "fb", 403)
    st = d.result("state", {"bucket": "fb"})
    assert st["breaker"]["open"] is True and st["breaker"]["level"] == 1
    d.wait_for_event("breaker_open")
    deny = d.acquire(bucket="fb")["deny"]
    assert deny["reason"] == "breaker_open"
    assert st["counters"]["forbidden"] == 3


def test_403_outside_window_expires(daemon_factory):
    """跨出 forbidden_window_s 的 403 不累計（間發但非被標風暴＝不熔斷）。"""
    d = _fb_daemon(daemon_factory, forbidden_window_s=0.2)
    _hit(d, "fb", 403)
    time.sleep(0.35)
    _hit(d, "fb", 403)
    time.sleep(0.35)
    _hit(d, "fb", 403)
    st = d.result("state", {"bucket": "fb"})
    assert st["breaker"]["open"] is False
    assert st["counters"]["forbidden"] == 3        # 計帳照實，只是不熔斷


def test_probe_403_reopens_level2(daemon_factory):
    """冷卻到期後探測證即被標 403 → 回熔斷且 level 升級（冷卻階梯加長）。"""
    d = _fb_daemon(daemon_factory)                # base_s=1 max_s=8
    for _ in range(3):
        _hit(d, "fb", 403)
    assert d.result("state", {"bucket": "fb"})["breaker"]["level"] == 1
    time.sleep(1.15)                              # HALF_OPEN
    probe = d.acquire(bucket="fb")["permit"]
    assert probe["probe"] is True
    d.result("complete", {"permit_id": probe["permit_id"],
                          "outcome": {"http_status": 403}})
    st = d.result("state", {"bucket": "fb"})
    assert st["breaker"]["open"] is True and st["breaker"]["level"] == 2


def test_probe_200_closes_breaker(daemon_factory):
    """探測 200 → 熔斷解除、403 帳清零，恢復發證。"""
    d = _fb_daemon(daemon_factory)
    for _ in range(3):
        _hit(d, "fb", 403)
    time.sleep(1.15)
    probe = d.acquire(bucket="fb")["permit"]
    d.result("complete", {"permit_id": probe["permit_id"],
                          "outcome": {"http_status": 200}})
    st = d.result("state", {"bucket": "fb"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0
    assert d.acquire(bucket="fb")["permit"] is not None


def test_429_and_403_windows_independent(daemon_factory):
    """分账：1×429（未達 trip_count=2）＋2×403（未達 3）→ 兩熔斷都不動。"""
    d = _fb_daemon(daemon_factory)
    _hit(d, "fb", 429)
    _hit(d, "fb", 403)
    _hit(d, "fb", 403)
    st = d.result("state", {"bucket": "fb"})
    assert st["breaker"]["open"] is False
    assert st["counters"]["throttle"] == 1 and st["counters"]["forbidden"] == 2


def test_protected_bucket_fail_closed(daemon_factory):
    """protected 桶 403 熔斷＝無倒數，一律等人工 reset（H1-02 語意一致）。"""
    d = _fb_daemon(daemon_factory, name="pr", protected=True)
    for _ in range(3):
        _hit(d, "pr", 403)
    deny = d.acquire(bucket="pr")["deny"]
    assert deny["reason"] == "breaker_open"
    assert deny["retry_after_s"] is None   # 正典：fail-closed 無倒數（test_breaker 同語意）
