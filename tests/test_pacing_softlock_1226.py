"""人類節拍 pacing＋兩級 403 軟熔斷（Ed 12-26 定案回歸）。

規格（12-26 核准「先按照你的建議做看看，三天後檢討」）：
1. min_gap_s＋gap_jitter_s：兩張文件級證之間強制随机間隔（子資源免、探測免等但計費）。
2. rest_every_n＋rest_s＋rest_jitter_s：每 n 頁加一段休息（pacing_rest 稽核）。
3. soft_lock_s＞0：protected 桶 24h 內第 1 次 403 → 板凳級（可倒數、到點半開
   探測、探測 200 自動回場）；窗內第 2 次 → 硬鎖階梯、fail-closed 等人工。
4. 軟熔斷狀態跨重啟存活（EV_BRK soft/su_w 重播＋快照相容）。
僅本地假對象（零外部站點，合規紅線）。
"""
import time

from conftest import base_policy


def _fb_daemon(daemon_factory, name="fb", protected=False, **cfg_extra):
    br = {"window_s": 60, "trip_count": 2, "base_s": 1.0, "max_s": 8.0,
          "jitter": 0, "forbidden_window_s": 600, "forbidden_trip_count": 3}
    br.update(cfg_extra.pop("breaker", {}))
    cfg = {"rate_per_min": 60000, "burst": 50, "concurrency": 4,
           "lease_s": 30, "breaker": br}
    if protected:
        cfg["protected"] = True
    cfg.update(cfg_extra)
    return daemon_factory(policy=base_policy(buckets={name: cfg}))


def _hit(d, bucket, hs):
    pid = d.permit(bucket=bucket)
    d.complete(pid, hs)


# ---------- 1) 人類間隔 ----------

def test_min_gap_forces_spacing(daemon_factory):
    """領證後 min_gap_s 內的下一張 acquire 被拒（rate_exhausted＋倒數），
    間隔到期後放行——『兩次之間也必須有間隔時間』的正面驗收。"""
    d = _fb_daemon(daemon_factory, min_gap_s=0.35, gap_jitter_s=0)
    pid = d.permit(bucket="fb")
    d.complete(pid, 200)
    deny = d.acquire(bucket="fb")["deny"]
    assert deny["reason"] == "rate_exhausted"
    assert 0.0 < deny["retry_after_s"] <= 0.36
    t0 = time.time()
    pid2 = d.acquire(bucket="fb", timeout_s=2.0)["permit"]["permit_id"]  # 服務端等待準時回場
    assert time.time() - t0 >= 0.30
    d.complete(pid2, 200)


def test_rest_pause_every_n_pages(daemon_factory):
    """每 rest_every_n 頁加休 rest_s：第 n 張領證後出現 pacing_rest 稽核，
    且下一張要等 gap＋rest。"""
    d = _fb_daemon(daemon_factory, min_gap_s=0.05, gap_jitter_s=0,
                   rest_every_n=2, rest_s=0.45, rest_jitter_s=0)
    d.complete(d.permit(bucket="fb"), 200)           # 第 1 頁：只計 gap
    d.complete(d.permit(bucket="fb", timeout_s=2.0), 200)  # 第 2 頁：觸發休息
    d.wait_for_event("pacing_rest")
    deny = d.acquire(bucket="fb")["deny"]
    assert deny["reason"] == "rate_exhausted"
    assert deny["retry_after_s"] > 0.4       # 間隔＋休息疊加
    assert d.acquire(bucket="fb", timeout_s=2.0)["permit"]["permit_id"]


# ---------- 2) 兩級 403（protected 板凳級） ----------

