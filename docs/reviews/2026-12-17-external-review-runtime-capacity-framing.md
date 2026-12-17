# Hermes egressd L0 review — runtime capacity and JSONL framing

Review date: 2026-12-17 (Asia/Taipei). Reviewed `main` at `09d35c174137c6be117143e999f396a74ca7da97`. This commit changed documentation after the implementation commit `cddf786`. No repository files or GitHub state were changed during this review.

## Executive decision

The H1-05 acceptance report reports 245 passing repository tests and green CI on Python 3.11/3.13. Those results establish the tested behavior, but two current implementation paths violate the published L0 contract. Keep the implementation-complete label qualified until the two regressions below are fixed and the focused tests plus full suite pass. The independent `consolidated_h1` original has documented red cases due to fixture/contract disputes; keep that limitation visible when describing acceptance.

| ID | Priority | Finding | Published contract |
| --- | --- | --- | --- |
| R1 | P1 | Hot-enabling the gate accepts a policy whose implied server pool and FD capacity exceed the already running daemon. The reported effective `server` capacity then differs from actual resources. | SPEC §6.7.2; consolidated proposal §§2, 8 |
| R2 | P2 | Buffered bytes from multiple valid JSONL requests are counted as one oversized request. Reads also continue while an RPC is in flight. | SPEC §6.7.3/§6.7.6; consolidated proposal §7 |
| T1 | Test coverage | Socket pseudo-random test claims duplicate-settlement coverage by counting generated `zomb` actions; it does not require any successful first/duplicate settlement. Epoch monotonicity samples only first and last observations. | Acceptance report's C2/C4 evidence |

## R1 — gate hot enable without reserved capacity

