# H1-05 v3 Review: Global Gate and DRR Scheduler

**For:** Hermes Agent and Ed  
**Date:** 2026-12-16 (Asia/Taipei)  
**Reviewed:** attached `DESIGN-global-gate (1).md`, corresponding to [`docs/DESIGN-global-gate.md` at `ceeb25c2f0e4926f84bcb975de650b04ef27ca67`](https://github.com/edwei-2021/hermes-egressd/blob/ceeb25c2f0e4926f84bcb975de650b04ef27ca67/docs/DESIGN-global-gate.md). The production `core.py`, `server.py`, `statestore.py`, `policy.py`, and `egressd_client.py` blobs are unchanged from the v2 review.  
**Action:** Revise the specification before implementation approval. This review makes no GitHub repository changes.

## What v3 fixed

The revision correctly identifies that the previous one-grant-per-bucket loop did not implement weighted service. It adds explicit client retry mappings and the real `acquire_deny` event name, proposes a separate `gate_state()` method, requires an explicit burst, limits the claim about disconnect cancellation, describes journal schema changes and a rollback sequence, and removes the incorrect EWMA-as-percentile claim. These are meaningful improvements. The remaining items below are new counterexamples or incomplete execution contracts in v3; they should not be read as a request to undo those improvements.

## Release blockers

| ID | Evidence and minimal counterexample | Required correction | Acceptance test |
| --- | --- | --- | --- |
| V3-01 — weight still collapses to 1:1 | §6.3 lines 163–174 keeps only `cursor`, described as last served bucket. With weights A=3, B=1, global `burst=1`, and one replenished token per wake, the first grant visits A and leaves two credits. At the next wake, `next_nonempty_ring(cursor=A)` visits B, despite the comment saying to remain at A. Eight grants are `ABABABAB`, or 4:4. The existing H1 test kit's weighted UDS case uses this exact burst size. | Persist **active visit**, bucket and remaining deficit separately from the last-served cursor. When global credit runs out mid-visit, resume the same eligible bucket without adding a second quantum. Advance only when its quantum/deficit is exhausted, queue empties, or it becomes locally ineligible. Document behavior when a bucket becomes ineligible mid-visit. | Two continuously backlogged eligible buckets, weights 3:1, global burst 1, one token per refill: first eight *scheduled* grants contain 6 A and 2 B; equal weights alternate. Repeat with redundant wakeups and with bursts 1, 2, and 8. |
| V3-02 — no-progress infinite loop under the governor lock | §6.3 lines 164–168 executes `continue` when a nonempty bucket is locally ineligible. If every queued bucket has an exhausted local rate or full slot while the gate has one token, every iteration leaves `gate.tokens >= 1`, and `next_nonempty_ring` always returns a bucket. The pass never exits; other calls cannot acquire the lock. | Count distinct buckets visited **without a grant** and stop after a full ring. Determine the next local eligibility time or wait for `complete`/reaper/reload. Expire timed-out waiters even when no bucket can issue. A scheduler pass must have a finite, documented work bound. | Queue two locally rate-exhausted buckets while the gate is full; a concurrent `health` and `complete` call returns within a bounded time, and the scheduler thread waits rather than spinning. |
| V3-03 — a later waiter can miss its deadline | §3 line 66 schedules from the *head* waiter deadline only. In one FIFO, W1 has deadline t=10 s and W2 has deadline t=0.1 s. No token or local slot is available before t=1 s. If the scheduler alone resolves timeouts, W2 may receive its timeout nearly 0.9 s late. The document does not define an independent timed wait in the W2 handler. | Either track the earliest deadline among **all** waiters (deadline heap plus ID map), or give each handler a timed wait that acquires the governor lock and performs its own WAITING-to-TIMED_OUT transition. In either design remove a timed-out non-head from its FIFO, update counters and signal/return once. Deadline comparison uses `now >= deadline`. | W1 long deadline, W2 short deadline behind W1, no eligible permit: W2 times out near its own deadline while W1 stays queued. Then grant W1 and verify FIFO/counters remain valid. |
| V3-04 — event wakeup can be lost | §3 lines 65–68 uses `Event.wait(t)` and `set()` but does not specify the ordering of `clear()`, recomputing the next wake time, and releasing the governor lock. Clearing after a producer sets the event can lose a `complete` or reload notification. | Use a `Condition` attached to the scheduler lock, with `wait()` atomically releasing that lock, or define a generation counter and an Event clear/set protocol under the **same** lock. Recompute wake time in a loop after every notification or timeout. Do not promise literal “immediate” service; specify a measurable scheduling-latency objective and tolerance. | Force a notification at each boundary between compute, clear and wait; no waiter misses a newly free slot or token, and shutdown joins the scheduler thread. |
| V3-05 — queue limit is not a worker-thread limit | §8 lines 198–200 says registration is checked before allocating a long-lived thread and that listen backlog 128 bounds threads. The current [`ThreadingUnixStreamServer`](https://github.com/edwei-2021/hermes-egressd/blob/ceeb25c2f0e4926f84bcb975de650b04ef27ca67/egressd/server.py#L39-L53) creates a handler thread **before** dispatching `acquire`; its AF_UNIX backlog is not a TCP SYN queue. Clients that connect and send no newline can also hold handler threads without ever entering the waiter table. | Treat `max_waiters_*` as bounds on WAITING records only. Add a separate bounded connection/worker admission mechanism before worker creation, an initial line read deadline and maximum request size. Define overload behavior at the server limit separately from `result.deny(queue_full)`, which requires a parsed acquire request. Remove the assertion that a governor check bounds all threads or that AF_UNIX has TCP SYN retries. | Open more than the worker limit in idle or partial-line connections; verify bounded threads/fds, fast rejection or documented backpressure, and continued progress for an existing permit's `complete`. Independently fill waiter caps and assert `queue_full`. |
| V3-06 — deleting a bucket strands issued permits | §9 line 208 asks `_build_states` to delete removed buckets immediately. Current [`complete`](https://github.com/edwei-2021/hermes-egressd/blob/ceeb25c2f0e4926f84bcb975de650b04ef27ca67/egressd/core.py#L283-L341) finds an issued permit by searching `gov.state`. Removing the bucket makes a valid in-flight permit `unknown_permit`; late completion, lease expiry and journal replay can also lose its history. | Retire a removed bucket: reject **new** acquires and cancel its waiters, but retain its permit/closed state until all outstanding and replay-relevant records are settled or safely migrated. Specify when a retired bucket disappears from `state()` and snapshots. Do not delete the accounting object merely because it leaves the active policy. | Issue a permit, reload a policy that removes its bucket, then complete it; expect a recognized, once-only settlement. Repeat with SIGKILL before completion and with lease expiry. New acquires must fail. |
| V3-07 — cancellation has no RPC result contract | §6.2 lines 153–155 introduces CANCELLED causes `policy_reload`, `bucket_removed`, `shutdown`, but §5.1 and the client mapping define no response class, `result.deny` reason, `retry_after_s`, or JSON-RPC error for them. The statement “one request, one response” is therefore untestable. Current [`server._exit`](https://github.com/edwei-2021/hermes-egressd/blob/ceeb25c2f0e4926f84bcb975de650b04ef27ca67/egressd/server.py#L103-L107) calls `os._exit(0)` after 0.15 s and uses daemon handler threads, which cannot guarantee 256 cancellation replies are delivered. | Define the exact wire result and Python client mapping for **each** cancellation cause. On shutdown, reject new requests, signal waiters, allow bounded time for handlers to send replies, flush state, and only then exit; replace the 0.15 s `os._exit` path if the guarantee is required. If bounded drain expires, document that a client may see a transport error and retry safely. | Saturate the queue, trigger each cancellation cause and parse actual RPC/client responses; assert one terminal outcome per waiter. Test graceful shutdown with the maximum configured waiters and a slow client. |
| V3-08 — reload cannot promise ordinary rollback after journal failure | §9 lines 205–212 changes in-memory state/cancels waiters before appending `GEP`, then promises full rollback if any step fails. An append can fail after a partial JSONL write; it may be impossible to know whether the transition was recorded, and already signalled clients cannot be retracted. The current [`StateStore.append`](https://github.com/edwei-2021/hermes-egressd/blob/ceeb25c2f0e4926f84bcb975de650b04ef27ca67/egressd/statestore.py#L98-L108) writes and flushes without a transaction rollback primitive. | Validate and build a staged policy/queue transition first. Under the lock, record the ordered transition **before any externally visible grant or cancellation under the new epoch**, using the same documented crash durability level as permit events. If persistence fails or its outcome is ambiguous, enter a fail-closed mode and stop new grants; do not claim an ordinary in-memory rollback repaired the journal. Define how startup resolves current policy hash versus the last recorded epoch. | Inject write failure before, during and after `GEP`; SIGKILL at each boundary. No grant uses an epoch absent from the replayable journal after process crash, no waiter receives two terminal outcomes, and ambiguous state refuses startup until repaired. Power-loss durability requires a separate fsync decision. |

## Additional specification corrections

| ID | Location | Exact improvement |
| --- | --- | --- |
| V3-09 | §5.1 line 112 | Resolve reason selection by **stage**, not by comparing unrelated delays. A protected breaker has `retry_after_s=null`, so “choose the maximum” is undefined. Decide breaker/daily first; if a positive-timeout request must queue and its capacity is exhausted, return `queue_full` regardless of the estimated token refill delay. If a zero-timeout caller encounters an eligible queued turn while the gate still has tokens, define a distinct retryable reason such as `queued_ahead`; `global_rate_exhausted` would be factually false. Define its client mapping and retry hint. |
| V3-10 | §5.3 lines 119–130 | Specify the complete `gate_state()` JSON for **disabled** and never-enabled gate, including `epoch`, `tokens`, `waiters`, `denied`, and `cursor_bucket` nullability/reset rules. Snapshot reads may show a later refilled token value because monotonic time moves; test observational purity with a frozen clock or a timestamp, not equality across real-time reads. |
| V3-11 | §7 lines 188–193 | Handle a `GEP` event **before** the existing bucket lookup: current [`_apply_event`](https://github.com/edwei-2021/hermes-egressd/blob/ceeb25c2f0e4926f84bcb975de650b04ef27ca67/egressd/statestore.py#L275-L281) accesses `ev["b"]`, while the proposed `GEP` has no `b`. Define whether booting from a persisted enabled epoch emits a *new* transition or only a startup audit record, and what to do if the policy file/hash disagrees with the last journal epoch. Include exact `gw` precision and tolerated waterline error. |
| V3-12 | §6.4 lines 180–184 | Withdraw the stated grant/time bound until the corrected scheduler has a formal state model. The current proof assumes one visit per ring round, while §6.3 defines no round boundary; a grant bound also needs the first refill wait and scheduler wake latency. Prove an upper bound only for continuously backlogged, locally eligible, unexpired waiters and explicitly include deficit cap and active visit state. |
| V3-13 | §4 lines 90–95 | Say whether integer-valued floats such as `1.0` count as valid `gate_weight` and waiter limits; distinguish `bool` from `int`. Enforce a finite positive rate and burst, a finite upper limit for waiter counts, and a string-only bucket name validator. The YAML example is now quoted, but the validator must also reject an unquoted numeric key. |
| V3-14 | §10 lines 214–219 | A “pinned commit hash” for an external conformance package requires a reachable repository/artifact and a verified SHA-256 of the exact ZIP or files. Do not make an unpublished package a mandatory CI dependency without a reproducible acquisition path. The previous H1 test ZIP is a **partial** acceptance kit: it does not cover the newly specified `gate_state`, `queue_full`, cancellation, or server worker limits; add tests before claiming complete v3 conformance. |
| V3-15 | §14 lines 262, 268 | A08 says “mixed disconnects” but §15.2 explicitly defers immediate disconnect removal; rewrite the assertion to deadline/shutdown cleanup. FN-14 needs a workload that leaves all buckets continuously eligible and queues sufficiently long to measure shares; otherwise a nonzero grant count alone does not establish weighted fairness. |

## Replacement scheduler skeleton for §6.3

This is a behavioral sketch, not a drop-in implementation. Keep one active visit across calls so that `burst=1` still honors a 3:1 quantum.

```python
def schedule(now):
    refill_gate_and_children(now)
    expire_all_due_waiters(now)  # includes non-head waiters
    inspected_without_grant = 0

    while gate.tokens >= 1 and any_waiters():
        if active_visit is None:
            j = next_nonempty_bucket_after(cursor)
            active_visit = j
            deficit[j] = min(deficit[j] + weight[j], deficit_cap)

        j = active_visit
        if not locally_eligible(j) or deficit[j] < 1 or not waiters[j]:
            if not waiters[j]:
                deficit[j] = 0
            finish_visit_and_advance_cursor(j)
            inspected_without_grant += 1
            if inspected_without_grant >= number_of_nonempty_buckets():
                break  # no grant possible in this pass
            continue

        head = waiters[j][0]
        if now >= head.deadline:
            expire_one_waiter(head)
            continue
        commit_one_grant_atomically(head)  # parent, child, permit, journal, result
        deficit[j] -= 1
        inspected_without_grant = 0
        if deficit[j] < 1 or not waiters[j] or not locally_eligible(j):
            finish_visit_and_advance_cursor(j)
        # If gate.tokens fell below 1 but deficit remains, retain active_visit.

    arm_timer_for_next_credit_or_any_waiter_deadline()
```

The sketch still needs a concrete choice for temporarily ineligible buckets: reset their deficit, or retain a bounded remainder and advance. Specify that choice and test the resulting transient fairness. For zero-timeout callers, run this pass first and define the denial reason if an eligible queued turn owns the next token. Use `Condition` or an equivalent generation-aware notification protocol for the scheduler wake loop.

## Required red-green tests

| Test | Minimal setup | Must fail under v3 pseudocode, then pass after correction |
| --- | --- | --- |
| R01 | Two always-eligible queues, weights 3:1, global burst 1 and one token per virtual refill | The first eight scheduled grants are 6:2, and redundant scheduler notifications leave the sequence unchanged. The v3 cursor-only loop gives 4:4. |
| R02 | Gate has one token; two nonempty queues both lack local tokens or slots; call `health` concurrently | Scheduler pass terminates promptly; `health` returns. The v3 `continue` loop spins under the lock. |
| R03 | Same-bucket W1 deadline 10 s and W2 deadline 0.1 s, no credit until 1 s | W2 times out near 0.1 s without removing W1 or waiting for its head deadline. |
| R04 | Notify exactly between wake-time computation and entering the wait | No lost notification; waiter receives the freed slot/credit by its stated deadline. |
| R05 | Hold 300 idle or partial-line Unix socket connections while waiter cap is 256 | A separately specified server worker limit holds; an existing `complete` still runs. Waiter count alone cannot certify this. |
| R06 | Grant to bucket A, hot reload removes A, then `complete` the old permit; repeat after SIGKILL | Old permit is recognized once; new A acquires fail; replay retains A's accounting until retirement. |
| R07 | Fill waiters; remove a bucket, disable gate, and shut down in separate tests | Every cause has a documented wire response or documented transport fallback, client classification, and at most one terminal audit. |
| R08 | Fault-inject GEP append and kill at each reload phase | No externally visible grant commits an epoch missing from the durable journal; ambiguous writes fail closed. |
| R09 | Gate token available but eligible queued turn owns it; zero-timeout caller from another bucket arrives | Caller receives the **specified** retryable queue-priority reason; queued turn obtains the token. |

The earlier H1-05 test kit already exercises a real 3:1 backlog, fake-clock parent/child credit decisions, a refill-before-deadline waiter, and a rate-change replay. Retain those tests and add R01–R09 rather than treating the previous ZIP's 14 candidate cases as full v3 coverage. Run the repository and independent L0 baseline tests before H1 tests, on Linux/WSL2 and both CI Python versions.

**Review decision:** Hold implementation approval for V3-01 through V3-08. The revised document should make the wire result, scheduler progress, timer semantics, server capacity, bucket retirement, and persistence failure handling executable. Then apply V3-09 through V3-15 as contract/test corrections before declaring the feature complete.
