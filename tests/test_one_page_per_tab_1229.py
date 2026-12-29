"""一 tab 一活頁：同 tab 新 epoch 自動回收舊頁槽（12-29 修）。

事故：tnnsinyi 分頁回填死在第 3 頁——sidecar 的 close_previous 未落地
（audit 0 筆 page_close），幽靈頁靠 heartbeat 續租永不過期，槽位
（concurrency=2）佔死 → no_page_slot 秒退。根治在 daemon 端：同
(context, top_target) 的新 page_open 強制收牌舊 epoch（closing 標記＝
close 語義），不依賴 sidecar 行為完美。僅本地假 daemon，零外部站點。
"""
from conftest import base_policy


def _page_daemon(daemon_factory):
    cfg = {"rate_per_min": 60000, "burst": 100, "concurrency": 2,
           "lease_s": 30, "daily": 100000, "unit": "page",
           "page_hard_cap": 200, "child_inflight_cap": 64,
           "page_lease_s": 30, "max_page_waiters": 32, "protected": False}
    return daemon_factory(policy=base_policy(buckets={"pg": cfg}))


def _open(d, page_id):
    return d.acquire("pg", f"op-{page_id}", timeout_s=0.0, phase="page_open",
                     page_id=page_id, context_id="ctx", top_target_id="tab1")


def test_same_tab_pagination_never_starves(daemon_factory):
    """槽位滿時同 tab 翻第 3 頁必須入場（分頁回填的生存條件）。

    模擬生產：Document permit 已結帳（settle 不釋放頁槽——設計如此），
    頁槽因 close 未落地而洩漏，靠同 tab 汰換回收。
    """
    d = _page_daemon(daemon_factory)
    g1 = _open(d, "p1")["permit"]
    d.complete(g1["permit_id"], 200)
    g2 = _open(d, "p2")["permit"]
    d.complete(g2["permit_id"], 200)
    r3 = _open(d, "p3")
    assert "permit" in r3, f"同 tab 第 3 頁被餓死：{r3}"
    assert d.wait_for_event("page_open", timeout=5)
    d.complete(r3["permit"]["permit_id"], 200)


def test_superseded_page_loses_control_rights(daemon_factory):
    """被汰換頁失控牌權（close 不再成功）；新頁正常。sidecar 據此就地清理。"""
    d = _page_daemon(daemon_factory)
    g1 = _open(d, "p1")["permit"]
    cap1 = g1["page_capability"]
    d.complete(g1["permit_id"], 200)
    g2 = _open(d, "p2")["permit"]
    d.complete(g2["permit_id"], 200)
    r1 = d.rpc("page_close", {"bucket": "pg", "page_id": "p1",
                              "context_id": "ctx", "top_target_id": "tab1",
                              "page_capability": cap1})
    assert r1.get("error") is not None or r1["result"]["ok"] is False, r1
    r2 = d.rpc("page_close", {"bucket": "pg", "page_id": "p2",
                              "context_id": "ctx", "top_target_id": "tab1",
                              "page_capability": g2["page_capability"]})
    assert r2["result"]["ok"] is True, r2


def test_other_tab_still_denied_when_slots_full(daemon_factory):
    """槽位滿且無同 tab 可汰換者：仍 no_page_slot（容量語義不破）。"""
    d = _page_daemon(daemon_factory)
    g1 = _open(d, "p1")["permit"]
    d.complete(g1["permit_id"], 200)
    r = d.acquire("pg", "op-x", timeout_s=0.0, phase="page_open",
                  page_id="x1", context_id="ctx", top_target_id="tab2")
    assert "permit" in r, r           # 槽 2，還有一個位置
    d.complete(r["permit"]["permit_id"], 200)
    r2 = d.acquire("pg", "op-y", timeout_s=0.0, phase="page_open",
                   page_id="y1", context_id="ctx", top_target_id="tab3")
    assert r2["deny"]["reason"] == "no_page_slot", r2
