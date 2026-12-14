"""熔斷（breaker）完整狀態機：CLOSED→OPEN→HALF_OPEN→CLOSED／再OPEN，
升級到 max_s、protected fail-closed、window_s 觀測窗、jitter 加註。

測試用短參數（base_s=1~2、jitter=0）＋真實時鐘；種子固定使 jitter 可重現。
"""
import time

from conftest import base_policy


def _breaker_daemon(daemon_factory, name, **breaker):
    br = {"window_s": 60, "trip_count": 2, "base_s": 1.0, "max_s": 4.0, "jitter": 0}
    br.update(breaker)
    return daemon_factory(policy=base_policy(buckets={
        name: {"rate_per_min": 60000, "burst": 50, "breaker": br}}))


def _trip(d, bucket, times=2):
    """用真實 429 歸證觸發熔斷。"""
    for _ in range(times):
        pid = d.permit(bucket=bucket)
        d.result("complete", {"permit_id": pid,
                              "outcome": {"http_status": 429}})


def test_breaker_full_cycle(daemon_factory):
    """trip→OPEN（deny）→到時間 HALF_OPEN 探測證→探測 429→OPEN level2
    →探測成功→CLOSED。"""
    d = _breaker_daemon(daemon_factory, "br")
    _trip(d, "br")                                   # 2 次 429 → OPEN level1
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is True and st["breaker"]["level"] == 1
    deny = d.acquire(bucket="br")["deny"]
    assert deny["reason"] == "breaker_open"
    assert 0 < deny["retry_after_s"] <= 1.05
    d.wait_for_event("breaker_open")

    time.sleep(1.15)                                 # 等過 open_until → HALF_OPEN
    probe = d.acquire(bucket="br")["permit"]
    assert probe["probe"] is True
    d.wait_for_event("breaker_half_open")
    # 探測證在途：其餘請求一律擋（探測名額只有 1）
    deny2 = d.acquire(bucket="br")["deny"]
    assert deny2["reason"] == "breaker_open" and deny2["retry_after_s"] == 0.5
    # 探測又 429 → 重新熔斷，level=2（冷卻 base*2=2s）
    d.result("complete", {"permit_id": probe["permit_id"],
                          "outcome": {"http_status": 429}})
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["level"] == 2
    assert 1.0 < st["breaker"]["open_until_in_s"] <= 2.05

    time.sleep(2.15)
    probe2 = d.acquire(bucket="br")["permit"]
    assert probe2["probe"] is True
    d.complete(probe2["permit_id"], http_status=200)  # 探測成功 → CLOSED
    d.wait_for_event("breaker_close")
    st = d.result("state", {"bucket": "br"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0
    p = d.acquire(bucket="br")["permit"]              # 正常證回歸
    assert p["probe"] is False
    d.complete(p["permit_id"])


def test_probe_error_and_5xx_close_breaker(daemon_factory):
    """探測遇到連線錯誤或 5xx：收熔斷（無法證明還在被限流）。"""
    d = _breaker_daemon(daemon_factory, "br2")
    _trip(d, "br2")
    time.sleep(1.15)
    probe = d.permit(bucket="br2")
    d.result("complete", {"permit_id": probe, "error": "RemoteDisconnected"})
    d.wait_for_event("breaker_close")
    st = d.result("state", {"bucket": "br2"})
    assert st["breaker"]["level"] == 0

    _trip(d, "br2")
    time.sleep(1.15)
    probe2 = d.permit(bucket="br2")
    d.complete(probe2, http_status=503)
    st = d.result("state", {"bucket": "br2"})
    assert st["breaker"]["level"] == 0


def test_breaker_escalation_caps_at_max_s(daemon_factory):
    """連續探測失敗：冷卻 1→2→4（=max_s）；到頂 give_up＝停探測、等人工 reset（H1-02）。"""
    d = _breaker_daemon(daemon_factory, "br3", base_s=1.0, max_s=4.0)
    _trip(d, "br3")                                  # level1, 冷卻 1s
    for expected_level, expect_hi in ((2, 2.01), (3, 4.01)):
        open_in_s = d.result("state", {"bucket": "br3"})["breaker"]["open_until_in_s"]
        time.sleep(open_in_s + 0.1)
        pid = d.permit(bucket="br3")                  # 探測
        d.result("complete", {"permit_id": pid,
                              "outcome": {"http_status": 429}})
        st = d.result("state", {"bucket": "br3"})
        assert st["breaker"]["level"] == expected_level
        assert st["breaker"]["open_until_in_s"] <= expect_hi
    assert d.result("state", {"bucket": "br3"})["breaker"]["give_up"] is True

    # 到頂後：就算冷卻到期也不自動半開，retry_after_s 一律 null
    open_in_s = d.result("state", {"bucket": "br3"})["breaker"]["open_until_in_s"]
    time.sleep(open_in_s + 0.2)
    deny = d.acquire(bucket="br3")["deny"]
    assert deny["reason"] == "breaker_open"
    assert deny["retry_after_s"] is None
    assert "breaker_half_open" not in d.events()[-3:]

    d.result("breaker_reset", {"bucket": "br3", "reason": "到頂後人工解封"})
    st = d.result("state", {"bucket": "br3"})
    assert st["breaker"]["open"] is False and st["breaker"]["give_up"] is False
    d.complete(d.permit(bucket="br3"))                # 人工解後恢復正常證


def test_protected_fail_closed_needs_manual_reset(daemon_factory):
    """protected=true：熔斷後永不自動半開，只能人工 breaker_reset。"""
    d = daemon_factory(policy=base_policy(buckets={
        "prot": {"rate_per_min": 60000, "burst": 50, "protected": True,
                 "breaker": {"window_s": 60, "trip_count": 2,
                             "base_s": 1.0, "max_s": 4.0, "jitter": 0}}}))
    _trip(d, "prot")
    time.sleep(1.3)                                   # 已過 base 冷卻
    deny = d.acquire(bucket="prot")["deny"]
    assert deny["reason"] == "breaker_open"
    assert deny["protected"] is True
    assert deny["retry_after_s"] is None              # 不會自動開，無倒數
    st = d.result("state", {"bucket": "prot"})
    assert st["breaker"]["protected"] is True

    r = d.result("breaker_reset", {"bucket": "prot",
                                   "reason": "已人工確認站方恢復"})
    assert r["ok"] is True and r["was"]["open_until"] is True
    p = d.acquire(bucket="prot")["permit"]
    assert p["probe"] is False                        # 直接恢復正常證
    d.complete(p["permit_id"])
    assert "breaker_reset" in d.events()


def test_protected_retry_null_during_cooldown(daemon_factory):
    """H1-02：protected 桶從熔斷那一刻起就不給數字倒數（要人工 reset）。"""
    d = daemon_factory(policy=base_policy(buckets={
        "pcb": {"rate_per_min": 60000, "burst": 50, "protected": True,
                "breaker": {"window_s": 60, "trip_count": 2,
                            "base_s": 5.0, "max_s": 9.0, "jitter": 0}}}))
    _trip(d, "pcb")                                   # 剛熔斷，還在冷卻中
    deny = d.acquire(bucket="pcb")["deny"]
    assert deny["reason"] == "breaker_open"
    assert deny["retry_after_s"] is None              # 冷卻期內也不給倒數
    assert deny["protected"] is True


def test_window_s_outside_window_no_trip(daemon_factory):
    """window_s=1：兩次 429 若相距超過觀測窗→不熔斷。"""
    d = _breaker_daemon(daemon_factory, "br4", window_s=1.0, trip_count=2)
    _trip(d, "br4", times=1)
    time.sleep(1.2)
    _trip(d, "br4", times=1)
    st = d.result("state", {"bucket": "br4"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0


def test_jitter_range_with_seed(daemon_factory):
    """jitter=0.5、base_s=2：首次熔斷冷卻落在 [2, 3]。"""
    d = _breaker_daemon(daemon_factory, "br5", base_s=2.0, jitter=0.5)
    _trip(d, "br5")
    st = d.result("state", {"bucket": "br5"})
    assert 2.0 <= st["breaker"]["open_until_in_s"] <= 3.05


def test_non_throttle_status_does_not_trip(daemon_factory):
    """404/503 不算限流事件（只有 429 會計入熔斷）。"""
    d = _breaker_daemon(daemon_factory, "br6")
    for status in (404, 503, 500):
        pid = d.permit(bucket="br6")
        d.complete(pid, http_status=status)
    st = d.result("state", {"bucket": "br6"})
    assert st["breaker"]["open"] is False
    assert st["counters"]["throttle"] == 0
