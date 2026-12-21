"""Real JSONL/UDS page-unit acceptance tests for Linux/WSL CI.

Unlike the in-memory oracle, these tests exercise server dispatch and the
durable journal. They use only the repo's local daemon fixture, no web site.
The sandbox used to author this patch disallows AF_UNIX sockets; run in CI.
"""
from conftest import base_policy


PAGE = {"unit": "page", "rate_per_min": 60, "burst": 3,
        "concurrency": 2, "daily": 10, "page_hard_cap": 4,
        "child_inflight_cap": 1, "page_lease_s": 10,
        "max_page_waiters": 4, "protected": True}


def _params(phase, page="p", cap=None):
    args = {"phase": phase, "page_id": page,
            "context_id": "context", "top_target_id": "target",
            "host": "127.0.0.1"}
    if cap is not None:
        args["page_capability"] = cap
    return args


def test_real_rpc_dispatch_open_child_close_and_daily(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={"fixture": PAGE}))
    initial = d.result("state", {"bucket": "fixture"})
    main = d.acquire(**_params("page_open"))["permit"]
    assert main["page_capability"]
    d.complete(main["permit_id"])
    child = d.acquire(**_params("page_subresource",
                                cap=main["page_capability"]))["permit"]
    # The second child queues/denies while the first holds the child cap.
    assert d.acquire(**_params("page_subresource",
                               cap=main["page_capability"]))["deny"]["reason"] \
        == "child_wait_for_slot"
    state = d.result("state", {"bucket": "fixture"})
    assert state["pages_open"] == 1
    assert state["tokens"] > initial["tokens"] - 1.1
    assert state["daily"]["used"] == 2
    assert state["concurrency"]["in_use"] == 1
    d.complete(child["permit_id"])
    assert d.result("page_close", {"bucket": "fixture", **_params(
        "page_subresource", cap=main["page_capability"])})["ok"]
    assert d.result("state", {"bucket": "fixture"})["pages_open"] == 0


def test_real_rpc_phase_validation_and_request_compatibility(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={"fixture": PAGE}))
    assert d.error("acquire", {"bucket": "fixture", "op": "get",
                               "phase": "typo"})["code"] == "bad_params"
    legacy = d.acquire()["permit"]
    assert "page_capability" not in legacy
    d.complete(legacy["permit_id"])
    wrong = d.acquire(**_params("page_subresource", cap="bad"))
    assert wrong["deny"]["reason"] == "unknown_page"


def test_real_rpc_restart_invalidates_page_but_keeps_daily(daemon_factory):
    d = daemon_factory(policy=base_policy(buckets={"fixture": PAGE}))
    main = d.acquire(**_params("page_open"))["permit"]
    daily = d.result("state", {"bucket": "fixture"})["daily"]["used"]
    d.kill9()
    resumed = d.reopen()
    state = resumed.result("state", {"bucket": "fixture"})
    assert state["pages_open"] == 0
    assert state["daily"]["used"] == daily
    refused = resumed.acquire(**_params("page_subresource",
                                         cap=main["page_capability"]))
    assert refused["deny"]["reason"] == "unknown_page"
