"""H1-03 回歸：資料面／管理面兩條 socket 分權。"""
import os
import stat

import pytest


def test_socket_permission_bits(daemon):
    assert stat.S_IMODE(os.stat(daemon.sock).st_mode) == 0o660
    assert stat.S_IMODE(os.stat(daemon.admin_sock).st_mode) == 0o600


def test_admin_methods_rejected_on_data_socket(daemon):
    r = daemon.rpc("breaker_reset", {"bucket": "fixture", "reason": "x"},
                   admin=False)
    assert r["error"]["code"] == "method_not_allowed"
    r = daemon.rpc("policy_get", {}, admin=False)
    assert r["error"]["code"] == "method_not_allowed"
    r = daemon.rpc("shutdown", {}, admin=False)
    assert r["error"]["code"] == "method_not_allowed"
    # daemon 必須還活著（拒絕不等於執行）
    assert daemon.rpc("health", {})["result"]


def test_admin_methods_work_on_admin_socket(daemon):
    r = daemon.rpc("policy_get")
    assert "policy" in r["result"]
    r = daemon.rpc("breaker_reset", {"bucket": "fixture", "reason": "測試解封"})
    assert r["result"]["ok"] is True
    assert "breaker_reset" in daemon.events()


def test_data_socket_has_readonly_domains(daemon):
    r = daemon.rpc("domains", {})
    assert r["result"]["domains"]["127.0.0.1"] == "fixture"
    # domains 屬資料面唯讀方法；管理面上不暴露（避免面界混淆）
    r = daemon.rpc("domains", {}, admin=True)
    assert r["error"]["code"] == "method_not_allowed"


def test_truly_unknown_method_still_unknown_method(daemon):
    r = daemon.rpc("mystery_method", {})
    assert r["error"]["code"] == "unknown_method"


def test_shutdown_only_on_admin(daemon_factory):
    d = daemon_factory(name="adm2")
    assert d.rpc("shutdown", {}, admin=False)["error"]["code"] == "method_not_allowed"
    assert d.rpc("shutdown", {})["result"]["ok"] is True
