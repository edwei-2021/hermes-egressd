"""政策熱重載與啟動閘門。"""
import subprocess
import sys
import os

import pytest
import yaml

from conftest import base_policy, DaemonDied, REPO


def test_policy_hot_reload(daemon):
    old = daemon.result("policy_get")
    assert old["hash"]
    new = base_policy(buckets={"fixture": {"rate_per_min": 7777}})
    daemon.rewrite_policy(new)
    got = daemon.result("policy_get")            # policy_get 觸發重載
    assert got["hash"] != old["hash"]
    assert got["policy"]["buckets"]["fixture"]["rate_per_min"] == 7777.0
    daemon.wait_for_event("policy_reload")
    # 新政策即刻生效：acquire 路徑也走新值
    pid = daemon.permit()
    daemon.complete(pid)


def test_policy_reload_bad_file_keeps_old(daemon):
    old_hash = daemon.result("policy_get")["hash"]
    with open(daemon.policy_file, "w", encoding="utf-8") as f:
        f.write("version: 1\nbuckets:\n  fixture:\n    rate_per_min: 0\n")  # 非法
    got = daemon.result("policy_get")
    assert got["hash"] == old_hash               # 保留舊政策
    daemon.wait_for_event("policy_reload_failed")
    assert daemon.permit()                       # 仍能服務


def test_startup_rejects_bad_policy(daemon_factory):
    bad = {"version": 1, "buckets": {"x": {"rate_per_min": 60, "mystery_key": 1}}}
    with pytest.raises(DaemonDied) as ei:
        daemon_factory(policy=bad, name="bad")
    assert ei.value.code == 2
    assert "政策非法" in ei.value.stderr


def test_startup_rejects_unknown_domain_target(daemon_factory):
    bad = base_policy(domains={"evil.example": "no-such-bucket"})
    with pytest.raises(DaemonDied):
        daemon_factory(policy=bad, name="bad2")


def test_cli_version_flag():
    r = subprocess.run([sys.executable, "-m", "egressd", "--version"],
                       cwd=REPO, capture_output=True, text=True)
    assert r.returncode == 0
    assert r.stdout.strip()  # 印出版本號


def test_cli_requires_socket_and_policy():
    r = subprocess.run([sys.executable, "-m", "egressd"],
                       cwd=REPO, capture_output=True, text=True)
    assert r.returncode == 2
    assert "必要參數" in r.stderr
