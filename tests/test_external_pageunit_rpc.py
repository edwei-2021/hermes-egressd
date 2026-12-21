"""Real daemon JSONL/UDS probes for hermes-egressd@58a9608.

These use the repository's DaemonCtl fixture and require AF_UNIX sockets in
Linux/WSL CI. They do not require browser dependencies or remote hosts.
"""
from conftest import base_policy


PAGE = {"unit": "page", "rate_per_min": 60, "burst": 5,
        "concurrency": 2, "daily": 100, "page_hard_cap": 3,
        "child_inflight_cap": 2, "page_lease_s": 30,
        "max_page_waiters": 4, "protected": False}


def fields(phase, *, page="p", cap=None):
    result = {"phase": phase, "page_id": page,
              "context_id": "ctx", "top_target_id": "tab",
              "host": "127.0.0.1"}
    if cap is not None:
        result["page_capability"] = cap
    return result


def test_rpc_reload_rearms_once_and_keeps_page_owner(daemon_factory):
    daemon = daemon_factory(policy=base_policy(buckets={"fixture": PAGE}))
    before = daemon.result("state", {"bucket": "fixture"})
    opened = daemon.acquire(**fields("page_open"))["permit"]
    cap = opened["page_capability"]
    daemon.complete(opened["permit_id"])
    for _ in range(2):
        child = daemon.acquire(**fields("page_subresource", cap=cap))["permit"]
        daemon.complete(child["permit_id"])
    assert daemon.acquire(**fields("page_subresource", cap=cap))["deny"]["reason"] \
        == "page_hard_cap"
    reloaded = daemon.acquire(**fields("page_reload", cap=cap))["permit"]
    daemon.complete(reloaded["permit_id"])
    after = daemon.result("state", {"bucket": "fixture"})
    assert after["pages_open"] == 1
    assert before["tokens"] - 1.1 < after["tokens"] < before["tokens"]
    assert after["daily"]["used"] == 4
    assert daemon.events().count("page_document_reload") == 1
    close = {"bucket": "fixture", **fields("page_reload", cap=cap)}
    assert daemon.result("page_close", close)["ok"]
    assert daemon.result("state", {"bucket": "fixture"})["pages_open"] == 0


def test_rpc_rejects_missing_page_fields_without_spend(daemon_factory):
    daemon = daemon_factory(policy=base_policy(buckets={"fixture": PAGE}))
    before = daemon.result("state", {"bucket": "fixture"})
    request = {"bucket": "fixture", "op": "get", "phase": "page_reload",
               "page_id": "p", "context_id": "ctx", "top_target_id": "tab"}
    error = daemon.error("acquire", request)
    assert error["code"] == "bad_params"
    after = daemon.result("state", {"bucket": "fixture"})
    assert after["daily"]["used"] == before["daily"]["used"]
    assert after["tokens"] == before["tokens"]


def test_rpc_crash_replay_invalidates_page_but_preserves_daily(daemon_factory):
    daemon = daemon_factory(policy=base_policy(buckets={"fixture": PAGE}))
    opened = daemon.acquire(**fields("page_open"))["permit"]
    cap = opened["page_capability"]
    daemon.complete(opened["permit_id"])
    reloaded = daemon.acquire(**fields("page_reload", cap=cap))["permit"]
    daemon.kill9()
    resumed = daemon.reopen()
    state = resumed.result("state", {"bucket": "fixture"})
    assert state["pages_open"] == 0
    assert state["daily"]["used"] == 2
    assert resumed.acquire(**fields("page_subresource", cap=cap))["deny"]["reason"] \
        == "unknown_page"
    resumed.complete(reloaded["permit_id"])
    assert resumed.result("state", {"bucket": "fixture"})["daily"]["used"] == 2
