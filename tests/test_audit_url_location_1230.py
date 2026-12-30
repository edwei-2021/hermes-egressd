# -*- coding: utf-8 -*-
"""complete 帳本 URL＋Location（Ed 12-30 准案「以後非 200 直接看轉址目標」）。

端到端（真實 UDS 協定，覆蓋 server dispatch → core → 稽核）：
欄位進稽核、截斷上限（policy 層單一來源常數）、非字串靜默忽略不拖垮
歸證、帳本 URL 與領證 host 錯配紅旗、舊客戶端不帶 url 的回退路徑。
"""
import json

from conftest import DaemonCtl, base_policy


def _ctl(tmp_path):
    return DaemonCtl(tmp_path, policy=base_policy(
        buckets={"b591": {"rate_per_min": 60000, "burst": 50,
                          "concurrency": 4, "daily": 10000}},
        domains={"www.591.com.tw": "b591"}))


def _audit_events(ctl):
    with open(ctl.audit_file, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def _last_complete(ctl):
    return [e for e in _audit_events(ctl) if e["event"] == "complete"][-1]


def _acq(ctl):
    return ctl.acquire(bucket="b591", op="GET",
                       host="www.591.com.tw")["permit"]["permit_id"]


def test_complete_writes_url_and_location(tmp_path):
    ctl = _ctl(tmp_path)
    pid = _acq(ctl)
    ctl.rpc("complete", {"permit_id": pid,
                         "outcome": {"http_status": 301, "bytes": 0,
                                     "latency_ms": 5.0},
                         "url": "https://www.591.com.tw/list?regionid=4",
                         "location": "https://www.591.com.tw/houseList?regionid=4"})
    rec = _last_complete(ctl)
    assert rec["url"] == "https://www.591.com.tw/list?regionid=4"
    assert rec["location"] == "https://www.591.com.tw/houseList?regionid=4"
    assert "url_host_mismatch" not in rec      # host 相符：不寫旗標


def test_error_path_keeps_url(tmp_path):
    """timeout/連線例外也留痕（403/429/timeout 風險面正是本案動機）。"""
    ctl = _ctl(tmp_path)
    pid = _acq(ctl)
    ctl.rpc("complete", {"permit_id": pid, "outcome": None,
                         "error": "timeout",
                         "url": "https://www.591.com.tw/detail/123"})
    rec = _last_complete(ctl)
    assert rec["error"] == "timeout"
    assert rec["url"] == "https://www.591.com.tw/detail/123"


def test_url_truncated_at_cap(tmp_path):
    from egressd.policy import AUDIT_URL_CAP
    ctl = _ctl(tmp_path)
    pid = _acq(ctl)
    ctl.rpc("complete", {"permit_id": pid,
                         "outcome": {"http_status": 200, "bytes": 1,
                                     "latency_ms": 1.0},
                         "url": "https://www.591.com.tw/" + "a" * 9999,
                         "location": "https://x/" + "b" * 9999})
    rec = _last_complete(ctl)
    assert len(rec["url"]) == AUDIT_URL_CAP
    assert len(rec["location"]) == AUDIT_URL_CAP


def test_non_string_url_ignored_not_fatal(tmp_path):
    """稽核元數據噪聲絕不拖垮歸證：帳務照常結算。"""
    ctl = _ctl(tmp_path)
    pid = _acq(ctl)
    res = ctl.result("complete", {"permit_id": pid,
                                  "outcome": {"http_status": 200, "bytes": 1,
                                              "latency_ms": 1.0},
                                  "url": {"evil": 1}, "location": ["x"]})
    assert res["ok"] is True
    snap = ctl.result("state", {"bucket": "b591"})
    assert snap["counters"]["completed"] == 1
    rec = _last_complete(ctl)
    assert "url" not in rec and "location" not in rec


def test_host_mismatch_flagged(tmp_path):
    """帳本 URL host ≠ 領證 host＝客戶端誠實性紅旗（紅線二偵測）。"""
    ctl = _ctl(tmp_path)
    pid = _acq(ctl)
    ctl.rpc("complete", {"permit_id": pid,
                         "outcome": {"http_status": 200, "bytes": 1,
                                     "latency_ms": 1.0},
                         "url": "https://evil.example.com/x"})
    rec = _last_complete(ctl)
    assert rec["url_host_mismatch"] is True


def test_legacy_client_without_url(tmp_path):
    """舊客戶端不帶 url：無欄位回退，complete 正常（向後相容）。"""
    ctl = _ctl(tmp_path)
    pid = _acq(ctl)
    res = ctl.result("complete", {"permit_id": pid,
                                  "outcome": {"http_status": 429, "bytes": 1,
                                              "latency_ms": 1.0}})
    assert res["ok"] is True
    rec = _last_complete(ctl)
    assert "url" not in rec and "location" not in rec
