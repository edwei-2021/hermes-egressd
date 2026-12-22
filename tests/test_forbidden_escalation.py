"""熔斷升級序列驗證：forbidden 觸發→探測403 逐級加長（base×2^(level-1)）→到頂 give_up 等人工。

退避公式正典 core._open_breaker：raw=base_s·2^(level−1)，raw≥max_s 即 give_up
（H1-02：停自動探測，只准人工 reset）。本測用 base_s=1/max_s=8 縮放驗證序列
1s→2s→4s→(raw 8≥max)give_up，語意與生產 6h→12h→24h→48h 到頂同構。
"""
import time

from conftest import base_policy


def _fb_daemon(daemon_factory):
    br = {"window_s": 60, "trip_count": 2, "base_s": 1.0, "max_s": 8.0,
          "jitter": 0, "forbidden_window_s": 600, "forbidden_trip_count": 3}
    cfg = {"rate_per_min": 60000, "burst": 50, "breaker": br}
    return daemon_factory(policy=base_policy(buckets={"fb": cfg}))


def _trip(d):
    for _ in range(3):
        pid = d.permit(bucket="fb")
        d.result("complete", {"permit_id": pid, "outcome": {"http_status": 403}})


def _probe_403(d):
    probe = d.acquire(bucket="fb")["permit"]
    assert probe["probe"] is True
    d.result("complete", {"permit_id": probe["permit_id"],
                          "outcome": {"http_status": 403}})


def test_escalation_sequence_and_cap(daemon_factory):
    """逐級加倍 1s→2s→4s，raw 8≥max 8 → give_up 等人工（探測不再放行）。"""
    d = _fb_daemon(daemon_factory)
    _trip(d)
    st1 = d.result("state", {"bucket": "fb"})["breaker"]
    assert st1["open"] and st1["level"] == 1 and 0.4 <= st1["open_until_in_s"] <= 1.1
    time.sleep(1.15)
    _probe_403(d)
    st2 = d.result("state", {"bucket": "fb"})["breaker"]
    assert st2["open"] and st2["level"] == 2 and 1.4 <= st2["open_until_in_s"] <= 2.1
    time.sleep(2.2)
    _probe_403(d)
    st3 = d.result("state", {"bucket": "fb"})["breaker"]
    # open_until_in_s＝剩餘秒數（state 查詢時點起算，容許 RPC 延遲損耗）
    assert st3["open"] and st3["level"] == 3 and 3.3 <= st3["open_until_in_s"] <= 4.1
    assert st3["give_up"] is False              # raw 4 < max 8：尚有自動探測
    time.sleep(4.2)
    _probe_403(d)
    st4 = d.result("state", {"bucket": "fb"})["breaker"]
    assert st4["open"] and st4["level"] == 4 and st4["give_up"] is True
