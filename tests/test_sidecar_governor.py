"""sidecar governor 適配層整合測（A1，12-17 開工）。

參考包（reference/p5-sidecar-20261217）的 governor 是照 l0.2 契約寫的；
本檔把 `egressd_sidecar.governor.UnixGovernor` 接**真 egressd daemon**（真 UDS
協定）驗證：domains 查表語義、acquire∕complete 全鏈、deny 型態、acquire 遺失
＝不確定態（絕不重試）、complete 以同一 permit_id 重試。
測試一律本機：daemon UDS＋內存樁，零外網。
"""
from __future__ import annotations

import asyncio
import socket

import pytest

from conftest import base_policy
from egressd_sidecar.governor import (AcquireUncertain, Grant, GovernorDenied,
                                      GovernorProtocolError, UnixGovernor)


def run(coro):
    return asyncio.run(coro)


# ---- domains 查表（經真 daemon 的 domains RPC） ----------------------------

def test_bucket_for_exact_host(daemon):
    g = UnixGovernor(daemon.sock)
    assert run(g.bucket_for("http://127.0.0.1:8080/x")) == "fixture"
    assert run(g.bucket_for("https://localhost/y")) == "fixture"


def test_bucket_for_wildcard_longest_match(daemon_factory):
    # daemon 政策正典語義＝最長後綴（egressd_client.infer_bucket 同語義）。
    d = daemon_factory(policy=base_policy(
        buckets={"parent": {"rate_per_min": 600, "burst": 10,
                            "concurrency": 4, "daily": 10000},
                 "child": {"rate_per_min": 600, "burst": 10,
                           "concurrency": 4, "daily": 10000}},
        domains={"*.example.invalid": "parent",
                 "*.sub.example.invalid": "child"}))
    g = UnixGovernor(d.sock)
    assert run(g.bucket_for("http://a.example.invalid/x")) == "parent"
    assert run(g.bucket_for("http://b.sub.example.invalid/x")) == "child"
    # 母域本身（無子前綴）也命中 *.：client 語義 host == suf
    assert run(g.bucket_for("http://example.invalid/")) == "parent"
    with pytest.raises(GovernorDenied) as ei:
        run(g.bucket_for("http://deepsubxexample.invalid/"))
    assert ei.value.code == "no_bucket_map"


def test_bucket_for_rejects_bad_urls(daemon):
    g = UnixGovernor(daemon.sock)
    for bad in ("ftp://127.0.0.1/", "http://user:pw@127.0.0.1/",
                "http:///nohost"):
        with pytest.raises(GovernorDenied) as ei:
            run(g.bucket_for(bad))
        assert ei.value.code == "invalid_url"


# ---- acquire∕complete 全鏈（真 daemon 真帳） --------------------------------

def test_acquire_complete_round_trip(daemon):
    g = UnixGovernor(daemon.sock)

    async def flow():
        grant = await g.acquire("fixture", "get", trace_id="t1")
        assert grant.bucket == "fixture" and grant.lease_s > 0
        assert grant.permit_id
        await g.complete(grant, status=200)
        # 結帳後槽位回收：再領再結都成功。
        g2 = await g.acquire("fixture", "get", trace_id="t2")
        await g.complete(g2, status=404)
    run(flow())


def test_complete_requires_exactly_one_outcome(daemon):
    g = UnixGovernor(daemon.sock)

    async def flow():
        grant = await g.acquire("fixture", "get", trace_id="t")
        with pytest.raises(ValueError):
            await g.complete(grant)                          # 兩者皆無
        with pytest.raises(ValueError):
            await g.complete(grant, status=200, error="x")   # 兩者皆有
        with pytest.raises(ValueError):
            await g.complete(grant, status=99)               # 非合法 HTTP 狀態
        await g.complete(grant, status=503)                  # 真實 5xx 可結
    run(flow())


