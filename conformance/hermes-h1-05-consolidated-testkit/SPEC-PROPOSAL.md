# H1-05 Consolidated Specification Proposal

**For:** Hermes Agent and Ed  
**Date:** 2026-12-16 (Asia/Taipei)  
**Status:** Complete external **proposal** for a single adoption decision; no production implementation or passing H1 result is implied.  
**Reference:** [`docs/DESIGN-global-gate.md` v4 at `2d0aaedb19cb260e984d685dcb7efa7408388fe7`](https://github.com/edwei-2021/hermes-egressd/blob/2d0aaedb19cb260e984d685dcb7efa7408388fe7/docs/DESIGN-global-gate.md), corresponding to the supplied attachment (Git blob `944fd32273266b98d7303d11433ac121d4017a22`), and [`docs/SPEC.md` v0.3](https://github.com/edwei-2021/hermes-egressd/blob/2d0aaedb19cb260e984d685dcb7efa7408388fe7/docs/SPEC.md).  
**Repository boundary:** This file is guidance to be passed to Hermes Agent. It was created outside the GitHub repository. No repository files were modified.

## 1. Decision and scope

Adopt the following as the **one coherent candidate contract** for H1-05. Replace the conflicting portions of the v4 design with this document, and promote the public interface portions to `docs/SPEC.md` as interface `l0.2` after Hermes Agent accepts them. All numbers below are concrete proposed defaults and test values, not measurements of production traffic.

L0 remains a pure Unix-domain-socket (UDS) admission service. The global gate meters **permits**, not HTTP bytes. Every issued permit, including a half-open breaker probe, consumes one global token. Regular permits also consume one child-bucket token and one concurrency slot and increment daily usage. A half-open probe keeps existing L0 behavior: it bypasses the child token and may occupy at most one extra probe slot, but consumes one global token, occupies its own lease, and increments daily usage. Thus normal in-flight count is at most `concurrency`; including the single probe it is at most `concurrency + 1`. Neither this feature nor its tests implement CBR/ABR/UBR byte-bandwidth classes, TLS interception, proxy routing, or observation of traffic that bypasses the sanctioned client.

**Safety invariants (安全不變式):**

1. No grant is externally returned before the journal contains its epoch and permit event at the documented SIGKILL durability level.
2. Each committed permit debits the global gate exactly once. A deny, timeout, cancellation, duplicate completion, or read-only RPC never debits it. A later completion/lease expiry never refunds rate tokens.
3. Within one unchanged enabled policy epoch, for every time interval of length `T`, at most `burst + (rate_per_min / 60) × T` global grants can be issued, allowing floating-point comparison tolerance but never a whole extra permit. An enable/reload starts a new envelope; do not apply a single old-rate bound across a policy transition. The gate is conservatively rebased on restart as defined in §8.
4. Same-bucket WAITING requests are granted FIFO; expired or canceled requests leave the queue exactly once. Continuously backlogged, unexpired, locally eligible buckets receive weighted service under the scheduler in §5.
5. Pending requests, accepted sockets, parser buffers, worker threads, and response buffers have separate bounds. A full resource class has a specified result.
6. A missing `acquire` response has an **unknown outcome** (結果未確定). The client never treats a broken connection as proof that no permit was issued.

## 2. Policy schema and validation

```yaml
egress_gate:
  rate_per_min: 480
  burst: 240
  max_waiters_total: 256
  max_waiters_per_bucket: 32
server:
  max_workers: 280
  max_connections: 640
  line_read_timeout_s: 5
  max_request_bytes: 65536
  max_response_bytes: 1048576
buckets:
  "591":
    rate_per_min: 60
    burst: 5
    concurrency: 3
    gate_weight: 1
```

| Key | Required contract |
| --- | --- |
| `egress_gate` | Absent or `null` disables the gate and its waiting queue. A mapping enables it. Unknown keys are invalid. |
| `rate_per_min`, `burst` | Both required when enabled. Number, excluding `bool`; finite; `0 < rate_per_min ≤ 600000`, `1 ≤ burst ≤ 1000000`. The burst can be fractional only if explicitly supported; this proposal requires **strict integer burst** for predictable one-permit units. The rate may be floating point. |
| `max_waiters_total` | Strict integer (reject `bool` and `256.0`), `1..488`, default 256. This bounds WAITING records only. |
| `max_waiters_per_bucket` | Strict integer, `1..max_waiters_total`, default 32. |
| `gate_weight` | Strict integer `1..100`, default 1; validate even while the gate is disabled. |
| `server.max_workers` | Strict integer `24..512`, default 280 when the gate is enabled; must be at least `max_waiters_total + 24` (eight spare acquire workers, eight complete workers, eight other workers). When disabled, default 64 and require at least 24. A configured value applies to the **whole daemon across both sockets**. |
| `server.max_connections` | Strict integer `max_workers + 1..8192`, default 640 with the enabled defaults and 128 when disabled. Counts accepted sockets across both UDS endpoints, including idle parsers and active RPCs. |
| `server.line_read_timeout_s` | Finite number excluding `bool`, `0.1..30`, default 5. Measured from acceptance to the next complete newline frame; restarts for each subsequent frame. |
| `server.max_request_bytes` | Strict integer `1024..1048576`, default 65536; includes the newline. |
| `server.max_response_bytes` | Strict integer `4096..8388608`, default 1048576; includes newline. An overlarge state response receives `DENY_POLICY/response_too_large` if a compact error fits, then the connection closes. |
| `buckets` and `domains` keys | Require strings; unquoted YAML numeric `591:` is invalid. Reject unknown keys at every level. Preserve existing child-bucket validation, except for the explicit changes here. |

Validation fails before socket creation with exit 2. Invalid hot reload preserves the active policy and records `policy_reload_failed`; no epoch increment. When the gate is enabled, empty `--state-dir ""` is invalid and exits 2. This rule makes the persisted-epoch invariant enforceable. The `480/min, burst 240` initial value is **experimental**: its first 60-second envelope can reach 720 grants. Change it only through a measured policy review, never a hard-coded client delay.

Because disabled-mode defaults reserve fewer server resources, hot-enabling a gate with 256 waiters requires the server to have been started with explicit `max_workers≥280` and `max_connections≥281` (640 recommended). Otherwise the hot reload returns `restart_required`, leaves the old policy active, and the operator restarts with sufficient admission capacity before enabling. The same rule applies to any reload that would violate the already allocated worker/connection capacities.

## 3. RPC surface and result shapes

`gate_state` is a **data-socket** read-only method with `params={}`. Retain `state`, `domains`, `health`, `acquire`, and `complete` on the data socket; retain existing admin methods on the admin socket. Add `api_version: "l0.2"` to `health`, and update `EgressClient` before enabling the gate in production. A legacy client that maps an unknown denial to `EgressBlocked` must not be described as transparently compatible with new transient reasons.

Successful `acquire` continues to return `{"permit":{...}}`; a business denial returns `{"deny":{"reason":"...","retry_after_s":...,"protected":false,"waited_s":...}}`. Protocol/resource failure returns the existing JSON-RPC `error` shape with `class`, `code`, and `message`, optionally `retry_after_s`. `id` echoes a parsed request ID; errors before a complete frame use `id:null`. There is at most one RPC response per request. A response write failure can still prevent delivery; it does not reverse a committed grant.

| Condition, in priority order | Wire result | Client result |
| --- | --- | --- |
| Unknown/retired bucket, invalid params | Existing `DENY_POLICY` error such as `unknown_bucket`/`bad_params` | `EgressPolicy` |
| Protected or terminal breaker | `deny.reason=breaker_open`, `retry_after_s=null` | `EgressBlocked` |
| Timed breaker | `deny.reason=breaker_open`, finite rounded-up hint | `EgressBlocked` |
| Daily budget exhausted | `deny.reason=daily_budget`, hint until local next-day reset | `EgressBudget` |
| Positive-timeout request must enqueue, waiter cap full | `deny.reason=queue_full`, `retry_after_s=0.5` | `EgressRetryAfter` |
| Zero-timeout caller is behind its own FIFO, or a budget-limited scheduler pass leaves another locally eligible older waiter with at least one global token | `deny.reason=queued_ahead`, `retry_after_s=0.5` | `EgressRetryAfter` |
| No global token after serving older queues | `deny.reason=global_rate_exhausted`, time until one token (rounded up) | `EgressRetryAfter` |
| Global token available, child token missing | `deny.reason=rate_exhausted`, rounded-up hint | `EgressRetryAfter` |
| Global token available, child slot missing | `deny.reason=no_slot`, rounded-up lease estimate | `EgressRetryAfter` |
| Enqueued waiter reaches its own deadline | `deny.reason=wait_timeout`, `retry_after_s=0.5`; `waited_s` reflects real elapsed time | `EgressRetryAfter` |
| Gate disabled by reload while waiting | `deny.reason=gate_disabled`, `retry_after_s=0.5` | `EgressRetryAfter` |
| Bucket removed by reload while waiting | `deny.reason=bucket_removed`, `retry_after_s=null` | `EgressBlocked` |
| Daemon begins graceful shutdown while waiting | `deny.reason=daemon_shutdown`, `retry_after_s=0.5` | `EgressRetryAfter` |
| Parsed RPC has no available method worker | `error.class=RETRY_AFTER`, `code=server_overloaded`, `retry_after_s=0.5` | `EgressRetryAfter` |
| Initial frame timeout/too long/invalid JSON | `error.class=DENY_POLICY`, `code=bad_request` or existing `bad_json`, `id:null` if unparsable; close | `EgressPolicy` |
| Journal fails while deciding | `error.class=BLOCKED`, `code=state_unavailable` if deliverable; process exits 3 | `EgressBlocked`, or transport outcome unknown for an acquire |

Reason precedence for a **new** request: validation/retired status, breaker, daily, then run a bounded scheduler pass for prior waiters, then own FIFO and eligible older work, global credit, child credit, and slot. For `timeout_s>0`, enqueue if any of those last four constraints blocks issuance and queue capacity remains; for `timeout_s=0`, return the first applicable immediate reason. `queue_full` applies only when a request would actually enqueue. A half-open probe needs global credit; if global credit is missing, use `global_rate_exhausted` and leave its probe opportunity unclaimed. `retry_after_s` is nonnegative and always rounded **up** to three decimal places; a positive delay is at least 0.001. `null` means no automatic retry estimate.

`timeout_s` is finite, `0..3600`, excludes `bool`/NaN/infinity. A positive deadline is computed once from monotonic time upon request admission. A request never receives a grant at or after its deadline. If a hard breaker/daily block arises while it is queued, remove it immediately and return that denial; if removal/disable/shutdown occurs, use the specified cancellation. If a deadline and grant are observed in the same locked pass, deadline wins.

`gate_state()` returns the same field set in both modes. Enabled: `{enabled:true,epoch,rate_per_min,burst,tokens,denied,waiters_total,waiters,cursor_bucket,active_visit,journal_ok}`. Disabled: `{enabled:false,epoch,rate_per_min:null,burst:null,tokens:null,denied,waiters_total:0,waiters:{},cursor_bucket:null,active_visit:null,journal_ok:true}`. Epoch is zero only before the first transition and never decreases. Read-only methods must not refill or mutate the stored token watermark; they may compute a projected display value at the returned `observed_at_wall_s`. `state()` retains its existing shape and may add read-only waiter/retired metadata.

## 4. Waiter state and queue ownership

Each waiter has a monotonic deadline, sequence number, bucket generation, immutable RPC ID and connection handle, state `WAITING | GRANTED | TIMED_OUT | CANCELLED | DENIED`, and a single terminal result. One per-bucket FIFO stores only WAITING records. A deadline min-heap contains **all** WAITING records, including non-head requests. A map `waiter_id → record` and lazy tombstones make heap deletion bounded; compact the heap when stale entries exceed twice the live count. All transitions, queue counters, maps, and permit decisions occur under the governor lock. A handler waiting on a condition reads only its recorded terminal result; it does not issue a second permit on wake.

At `now >= deadline`, remove the waiter from its FIFO even if it is not the head, decrement both counters, set `TIMED_OUT`, record one denial/audit event, and notify. Reload/shutdown cancellation follows the same one-way transition helper. A duplicate wake sees a non-WAITING state and is a no-op. Disconnect detection may clean a waiter early if reliably observed, but the correctness promise is cleanup by deadline or shutdown; an undelivered GRANTED result remains a valid issued permit until completion or lease expiry.

## 5. Unit-cost weighted DRR scheduler

Use integer quanta equal to `gate_weight`. A visit holds `active_bucket` and `remaining_quantum` across event notifications and across a global-token refill. `cursor` is the **last finished** bucket. The ring is sorted by stable `(name, generation)`; on enable/reload its cursor starts immediately before the first active bucket. A visit starts by setting `remaining_quantum=weight[bucket]` exactly once. When the bucket becomes locally ineligible, **discard** its unused quantum and finish its visit; no interrupted-credit carry is retained. An empty FIFO also discards the remainder. This resolves the contradictory retained-deficit wording in v4 and prevents credit accumulation while blocked. A subsequent eligible visit starts with one fresh quantum. Weight fairness is promised only while buckets remain continuously locally eligible.

```python
def schedule_pass(now):  # governor lock held; a new request calls this first
    refill_global_and_local_to(now)
    expire_all_due_waiters(now)       # heap includes non-head deadlines
    deny_queued_hard_blocks(now)      # breaker/daily; terminal once
    no_grant_visits = set()
    grants = visits = 0
    while gate.tokens >= 1 and any_waiters():
        if grants == 64 or visits == 512:
            return READY_TO_CONTINUE  # release lock before the next pass
        if active_bucket is None:
            j = next_nonempty_after(cursor, excluding=no_grant_visits)
            if j is None:
                break                 # a full ring made no progress
            active_bucket = j
            remaining_quantum = weight[j]
        j = active_bucket
        visits += 1
        if not waiters[j] or not locally_eligible(j, now):
            remaining_quantum = 0
            finish_visit(j)           # cursor=j; active_bucket=None
            no_grant_visits.add(j)
            continue
        w = waiters[j][0]
        if now >= w.deadline:
            timeout_once(w)
            continue
        commit_grant_once(w)           # includes one gate debit and journal before publish, §8
        remaining_quantum -= 1
        grants += 1
        no_grant_visits.clear()
        if remaining_quantum == 0 or not waiters[j] or not locally_eligible(j, now):
            remaining_quantum = 0
            finish_visit(j)
    return NO_READY_WORK
```

Implement the entire child/global/permit/journal transition in one locked transaction-like path. If append fails, do not publish a grant; fail closed and exit 3. The numeric limits bound one lock hold; if `READY_TO_CONTINUE`, release the lock and schedule the next pass without waiting for a timed event. A redundant notification never adds a quantum to an already active visit. A full-ring no-progress result waits for a **future** state-changing event. At most 256 waiters under defaults and 100 weight units per visit bound queue and visit state.

For two continuously backlogged eligible buckets A/B with weights 3/1, the first eight scheduled grants are `AAABAAAB` even with `burst=1` and one replenished token per wake. Equal weights alternate. A new direct caller enters after a pass; it cannot take a token claimed by older eligible waiters. The 64-grant pass limit makes `queued_ahead` reachable if unserved eligible work and a global token remain; a same-bucket FIFO also makes it reachable independently. For burst 1, the older waiter consumes the only token and the newcomer receives `global_rate_exhausted`, which corrects the impossible v4 R09 expectation.

## 6. Condition wake protocol and useful future events

Use one `threading.Condition` attached to the governor lock. The scheduler computes a predicate and wake deadline **while holding that lock**, then `cond.wait(timeout)` atomically releases it. Every producer that changes eligibility or queues (new waiter, complete, reaper, reload, shutdown, timer advance in tests) updates state under the same lock and calls `notify_all`. Waiters may also use their own timed condition wait; both paths call the same terminal-state helper.

Only schedule a **strictly future, useful** timed event: global refill if tokens are below one and an otherwise eligible queued request needs it; local refill if that is the limiting resource; finite breaker reopening; next daily reset; earliest permit lease expiry; and the earliest deadline among **all** WAITING records. Full slots also wake on `complete`; a permanent breaker has no timer until reset. If the global gate is full while all queues are locally blocked, do **not** schedule a zero-delay global refill. If there is no useful time, wait without a timeout. A ready continuation from §5 skips the timed wait after releasing and reacquiring the lock. Recompute after every wake; spurious notifications are harmless.

Correctness tests use FakeClock and explicit scheduler steps. A separate, repeatable local performance benchmark may target p99 grant dispatch latency ≤50 ms after credit becomes available; publish its host/load assumptions. That target does not replace the deterministic deadline tests and does not promise 50 ms under disk failure or unbounded host scheduling pauses.

## 7. Bounded UDS server admission

The current thread-per-accepted-connection `ThreadingUnixStreamServer` cannot enforce the v4 resource promise if a worker waits for the first newline. Replace its intake with a bounded nonblocking selector for both existing sockets. The selector admits at most `max_connections` accepted FDs, accumulates at most `max_request_bytes` for one frame per connection, applies `line_read_timeout_s`, parses the method, and only **then** allocates a bounded RPC worker. Preserve at most one in-flight RPC per connection; pause reads until its bounded response is written, then parse another frame. Nonblocking response writes have the configured `max_response_bytes` cap and a five-second write deadline. Never call `sendall` on the acceptor thread to a peer that might stop reading. An accept-cap overflow is best-effort `server_overloaded` followed by close; a peer that cannot receive it observes a transport failure.

For an enabled gate, partition `max_workers` into an acquire pool of at least `max_waiters_total + 8`, a pool of 8 for `complete`, and a pool of 8 for remaining data/admin methods. Spare workers may be shared **only after** these reserved minima remain available. The selector is not counted as a worker. At defaults, 256 pending acquires plus eight spare acquires can make the 257th parsed request reach the governor and receive `queue_full`; eight `complete` calls can still be dispatched. At most 300 idle/half-line connections occupy parser FDs and buffers, not handler threads. With the accepted-FD cap fully occupied, completion progress is **not** guaranteed; the client receives documented overload/backpressure and retries `complete` safely by permit ID because completion is idempotent. This bounded guarantee is conditional on admission capacity, and tests must say so.

Acquire transport errors remain outcome-unknown even when the server probably rejected the connection. The client **does not automatically retry acquire**. Its public error type should distinguish `EgressAcquireUncertain` from a parsed `EgressRetryAfter`; a caller without a permit must not send HTTP. Existing `complete` retries use the same permit ID and preserve exactly-once settlement.

## 8. Journal, epoch, replay, and durability

The state store is mandatory when the gate is enabled. Use a full 64-character SHA-256 of canonical, normalized **effective** policy JSON (sorted keys, fixed number representation), rather than the legacy eight-character raw-file prefix, for epoch transitions. Preserve the legacy hash separately if existing audit clients depend on it. The journal remains ordered, single-writer JSONL. An enabled cold start writes `GEP(epoch=1, action=enable)` and fsyncs it **before either socket serves**. Every enable, reload, and disable increments the persisted epoch; a restart with an unchanged policy only restores the epoch and emits `gate_restored`, without another GEP.

**New GEP record:** `s,t="G",w,epoch,action,policy_sha256,effective_policy,gate={rate_per_min,burst,post_tokens}`; for disable, `gate=null`. `effective_policy` contains all bucket/domain settings needed to reconstruct both active and retired generations. The transition includes the post-clamp gate balance. Enabling from disabled starts at the new full burst; reloading an enabled gate first refills with the old rate to the transition instant, then clamps to the new burst. Disabling removes the gate after the durable transition and cancels its waiters. The event's `w` is descriptive; no historical refill is recomputed at a later policy rate.

Every new EV_ACQ includes `epoch` and the **post-grant** global balance `gw.tokens` for a gated grant; old pre-gate EV_ACQ remains readable during migration. Persist token values as a decimal with at least 12 fractional digits or a fixed-point integer, and test arithmetic at the maximum rate. Store no rounded-to-microsecond refill reference with a blanket `1e-6` token error claim: at 600,000/minute a half-microsecond reference error alone can be 0.005 tokens. Regular EV_ACQ retains the existing flush durability level (survives SIGKILL in the specified environment); GEP is fsynced. The guarantee excludes power loss until its fsync policy is separately implemented and tested.

**Conservative restart rule:** Replay GEP and EV_ACQ in sequence, reconstruct the last committed global balance, clamp it to the last gate burst, and set the monotonic refill base to **startup time**. Do not refill the gate for daemon downtime or from a wall-clock leap. This may temporarily underutilize available capacity after restart; it never invents credit based on an uncertain wall clock. Runtime refill uses monotonic time. The child-bucket replay contract remains as in H0-02 unless separately migrated. A complete GEP is **applied**, even if the process crashed before mutating in-memory state. Comparing a hash alone is insufficient.

**Unambiguous transition boundary:** Before appending GEP, write a small transition-intent file atomically (`write new → fsync file → replace → fsync parent directory`) with target epoch/hash. Append and fsync GEP; only then apply its in-memory effects and permit new-epoch results. Remove and directory-fsync the intent after the effects are installed. On boot: matching intent plus complete fsynced GEP is replayed and the intent is cleared; an intent without that complete matching event, corrupt intent, or ambiguous partial GEP refuses service with exit 3 pending operator repair. A normal torn high-frequency tail can retain the existing H0-02 recovery rule **only when no transition intent is pending**. Never silently drop a partial GEP as an ordinary tail. A failed journal write places the process in fail-closed mode; no handler publishes a new permit after the error.

**Startup cases:**

| Disk/policy state | Required action before serving |
| --- | --- |
| New state directory, gate enabled | Validate; write initial intent and GEP epoch 1; initialize full burst; start sockets. |
| Complete snapshot/journal, file hash matches recorded policy | Replay all events, reconstruct retired generations and global balance, rebase to startup monotonic time, serve. |
| File hash differs, no pending intent | Load the recorded effective policy for replay, then execute one staged reload to the current validated file before serving. |
| Complete GEP, crash before live application | Replay GEP and all later events; apply the new effective policy exactly once; clear matching intent. |
| Partial/ambiguous GEP or malformed epoch sequence | Exit 3; preserve files for diagnosis; never start sockets. |
| Disabled gate after earlier epochs | Keep last epoch/denied counters; later enable creates a new epoch and a fresh burst. |

Snapshot schema `l0.2` includes full effective policy, all active and retired bucket generations, current gate state/epoch, permit-to-generation lookup, closed-record retention metadata, and applied journal sequence. Implement an offline, locked migration from existing `l0.1` state: preserve all outstanding permits/closed records, validate the then-active policy, write an `l0.2` snapshot atomically, then allow the first GEP. Never interpret an old snapshot under a newly edited policy and silently drop absent buckets. Test migration from real old-format fixtures, including an outstanding permit. Snapshot/journal compaction keeps the usual sequence filter and does not erase the last epoch or retired generations. A rollback to an old binary is allowed only after draining H1 permits and retired records and running a tested reverse conversion that removes GEP/gw and writes an old-format snapshot; otherwise keep the new daemon and revert the gate policy through a new epoch.

## 9. Bucket retirement and reload

Bucket identity is `(name, generation)`. Policy removal marks its current generation `retired`, rejects new acquire for that name while absent, and cancels its WAITING records as `bucket_removed`. It retains old permits, lease/reaper state, closed records, and the effective breaker configuration needed to settle an old result. `complete(permit_id)` resolves a persisted permit-to-generation index and settles the old generation even if a later policy reintroduces the same name; the new name receives a new generation. `state(bucket=name)` describes the current active generation; an administrator can see retired generations through `state()` metadata without accepting new acquisitions on them.

At lease expiry, move the permit into an unsettled closed record. Keep closed records until the **earlier** of 24 hours after expiry/settlement and eviction by the 2,000-record-per-generation bound. A retained record accepts late `complete` and makes duplicate completion idempotent. Once evicted, late completion may return `DATA_MISMATCH/unknown_permit`; retrying the same ID never settles a second time. Do not purge a retired generation until it has no live permits, no retained closed records, and a covering snapshot has been fsynced and its journal prefix safely compacted. Define a maximum of 1024 retained retired generations; a reload that would exceed it fails validation without changing the live policy. A daemon that reaches this limit remains serving under the old policy and emits a policy-reload-failed audit event.

For a valid reload: parse and validate outside the governor lock; build proposed bucket/generation changes with no live side effects; lock; refill old balances to the transition time; derive the complete GEP record including clamped new balance; persist intent and GEP; apply new policy, retire/create generations, cancel only waiters whose bucket disappeared or gate was disabled, reset cursor/active visit/quanta, notify; then remove intent. Waiters for surviving buckets keep their FIFO position and original deadline. If a surviving bucket's new daily/breaker policy hard-blocks them, return that denial at the next locked pass. A failed validation leaves the old policy running. A failed/ambiguous transition journal stops serving and exits 3. Reload changing `server.*` capacity or requiring more capacity than the existing server was started with is **restart-required**: reject it as a hot reload with `restart_required` audit, because live connection/worker reservations cannot be changed atomically in this proposal.

## 10. Shutdown and operational errors

Graceful shutdown stops accepting new sockets, marks the daemon draining, cancels all WAITING records as `daemon_shutdown`, and lets handlers emit already-decided results. Drain for up to **2 seconds** for response writes, then write a final snapshot and close the store. Report success only if the snapshot and close succeed. If the drain expires, close remaining sockets; their callers may observe transport errors, including an acquire with an unknown grant outcome. The process may then exit with a **nonzero** drain-timeout status; never use `os._exit(0)` to conceal a failed drain or snapshot. A journal error exits 3. A hard kill has no reply guarantee; persisted grants retain their leases and can be settled after restart.

`complete` is idempotent by permit ID while the permit or a closed record is retained. The client can retry it after an unknown transport result; if the record was evicted, `unknown_permit` is possible but no second settlement occurs. `acquire` has **no idempotency key in this H1 scope**. Its client reports `EgressAcquireUncertain` and sends no HTTP request without an observed permit; automatic retry is prohibited. Explicit application retries may consume a second permit and must be documented as such. If the product later requires safe acquire retries, introduce a separate durable request-ID protocol and test it before changing this statement.

Audit event names: retain `acquire_ok`, `acquire_deny`, `complete`, existing breaker events, and existing policy failure events. Add `gate_enabled`, `gate_reloaded`, `gate_disabled`, `gate_restored`, `gate_waiter_cancelled`, `gate_bucket_retired`, `gate_journal_failed`, and `server_overloaded`. Every waiter has one terminal audit event, including timeout/cancellation; no audit read changes the governor watermark. Expose gate epoch, waiting counts, overload counts, and journal health in `gate_state`/`health` without logging secrets or external HTTP payloads.

## 11. Acceptance suite: deterministic and pseudo-random

The following suite is **required work for Hermes Agent**; it is a specification, not a statement that the current repository passes. No test contacts public sites: all HTTP fixtures use `127.0.0.1`. Keep the existing repository suite, the independent 12-case L0 conformance package, and the earlier 14-case H1 **partial** kit as separate gates. Vendor independent conformance sources and their SHA-256 manifest or provide another reproducible, verified acquisition path. Run the new cases only against the implementation after recording their red baseline against the old code where meaningful.

| Group | Required scenario and oracle |
| --- | --- |
| G01 policy/API | Strict types, NaN/infinity, numeric YAML key, unknown keys, cross-field worker/waiter bound, enabled gate with empty state dir; exit 2 and no sockets. `gate_state` both modes and `health.api_version`. |
| G02 token envelope | FakeClock global `burst=1,2,8,240`, min/max rates, random request intervals; every window obeys `B + r × T` for integer grants, child rate/daily/slot separately checked. Include half-open probe: global debit once, local probe exception and at most one extra slot. |
| G03 weighted fairness | A/B weights 3/1 always backlogged, local eligibility held true and initial sorted cursor before A: first eight grants `AAABAAAB` for gate bursts 1/2/8; equal weights alternate; longer pre-depletion windows converge to 3/1 within a stated ±5% measurement tolerance. Redundant notifications do not change the sequence. |
| G04 local block and no-spin | Weight-3 A grants once, becomes slot-blocked with unused quantum; 100 spurious notifications do not accumulate credit. All buckets blocked while gate is full: no zero-timeout condition spin; concurrent health/complete remain responsive. Daily and protected breaker variants. |
| G05 deadlines/FIFO | W1 deadline 10 seconds, W2 behind it deadline 0.1 seconds: W2 times out at its own time; W1 remains. Grant never occurs at its deadline. Repeated notify, timeout, cancel, and reaper races yield exactly one terminal result and correct counts. |
| G06 priority/reasons | Burst 1: queued head consumes token and newcomer receives `global_rate_exhausted`. Burst 128 with more than 64 queued grants: bounded pass yields with eligible work and credit, newcomer receives `queued_ahead`. Same-bucket FIFO, positive-timeout queue full, local rate and no-slot precedence each checked over real RPC and client mapping. |
| G07 resource bounds | 300 idle/half-line sockets on both UDS endpoints use at most `max_connections` FDs and configured worker threads; a `complete` progresses while the parser has headroom. Fill 256 WAITING across at least eight buckets and verify the 257th parsed acquire receives `queue_full` through a spare worker. Verify best-effort pre-parse overload and five-second line timeout. |
| G08 replay/epoch | Fresh enable, reload smaller burst, disable, re-enable, identical-policy restart, changed-file restart, GEP complete-before-apply crash, EV_ACQ after GEP; assert epoch monotonicity and conservative startup balance. Inject SIGKILL at each transition boundary and after grant-before-response. |
| G09 journal faults | Fail intent write/fsync/rename, GEP write before/during/after newline, GEP fsync, intent cleanup, EV_ACQ append, snapshot/compaction; assert no serving under an unknown epoch, partial GEP refusal, and correct nonzero exit. Normal high-frequency partial tail follows its separately documented rule. |
| G10 retired buckets | Grant A, remove A, compact, SIGKILL, restart, complete old permit once, expire and late-complete, re-add A as new generation, test duplicate and 24-hour retention expiry. A new acquire only reaches the active generation. |
| G11 shutdown/transport | Full waiting queue canceled with parseable `daemon_shutdown` when delivery succeeds; slow reader triggers bounded drain and nonzero status. Disconnect immediately after EV_ACQ commit: client raises outcome-unknown and sends zero HTTP requests. A repeat `complete` with the same permit ID is idempotent. |
| G12 real client | Against localhost fixture only: every HTTP hop receives a permit, redirects re-check domain and bucket, denied/unknown acquire sends no HTTP, `complete` runs for success/error/429, breaker regression cases remain green. |

Add a small independent **model-based randomized suite** (模型式偽隨機測試): use fixed seeds `0x1A05` and `0xD2A7`, emit every chosen action and virtual timestamp on failure, and save a minimized failing trace as a fixture. Generate 2–8 buckets with weights 1–5, gate bursts 1–8, rate and local slot changes, enqueue/timeout/complete, duplicate/spurious notification, and valid/invalid reload; run at least 2,000 actions per seed. Use an oracle independent from production scheduling code: verify conservation, per-bucket FIFO, one terminal result per waiter, deadlines, bounded counters, no grants after fail-closed, and the grant envelope for **all prefix windows**. Compare exact weighted traces only for continuous-eligibility phases; use metamorphic checks that extra notifications and splitting one virtual time advance into two do not alter grant order when no deadline/state transition lies between them. Persist the seed and trace on CI failure. Repeat the smaller real-socket randomized workload with 100–300 requests and fixed seeds to cover actual framing and concurrency; do not assert thread timing order where the OS makes it nondeterministic.

**CI report format:** repository commit SHA, Python/OS, tests collected/passed/failed/skipped for each of (a) repo, (b) independent L0, (c) partial H1 kit, (d) new G01–G12, (e) randomized model/socket runs; both seeds; journal fault-injection cases; SHA-256 manifest verification. Run on Linux/WSL2 and two supported Python versions. A pass of the original 62- or 92-case suite alone is not H1 acceptance.

## 12. File-by-file handoff and release order

| File/surface | Hermes Agent change after adoption |
| --- | --- |
| `docs/SPEC.md` | Publish `l0.2` methods, error classes/reasons, gate/queue limits, probe exception, shutdown uncertainty, and observability. |
| `egressd/policy.py` | Validate all new keys/types and cross-field bounds, canonical effective-policy hash, active/retired generation rules. |
| `egressd/core.py` | Gate debit, bounded unit-cost DRR, FIFO/deadline transitions, reload retirement, idempotent completion, state read-only view. |
| `egressd/statestore.py` | `l0.2` migration, GEP and epoch-aware ACQ, transition-intent protocol, complete replay and snapshot of retired generations, fault handling. |
| `egressd/server.py`, `egressd/__main__.py` | Shared bounded selector admission across sockets, classified worker pools, exact wire errors, mandatory state dir in enabled mode, drain and exit statuses. |
| `egressd_client.py` | `gate_state` helper, new denial/error maps, `EgressAcquireUncertain`, no automatic acquire retry, completion retry by permit ID. |
| `tests/`, `conformance/`, CI | G01–G12 and fixed-seed model/socket workloads, fault injection, old-state migration fixture, manifest, explicit counts. |

Implement in this order: (1) published contract and tests; (2) state migration and GEP replay; (3) governor state machine and scheduler; (4) bounded server and client mappings; (5) fault/restart tests; (6) full regression and staged rollout. Deploy the `l0.2` client first, migrate the daemon state while the old policy is unchanged, then enable the gate with an experimental rate. Preserve a tested snapshot backup and a path to **disable the gate through a new epoch**. Do not claim that an old binary can read H1 journal/snapshots without the explicit conversion and permit-drain procedure in §8.

**Adoption criterion:** Hermes Agent may accept this proposal as a single whole or document a specific deviation with its replacement wire result, persistence invariant, and corresponding test. Until implementation and G01–G12/randomized runs are green, label H1-05 “specification approved, implementation pending.”

## 13. v4 review closure map

| Earlier review concern | Concrete decision in this proposal |
| --- | --- |
| Acquire response lost after grant | Outcome-unknown error; no automatic retry (§§3, 7, 10). |
| GEP crash boundary, cold start, policy mismatch | Complete policy/credit transition record, intent marker, startup matrix, conservative rebase (§8). |
| Enabled gate with `NullStore` | CLI rejects empty state directory (§2). |
| Retained DRR deficit contradicts pseudocode | Discard remainder on local ineligibility, persist active visit otherwise (§5). |
| Full global token plus locally blocked queues spins | Future-only useful event calculation and untimed condition wait (§6). |
| Unreachable original R09 | Keep `queued_ahead` only at the explicitly reachable budget/FIFO boundaries; burst-1 case uses `global_rate_exhausted` (§§3, 5, 11). |
| Thread/FD bound and unreachable 256-waiter cap | Pre-thread selector admission, 280-worker partition, spare acquire capacity, 640 connection default (§§2, 7). |
| Retired permit disappears or name is re-added | Generation identity, snapshot reconstruction, bounded closed-record retention (§§8, 9). |
| Six-decimal refill precision claim | Full-precision balance and no downtime wall-clock refill (§8). |
| Partial GEP silently dropped as journal tail | Durable intent and fail-closed replay distinction (§8). |
| Missing `gate_state`/overload wire mapping | Exact data-socket method, results, client classes (§3). |
| Validation/shutdown/CI gaps | Strict cross-field bounds, nonzero failed-drain exit, G01–G12 and fixed-seed randomized gates (§§2, 10, 11). |
