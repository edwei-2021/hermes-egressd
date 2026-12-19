"""12-20 實測漏洞回歸：HTTP 出口必須有預設 timeout。

實錘：矩陣跑真站 toestate 時 TCP 連上但不回包，requests 無限等 →
呼叫端死鎖 25 分鐘、permit 掛到 lease 逾期（受保護桶 violations+1）。
契約：未帶 timeout → (10, 60)；標量 t → (10, t)；(c, r) 原樣通過。
"""
import requests

from egressd_client import EgressClient


def _client(monkeypatch, captured):
    c = EgressClient("/nonexistent/socket", infer_bucket=False)

    def fake_rpc(method, params, timeout=None):
        if method == "acquire":
            return {"permit": {"permit_id": "p-fake"}}
        return {}

    def fake_request(method, url, **kw):
        captured.append(kw)
        r = requests.Response()
        r.status_code = 200
        r._content = b"x"
        r.url = url
        return r

    monkeypatch.setattr(c, "_rpc", fake_rpc)
    monkeypatch.setattr(c, "_gate", lambda url, bucket=None: ("bmisc", None))
    monkeypatch.setattr(c.session, "request", fake_request)
    return c


def test_default_timeout_enforced(monkeypatch):
    cap = []
    c = _client(monkeypatch, cap)
    c.request("GET", "https://example.com/a", bucket="bmisc")
    c.request("GET", "https://example.com/b", bucket="bmisc", timeout=30)
    c.request("GET", "https://example.com/c", bucket="bmisc", timeout=(5, 15))
    assert cap[0]["timeout"] == (10.0, 60.0)      # 預設：連 10s／讀 60s
    assert cap[1]["timeout"] == (10.0, 30.0)      # 標量只覆蓋讀，連仍封頂
    assert cap[2]["timeout"] == (5, 15)           # 明示元組＝呼叫端全權


def test_hanging_read_raises_not_hangs(monkeypatch):
    """模擬真站連上不回包：session 拋 ReadTimeout → 必須如期拋錯而非卡死。"""
    c = EgressClient("/nonexistent/socket", infer_bucket=False)
    monkeypatch.setattr(c, "_rpc", lambda *a, **k: {"permit": {"permit_id": "p"}})
    monkeypatch.setattr(c, "_gate", lambda url, bucket=None: ("bmisc", None))

    def hang(method, url, **kw):
        assert kw.get("timeout"), "出口必須帶 timeout 才准外出"
        raise requests.exceptions.ReadTimeout("simulated stall")

    monkeypatch.setattr(c.session, "request", hang)
    try:
        c.request("GET", "https://example.com/x", bucket="bmisc")
        raise AssertionError("應該拋 FetchError/ReadTimeout")
    except Exception as e:                        # noqa: BLE001
        assert "ReadTimeout" in type(e).__name__ or "Fetch" in type(e).__name__
