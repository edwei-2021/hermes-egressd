"""H0-01 回歸：過期世代的探測證結果，不得改動當前熔斷。

場景全部用本地假站＋短租約（lease 3s）觸發「探測證被租約回收→新探測證」交替。
"""
import time

from test_breaker import _breaker_daemon, _trip

REAP_WAIT = 4.3   # lease 3s + reaper 1s 掃描間隔 + 餘裕


def _half_open_probe(d, bucket):
    """熔斷已 OPEN：等過冷卻，領一張探測證回傳。"""
    time.sleep(1.15)                      # base_s=1.0
    probe = d.acquire(bucket=bucket)["permit"]
    assert probe["probe"] is True
    return probe


def test_stale_probe_200_keeps_newer_breaker_open(daemon_factory):
    """A 被回收→B 探測 429 重熔(level2)→A 遲到 200：熔斷必須仍開在 level2。"""
    d = _breaker_daemon(daemon_factory, "br")
    _trip(d, "br")
    a = _half_open_probe(d, "br")
    time.sleep(REAP_WAIT)                 # A 租約過期被回收
    b = _half_open_probe(d, "br")         # 新探測證 B
    d.result("complete", {"permit_id": b["permit_id"],
                          "outcome": {"http_status": 429}})   # B 失敗→重熔
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is True and st["breaker"]["level"] == 2

    r = d.result("complete", {"permit_id": a["permit_id"],
                              "outcome": {"http_status": 200}})  # A 遲到成功
    assert r["late"] is True and r["probe_stale"] is True
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is True and st["breaker"]["level"] == 2
    d.wait_for_event("probe_stale")


def test_stale_probe_429_does_not_reopen(daemon_factory):
    """反序：B 探測 200 收熔→A 遲到 429：熔斷必須保持關閉，只計 throttle。"""
    d = _breaker_daemon(daemon_factory, "br")
    _trip(d, "br")
    a = _half_open_probe(d, "br")
    time.sleep(REAP_WAIT)
    b = _half_open_probe(d, "br")
    d.result("complete", {"permit_id": b["permit_id"],
                          "outcome": {"http_status": 200}})   # B 成功→CLOSED
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0

    thr_before = st["counters"]["throttle"]
    r = d.result("complete", {"permit_id": a["permit_id"],
                              "outcome": {"http_status": 429}})  # A 遲到 429
    assert r["probe_stale"] is True
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is False
    assert st["counters"]["throttle"] == thr_before + 1     # 計數保留，狀態不動
    d.wait_for_event("probe_stale")


def test_stale_probe_after_manual_reset(daemon_factory):
    """A 被回收→人工 reset 收熔→A 遲到 429：不得把剛 reset 的熔斷再打開。"""
    d = _breaker_daemon(daemon_factory, "br")
    _trip(d, "br")
    a = _half_open_probe(d, "br")
    time.sleep(REAP_WAIT)
    d.result("breaker_reset", {"bucket": "br", "reason": "test-manual"})
    r = d.result("complete", {"permit_id": a["permit_id"],
                              "outcome": {"http_status": 429}})
    assert r["probe_stale"] is True
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0
    d.wait_for_event("probe_stale")


def test_active_probe_still_governs(daemon_factory):
    """正例回歸：現任探測證的 429 照樣重熔，200 照樣收熔。"""
    d = _breaker_daemon(daemon_factory, "br")
    _trip(d, "br")
    a = _half_open_probe(d, "br")
    d.result("complete", {"permit_id": a["permit_id"],
                          "outcome": {"http_status": 200}})
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0