def test_protected_soft_lock_then_hard_ladder(daemon_factory):
    """protected 桶：第 1 次 403 → 板凳（有倒數、可探測、200 自動回場）；
    24h 窗內第 2 次 → 硬鎖階梯（fail-closed 無倒數）。"""
    d = _fb_daemon(daemon_factory, name="pr", protected=True,
                   breaker={"forbidden_trip_count": 1, "soft_lock_s": 0.4,
                            "base_s": 2.0, "max_s": 8.0},
                   min_gap_s=0, gap_jitter_s=0)
    _hit(d, "pr", 403)
    st = d.result("state", {"bucket": "pr"})
    assert st["breaker"]["open"] is True
    assert st["breaker"]["level"] == 0                 # 板凳不進階梯
    assert st["breaker"]["soft_open"] is True
    deny = d.acquire(bucket="pr")["deny"]
    assert deny["reason"] == "breaker_open"
    assert deny["retry_after_s"] is not None           # 板凳級：開放倒數
    time.sleep(0.55)                                   # 冷卻到期 → HALF_OPEN
    probe = d.acquire(bucket="pr")["permit"]           # protected 也准探測
    assert probe["probe"] is True
    d.complete(probe["permit_id"], 200)                # 探測 200 → 自動回場
    st = d.result("state", {"bucket": "pr"})
    assert st["breaker"]["open"] is False and st["breaker"]["level"] == 0
    assert d.acquire(bucket="pr")["permit"] is not None
    _hit(d, "pr", 403)                                 # 窗內第 2 次 → 升硬鎖
    st = d.result("state", {"bucket": "pr"})
    assert st["breaker"]["level"] == 1 and st["breaker"]["soft_open"] is False
    deny = d.acquire(bucket="pr")["deny"]
    assert deny["reason"] == "breaker_open"
    assert deny["retry_after_s"] is None               # 硬鎖：fail-closed 等人工


def test_soft_state_survives_restart(daemon_factory):
    """板凳熔斷跨重啟存活：kill9 後重播（soft 旗＋升級窗口 su_w），
    新代仍給倒數、到期發探測；探測回場後的第二次 403 必須是硬鎖
    （證明 soft_used_until 窗口也活了，不會誤發第二次板凳）。"""
    d = _fb_daemon(daemon_factory, name="rp", protected=True,
                   breaker={"forbidden_trip_count": 1, "soft_lock_s": 12.0,
                            "base_s": 40.0, "max_s": 80.0},
                   min_gap_s=0, gap_jitter_s=0)
    _hit(d, "rp", 403)
    assert d.result("state", {"bucket": "rp"})["breaker"]["soft_open"] is True
    d.kill9()
    d2 = d.reopen()
    st = d2.result("state", {"bucket": "rp"})
    assert st["breaker"]["open"] is True
    assert st["breaker"]["soft_open"] is True          # 重播還原板凳旗
    deny = d2.acquire(bucket="rp")["deny"]
    assert deny["retry_after_s"] is not None           # 板凳倒數照活
    rem = st["breaker"]["open_until_in_s"]
    time.sleep(rem + 0.35)
    probe = d2.acquire(bucket="rp")["permit"]          # 到期半開探測（新代）
    assert probe["probe"] is True
    d2.complete(probe["permit_id"], 200)
    _hit(d2, "rp", 403)                                # 第 2 次：必須直接硬鎖
    st = d2.result("state", {"bucket": "rp"})
    assert st["breaker"]["level"] == 1 and st["breaker"]["soft_open"] is False
    assert d2.acquire(bucket="rp")["deny"]["retry_after_s"] is None


# ---------- 3) 政策驗證器 ----------

def test_policy_rejects_nonsensical_pacing():
    from egressd.policy import PolicyError, validate

    def mk(bucket_extra):
        p = base_policy(buckets={"x": bucket_extra})
        return p

    good = {"rate_per_min": 60, "min_gap_s": 20, "gap_jitter_s": 60,
            "rest_every_n": 15, "rest_s": 180, "rest_jitter_s": 300,
            "breaker": {"soft_lock_s": 1.0, "base_s": 2.0}}
    validate(mk(good))                                  # 正例須過
    for bad in (
        {**good, "rest_every_n": 1},                     # 每頁都休＝癱瘓
        {**good, "rest_every_n": 0},                     # 有 rest_s 卻 n=0
        {**good, "min_gap_s": -1},
    ):
        try:
            validate(mk(bad))
            raise AssertionError(f"應拒絕：{bad}")
        except PolicyError:
            pass
    # 板凳 ≥ 硬鎖＝兩級制失去意義
    try:
        validate(mk({**good, "breaker": {"soft_lock_s": 3.0,
                                         "base_s": 2.0}}))
        raise AssertionError("soft_lock_s ≥ base_s 應拒絕")
    except PolicyError:
        pass
    # 未知鍵仍一律拒絕（白名單沒破口）
    try:
        validate(mk({**good, "nap_s": 3}))
        raise AssertionError("未知鍵應拒絕")
    except PolicyError:
        pass