Source: [`policy.py` defaults and validation](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/egressd/policy.py#L28-L30), [`core.py` reload admission](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/egressd/core.py#L327-L382), [`server.py` one-time pool allocation](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/egressd/server.py#L78-L111), and [`SPEC.md` §6.7.2](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/docs/SPEC.md).

Reproduction on the source at this SHA, without a live UDS socket:

1. Start `Governor` with a valid policy containing a bucket, persistent `StateStore`, and no `egress_gate` or explicit `server`. Effective startup capacity is `max_workers=64`, `max_connections=128`; `Daemon.__init__` reads these only once and reserves 48 acquire workers.
2. Add `egress_gate: {rate_per_min: 1, burst: 1}` to the policy, leaving `server` absent, then call `reload_if_changed()`.
3. Observed: `gate.enabled=True`, policy reports `max_workers=280`, `max_connections=640`, `max_waiters_total=256`; the already allocated daemon remains at 64/128 and 48 acquire workers. The reload is accepted, without `restart_required`.

`explicit_server()` only compares the raw `server` block. Both copies are absent, so it misses the change in **effective** defaults when the gate is enabled. The 256th pending acquire can exhaust the 48-worker admission pool long before the configured 256-waiter queue is reached. The 257th request may therefore receive `server_overloaded` instead of reaching the governor for `queue_full`. This violates the published rule: a gate hot enable requiring more than the process reserved must reject the whole reload with `restart_required` while the old policy remains active.

**Suggested fix.** Record the immutable effective server configuration that the daemon actually allocates at startup, after state-store startup reconciliation and before serving. At each reload, preserve the existing explicit-server change check and also reject when the candidate policy's effective `server` configuration differs from that allocated configuration. All current `server` settings are copied into `Daemon` fields at construction, so this guard also prevents a misleading reported timeout/size limit after a reload. A future design could permit a reload with sufficient *actual* capacity while retaining the actual effective server values in `policy_get`, but it must define and test that contract explicitly. Emit `policy_reload_failed(code="restart_required")`, retain the old gate/epoch/policy, and make no transition-intent or GEP write. To hot enable the gate, start the process with explicit suitable server settings (for default 256 waiters, at least 280 workers and 281 connections; 640 connections recommended).

Minimal implementation at the current module boundary (the Hermes Agent should place the first assignment **after** `store.load(self)`, which may reconcile the effective policy):

```python
# Governor.__init__, after state-store startup reconciliation:
self._server_runtime = dict(self.policy["server"])

# Governor.reload_if_changed, after loading and validating candidate `pol`,
# before entering any staged transition or changing the effective policy:
if (explicit_server(self.policy_path) != self._server_explicit
        or pol["server"] != self._server_runtime):
    self._mtime = m
    self.audit.emit("policy_reload_failed", code="restart_required",
                    detail="server configuration differs from allocated runtime")
    return
```

Keep the existing raw check because an explicit `server` edit is currently restart-required even if the effective values happen to match. For stronger ownership, pass the daemon's actual immutable allocation into the governor at construction and use that as the comparison target; the above is the narrowest fix for the present startup sequence.

**Acceptance tests.** A disabled-default 64/128 process must reject enabling a default 256-waiter gate; no epoch advance and no journal transition. Restart with a policy that reserves 280/640, then enable the gate by reload with the same explicit `server`; this must succeed. Exercise the 256-waiter saturation and 257th-request `queue_full` through a real daemon. Verify `policy_get.server` and actual allocated resources remain consistent throughout.

## R2 — aggregate buffer mistaken for one frame

Source: [`server.py` read/dispatch and post-write pipeline](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/egressd/server.py#L463-L513).

The read path appends up to 65,536 bytes to `conn.buf`, checks `len(conn.buf) > max_request_bytes`, and only then looks for the first newline. This counts *all buffered frames* against one frame's size cap. It keeps reading even when `conn.inflight=True`; a later read can accumulate several individually valid requests and close the connection with `DENY_POLICY/bad_request`. A small in-memory reproduction sends 1,800 valid 39-byte `health` frames in one stream: the first read dispatches one frame; the next read emits `bad_request` before handling the remaining frames. The first frame was valid. The code's documented pipeline behavior cannot satisfy that outcome.

**Suggested fix.** Maintain a one-frame parser and pause `EVENT_READ` for a connection while its RPC is in flight; the selector wake pipe can rearm `EVENT_WRITE` on worker completion. Before dispatch, split at the first newline and apply `max_request_bytes` to that *one frame*, including the delimiter consistently. When a response finishes, validate and dispatch at most one buffered frame; resume reads only if no complete frame is buffered. A partial frame over the cap receives a protocol error and closes. Update selector-interest synchronization to support an unregistered in-flight connection with no pending output; do not leave a readable FD registered and spin. Keep the buffered tail bounded and validate it through the same parser on each step.

**Acceptance tests.** Pipeline multiple small valid frames whose aggregate size exceeds `max_request_bytes` and assert each receives a successful, ordered response. Send an oversized *single* frame and assert `bad_request` plus close. During a slow `acquire`, send pipelined frames and assert at most one in-flight request and no selector busy spin; after the first response, dispatch exactly one next frame. Test 1,024- and 65,536-byte configured limits.

## T1 — strengthen the randomized evidence

Source: [`test_socket_randomized.py` action assertions](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/tests/test_socket_randomized.py#L166-L187) and [final assertions](https://github.com/edwei-2021/hermes-egressd/blob/09d35c174137c6be117143e999f396a74ca7da97/tests/test_socket_randomized.py#L218-L264).

Record the number of actually executed successful first/duplicate `complete` pairs and require `>0` for each seed (or inject one deterministic pair before random actions). Track every observed epoch after each policy rewrite under the same serialization that orders the rewrite; assert each next epoch is at least the prior value. Generated `zomb` actions and `final_epoch >= initial_epoch` alone do not establish those properties. This is a claim-of-coverage gap, not evidence that production duplicate settlement or epochs are broken. Close the local HTTP fixture with both `shutdown()` and `server_close()`.

## Reproduction and handoff

The companion `test_review_runtime_boundaries.py` is deliberately **red on this SHA**. Run from a local checkout at the pinned commit:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install pyyaml requests pytest
PYTHONPATH=. .venv/bin/python -m pytest /path/to/test_review_runtime_boundaries.py -q
```

After fixes, run the focused test, the complete repository suite, then real-socket saturation/queue tests and CI for both supported Python versions. The P1 reproduction was executed in-process against the pinned code and produced startup 64/128 followed by an accepted enabled policy reporting 280/640 with 256 waiters. The P2 reproduction executed `Daemon._pump_read` against a deterministic fake socket and received `bad_request` for legal pipelined frames. This review environment does not permit creating AF_UNIX sockets, so the real-daemon saturation and pipeline cases remain required on Hermes's Linux/WSL or CI host.