def test_concurrency_exhaustion_denies_with_zero_timeout(daemon):
    # fixture 桶 concurrency=8：佔滿後 timeout_s=0 的 acquire 即刻 deny。
    g = UnixGovernor(daemon.sock)

    async def flow():
        grants = [await g.acquire("fixture", "get", trace_id=f"c{i}")
                  for i in range(8)]
        with pytest.raises(GovernorDenied) as ei:
            await g.acquire("fixture", "get", trace_id="c9", timeout_s=0.0)
        assert ei.value.code in ("no_slot", "queued_ahead")
        for gr in grants:
            await g.complete(gr, status=200)
    run(flow())


def test_concurrent_leases_visible_in_state(daemon):
    g = UnixGovernor(daemon.sock)

    async def flow():
        grants = [await g.acquire("fixture", "get", trace_id=f"s{i}")
                  for i in range(3)]
        raw = await g._rpc("state", {"bucket": "fixture"}, 5.0)
        assert raw["concurrency"]["in_use"] >= 3
        for gr in grants:
            await g.complete(gr, status=200)
        raw2 = await g._rpc("state", {"bucket": "fixture"}, 5.0)
        assert raw2["concurrency"]["in_use"] == 0
    run(flow())


def test_unknown_bucket_is_explicit_denied(daemon):
    g = UnixGovernor(daemon.sock)
    with pytest.raises(GovernorDenied) as ei:
        run(g.acquire("no-such-bucket", "get", trace_id="t"))
    assert ei.value.code == "unknown_bucket"


# ---- 失敗語義（不確定零重試∕同 ID 重試） -----------------------------------

def test_lost_acquire_reply_is_uncertain_without_retry(daemon_factory):
    # 連上就收線的 UDS 樁：回覆遺失 → AcquireUncertain，且 acquire 零重試。
    d = daemon_factory()
    dead = str(d.tmp_dir_path / "dead.sock") if hasattr(d, "tmp_dir_path") \
        else d.sock + ".dead"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(dead)
    srv.listen(1)

    async def flow():
        import threading

        def accept_once():
            try:
                conn, _ = srv.accept()
                conn.close()
            except OSError:
                pass
        threading.Thread(target=accept_once, daemon=True).start()

        g = UnixGovernor(dead, rpc_timeout_s=2.0)
        calls = {"n": 0}
        orig = g._rpc_sync

        def counting(method, params, timeout):
            if method == "acquire":
                calls["n"] += 1
            return orig(method, params, timeout)
        g._rpc_sync = counting
        with pytest.raises(AcquireUncertain):
            await g.acquire("fixture", "get", trace_id="t")
        assert calls["n"] == 1        # 不確定態＝絕不自動重試
    try:
        run(flow())
    finally:
        srv.close()


def test_complete_retries_same_permit_id(monkeypatch):
    # daemon 端收不到時 complete 可重試，但必須永遠同一 permit_id。
    from types import SimpleNamespace
    from egressd_sidecar import governor as govmod

    g = UnixGovernor("/nonexistent/sock")
    seen = []

    async def fake_rpc(method, params, timeout):
        if method == "complete":
            seen.append(params["permit_id"])
            if len(seen) < 3:
                raise OSError("transient")
            return {"ok": True}
        raise AssertionError(f"unexpected method {method}")

    real_sleep = govmod.asyncio.sleep
    monkeypatch.setattr(govmod.asyncio, "sleep",
                        lambda *_a, **_k: real_sleep(0))

    async def drive():
        g._rpc = fake_rpc
        grant = SimpleNamespace(permit_id="P-SAME-ONLY", bucket="fixture",
                                lease_s=3.0)
        await g.complete(grant, status=200)
    run(drive())
    assert seen == ["P-SAME-ONLY"] * 3


def test_malformed_reply_is_protocol_error():
    g = UnixGovernor("/x")

    def bad_sync(method, params, timeout):
        return {"nope": 1}
    g._rpc_sync = bad_sync
    with pytest.raises(GovernorProtocolError):
        run(g.acquire("fixture", "get", trace_id="t"))


