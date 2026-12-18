"""L0-1 嚴格域名保證（12-18 外部覆核 hold 項的收編回歸）。

原缺陷證物（外部專家 test_l0_review_contract.py）：infer_bucket=False +
明示 bucket 可繞過域名冊直打 acquire。修復語意：
- 客戶端：域名冊非空 ⇒ host 必在冊且與桶相符（與 auto_bucket 設定無關）；
  域名冊查驗失敗 ⇒ fail-closed 掛 UNCERTAIN、零位元組發出。
- daemon（防衛縱深）：凡 acquire 附 host ⇒ 同規則硬驗；空域名冊＝政策無
  域限制（H1 一致性套件 fixtures 語意），維持放行。
"""
import pytest

from egressd_client import EgressClient, EgressAcquireUncertain, EgressPolicy


class _NoSendSession:
    """任何呼叫即失敗：證明零位元組發出。"""

    def __init__(self):
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url))
        raise AssertionError("請求不得發出")


def test_explicit_bucket_unmapped_host_rejected_before_transport(monkeypatch):
    """覆核證物收編：明示 bucket + 未註冊主機 → 過閘即拒，假傳輸不被碰。"""
    c = EgressClient("/nonexistent/socket", infer_bucket=False,
                     session=_NoSendSession())

    def fake_rpc(method, params, timeout=None):
        assert method == "domains", method
        return {"domains": {"listed.example.invalid": "fixture"}}

    monkeypatch.setattr(c, "_rpc", fake_rpc)
    with pytest.raises(EgressPolicy) as ei:
        c.get("http://unlisted.example.invalid/private", bucket="fixture")
    assert ei.value.code == "no_bucket_map"
    assert c.session.calls == []


def test_bucket_mismatch_with_explicit_flag_off(daemon, site):
    """infer_bucket=False 也不再能拿錯桶打已註冊主機。"""
    c = EgressClient(daemon.sock, infer_bucket=False)
    with pytest.raises(EgressPolicy) as ei:
        c.get(site.url("/ok"), bucket="ghost-bucket")
    assert ei.value.code == "bucket_mismatch"
    assert site.hits("/ok") == 0
    c.close()


def test_domains_lookup_failure_is_fail_closed():
    """域名冊查不成（daemon 失聯）＝域無法確認：UNCERTAIN、零發出。"""
    c = EgressClient("/nonexistent-sock-l01", infer_bucket=False,
                     session=_NoSendSession())
    with pytest.raises(EgressAcquireUncertain) as ei:
        c.get("http://127.0.0.1/ok", bucket="fixture")
    assert ei.value.class_ == "UNCERTAIN"
    assert c.session.calls == []


def test_daemon_second_gate_rejects_bad_host(daemon):
    """防衛縱深：繞過客戶端直接 acquire 附壞 host，daemon 端也拒。"""
    e = daemon.error("acquire", {"bucket": "fixture", "op": "x",
                                 "host": "evil.example.invalid"})
    assert e["code"] == "host_not_allowlisted"
    e = daemon.error("acquire", {"bucket": "ghost", "op": "x",
                                 "host": "127.0.0.1"})
    assert e["code"] == "host_bucket_mismatch"
    # 合法 host + 合法桶：通過（並確認 host 型別驗證）
    assert "permit" in daemon.acquire(host="127.0.0.1")
    e = daemon.error("acquire", {"bucket": "fixture", "op": "x", "host": 123})
    assert e["code"] == "bad_params"


def test_empty_domain_map_keeps_h1_semantics(daemon_factory, site):
    """空域名冊＝無域政策（H1 一致性 fixtures 語意）：明示桶通行、host 可省。"""
    from conftest import base_policy
    p = base_policy()
    p["domains"] = {}                      # 覆蓋預設冊，模擬 kit fixture
    d = daemon_factory(policy=p)
    r = d.rpc("acquire", {"bucket": "fixture", "op": "x"})
    assert "permit" in r["result"], r      # 不附 host：允許（內部 API 相容）
    r = d.rpc("acquire", {"bucket": "fixture", "op": "x",
                          "host": "anything.test"})
    assert "permit" in r["result"], r      # 空冊不比对：任何 host 通過
    c = EgressClient(d.sock, infer_bucket=False)   # kit 端到端路徑
    assert c.get(site.url("/ok"), bucket="fixture").status_code == 200
    c.close()