def test_grant_is_frozen_and_validated():
    with pytest.raises(Exception):
        Grant(permit_id="p", bucket="b",
              lease_s=1.0).lease_s = 2.0  # frozen  # type: ignore[misc]


# ---- permit 桶名配對（12-31 P0：#27 dynamic 出口立帳名 `<邏輯桶>@<出口>`）------
# 事故：daemon 對 dynamic 桶回 permit.bucket="bsinyi@local"，governor 以請求時
# 的邏輯桶名 "bsinyi" 逐字比對 → 判 invalid permit → AcquireUncertain →
# 瀏覽器鏈 fail-closed（net::ERR_BLOCKED_BY_CLIENT）。守則：許可證名字仍要
# 配對（防跨桶錯帳），但邏輯桶名 ∕ 該桶的實例名（恰好一個 @ 段）都算相符。

import json as _json  # noqa: E402
import os as _os  # noqa: E402
import tempfile as _tempfile  # noqa: E402
import threading as _threading  # noqa: E402


def _stub_daemon(canned: dict) -> str:
    """單發 UDS 樁：每條連線回固定回包行（不碰政策∕計價，只驗回包校驗層）。"""
    path = _os.path.join(_tempfile.mkdtemp(), "govstub.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(8)
    payload = (_json.dumps(canned) + "\n").encode()

    def serve():
        while True:
            try:
                conn = srv.accept()[0]
            except OSError:
                return
            try:
                conn.recv(65536)
                conn.sendall(payload)
            finally:
                conn.close()

    _threading.Thread(target=serve, daemon=True).start()
    return path


def _permit_canned(bucket: str) -> dict:
    return {"id": 1, "result": {"permit": {"permit_id": "p1",
                                           "bucket": bucket, "lease_s": 60}}}


def test_acquire_accepts_dynamic_instance_permit_name():
    g = UnixGovernor(_stub_daemon(_permit_canned("fixture@local")))
    grant = run(g.acquire("fixture", "scrape", "t-dyn"))
    assert grant.bucket == "fixture@local"     # 實例名要留給 page_control 用
    assert grant.permit_id == "p1"


def test_acquire_rejects_foreign_bucket_name():
    g = UnixGovernor(_stub_daemon(_permit_canned("other@local")))
    with pytest.raises(AcquireUncertain):
        run(g.acquire("fixture", "scrape", "t-foreign"))


def test_acquire_rejects_multi_at_instance_name():
    g = UnixGovernor(_stub_daemon(_permit_canned("fixture@local@evil")))
    with pytest.raises(AcquireUncertain):
        run(g.acquire("fixture", "scrape", "t-multiat"))


# ── page_enabled ∕ B 案逐對視窗（12-31 P0'：基名回 {桶@出口:{...}} 非平鋪）──

def _state_canned(result: dict) -> dict:
    return {"id": 1, "result": result}


def test_page_enabled_accepts_pairs_view_from_base_name():
    """#27 B 案：基名查 state 回逐對字典。unit 是桶的邏輯屬性（各實例同
    cfg），page_enabled 必須能在該視窗上判頁次制——否則 page 模式對所有
    dynamic 桶無聲熄火，全鏈退回 per_request（12-31 信義 A 腿超時真因）。"""
    pairs = {"fixture@local": {"base": "fixture",
                               "policy": {"unit": "page"}}}
    g = UnixGovernor(_stub_daemon(_state_canned(pairs)))
    assert run(g.page_enabled("fixture")) is True


def test_page_enabled_accepts_flat_single_instance():
    flat = {"base": "fixture", "policy": {"unit": "page"}}
    g = UnixGovernor(_stub_daemon(_state_canned(flat)))
    assert run(g.page_enabled("fixture@local")) is True


def test_page_enabled_false_for_request_unit():
    pairs = {"fixture@local": {"base": "fixture",
                               "policy": {"unit": "request"}}}
    g = UnixGovernor(_stub_daemon(_state_canned(pairs)))
    assert run(g.page_enabled("fixture")) is False
