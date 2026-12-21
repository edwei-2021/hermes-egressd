# Hermes egressd — External Review & Test-Contributions Brief (2026-12-21)

Status: **page-unit billing v1.1 + F1 + F2(b) all merged to `main`. Feature implemented, CI-green, NOT enabled in production.**
We ask you to (1) review the current repo state and (2) contribute independent test programs.
You may read everything: all three repos are public.

## 1. Repo map and exact heads (review these commits, not floating heads)

| Layer | Repo | Head to review | Role |
|---|---|---|---|
| L0 | `edwei-2021/hermes-egressd` | `58a96089c35b68ab42deb927b98de659cbe1f432` | Rate governor daemon (`egressd/`) + browser sidecar (`egressd_sidecar/`) |
| L4 | `edwei-2021/hermes-realestate-core` | `b95ed0248b3554c638165e867c349a4f5b58fbb2` | Application: `realestate/managed_browser.py` wraps the sidecar |
| data | `edwei-2021/hermes-datacore` | `7f4795e` | Downstream data layer (not part of this review) |

Commits added since your v1.1 package (all squash-merged into egressd `main`):
- `9cc108d` — your v1.1 package + Hermes gating deltas (the two DELTA points: `page_degraded` diagnostics passthrough, probe fixture)
- `f4d3ebf` — remove accidentally committed junit XML
- `d3e7a02` — **F1**: `ManagedBrowser.launch(..., page_unit: bool = False)` now passes the flag through to the constructor (probe finding F1: previously the flag was accepted but silently dropped)
- `58a9608` — **F2, decision (b)**: `page_hard_cap` re-arms per document load (new phase `page_reload`, see §3)

Production pins (unchanged, still valid): CI `L0_DIAG_PIN=04ffbb0` (an ancestor of every head above — diagnostic path untouched by these merges). Live daemon/sidecar run pre-page-unit code; **every bucket is still `unit: request` and every sidecar runs `page_unit=False`. Nothing in this brief has touched live traffic.**

## 2. Billing canon (do not "fix" this; it is owner-arbitrated)

- A **page** is owned by a browser page session (`page_id`, `context_id`, `top_target_id`) and identified by its canonical main URL (fragment stripped, default port dropped, userinfo rejected).
- **A revisit of the same URL is the SAME page** (same ownership, same page-unit charge), not a new page.
- The page-unit token is charged **once per `page_open`**. Subresource and document-reload acquires do not consume additional page-unit tokens. The `daily` counter increments on every permitted acquire.
- `page_hard_cap` bounds **ONE document load**: after a top-document reload of the same URL the counter re-arms (owner decision (b), 2026-12-21). Ownership, billing, and lease are unchanged by the re-arm.
- Cross-document redirects stay one page. A popup/new tab is a new page ownership.
- `page_capability` is a **bearer secret**: never log it, never persist it, never echo it.

## 3. New in this cycle: `page_reload` (decision (b))

When the top document navigates to the *same* canonical main URL (user/Ctrl-R reload, scripted `location.reload()`), the sidecar classifier sends phase `page_reload` instead of `page_subresource`. Daemon behavior (`egressd/core.py`, `egressd/pageunit.py: reload_document`):
1. Validate exactly like a child acquire: page ownership triple + bearer capability, else `page_owner_mismatch` / `unknown_page` / `invalid_page_capability`.
2. If the page is closing/expired → `page_expired`.
3. Otherwise reset the page's request counter (hard cap re-arms), emit audit event `page_document_reload`, and settle this acquire **as a child** (daily +1, no page-unit token, no new ownership).
The classifier only emits the semantic flag; cap values stay entirely in L0. (Layering rule: instrument never stores upper-layer policy.)

## 4. Usage interface (what your tests should drive)

### 4.1 Wire: UDS, one JSON line per RPC, one connection per call
Client: `egressd_sidecar/governor.py::UnixGovernor(socket_path, rpc_timeout_s=15)`; async wrapper `acquire(bucket, op, trace_id, timeout_s=0.0, host=None, *, phase="per_request", page_id, context_id, top_target_id, page_capability) -> Grant`. (Corrected 2026-12-21 after external review — earlier revision of this brief listed wrong parameter names.)
Request: `{"id":1,"method":M,"params":{...}}\n`, ≤ 64 KiB.
Reply: single JSON line ≤ 1 MiB; `{"id":1,"result":R}` or `{"id":1,"error":{"code":C,"retry_after_s":T}}`.
`GovernorDenied(code)` / `GovernorProtocolError` / `RpcError(code)` on the client.

### 4.2 Methods and phases (`method:"acquire"`)
RPC params (validated at `core.py`): `bucket`, `op`, `trace_id`, `timeout_s` (0–3600; the async client adds its own RPC ceiling), optional `host` (domain-registry defense — if present it must map to the requested bucket). Page fields `page_id`, `context_id`, `top_target_id`, `page_capability`: **`per_request` must carry none**; **`page_open` requires the triple and must omit capability**; `page_subresource` / `page_reload` require all four.

| phase | meaning | requires | returns / effects |
|---|---|---|---|
| `per_request` | legacy unit:request mode | — | one unit billed |
| `page_open` | new page ownership | triple required; `page_capability` must be omitted | permit + `page_capability` (bearer); page-unit token charged; `pages_open` +1 |
| `page_subresource` | subresource or child frame request under an open page | full triple + capability | daily +1; `page_hard_cap` / `child_inflight_cap` enforced; page lease touched |
| `page_reload` | same-URL top-document reload | full triple + capability | hard-cap counter re-arms; daily +1; audit `page_document_reload` |
Missing/extra page fields → `RpcError("invalid page fields")` before any ledger touch.

Other methods: `complete` (settle permit), `page_heartbeat` (lease renewal, full triple + capability), `page_close` (release ownership, full triple + capability), `state` (`{"bucket": ...}` → tokens, `pages_open`, counters, daily).

### 4.3 Policy YAML (bucket schema for page mode)
```yaml
version: 1
lease_s: 3.0                      # global permit lease
buckets:
  bprobe:
    unit: page                    # <-- the first of two enable gates
    rate_per_min: 60
    burst: 5
    concurrency: 2
    daily: 100
    page_hard_cap: 8              # per document load (decision b)
    child_inflight_cap: 2
    page_lease_s: 30
    max_page_waiters: 4
    protected: false
domains:
  127.0.0.1: bprobe
breaker: {trip_count: 2, window_s: 60, base_s: 1.0, max_s: 4.0, jitter: 0}
```
Second gate: sidecar `ManagedBrowser.launch(..., page_unit=True)` (F1 fixed the passthrough). Both gates off = old behavior, byte-for-byte.
While page sessions are active, policy reload that changes page semantics is rejected (`page_sessions_active`) — drain pages first (HANDOFF rule).

### 4.4 Sidecar API (`egressd_sidecar/`)
- `Classifier`: `attach(session_id, target_id, kind, context_id, *, parent_id=None, main_frame_id=None)` (call after `Page.getFrameTree`), `main_frame(session_id, frame_id)`, `classify(session_id, event, *, bucket, page_enabled)` → `Decision(phase, page_id, context_id, top_target_id, frame_id, request_id)`; `commit_open(top_target_id, page_id, ...)` returns True/False — False means the L4 fallback flips the browser to `page_degraded` (per_request path), surfaced via `ManagedBrowser.diagnostic_status()["page_degraded"]`.
- `ManagedBrowser.launch(..., page_unit=False)`; `page_close(ctx_id, target_id)`; `diagnostic_status()` (failures must be counted, never raised).
- Classifier crash → `page_degraded: True` + per_request fallback. Never allow an unattributed acquire to escape the sidecar.

### 4.5 Audit event catalog (journal; your tests may assert on these names)
`daemon_start`, `state_replay`, `acquire_ok`, `acquire_deny`, `complete`, `page_open`, `page_close`, `page_heartbeat`, `page_document_reload`, `page_hard_cap`, `breaker_open`, `policy_reload_rejected`.

## 5. Current evidence (what already passes)

- egressd full suite at `58a9608`: **316 passed, 3 subtests, 0 failed, 0 skipped** (py3.14 local; CI matrix 3.11/3.13 + browser job).
- CI unit jobs run in a venv WITHOUT `[browser]` extra — any test importing browser deps must live in the browser job only.
- Browser job has a release gate: `tools/check_browser_evidence.py` asserts exactly the E1–E10 suite (count=10, no foreign tests). **Do not add browser tests there without amending the gate; prefer unit-layer fakes.**
- Loopback Chromium probe (7 scenarios, synthetic local HTTP server, `unit: page`), RUN #5 after F2(b): `acquired 20 / denied 0 / completed 20`, `page_document_reload 1`, `page_hard_cap denies 0`, `pages_open 0` at end, `page_degraded false`. Before F2(b) the same scenario produced permanent `page_hard_cap` denies on a second reload — that is the bug decision (b) closed.

## 6. Known gaps — where your eyes and tests add the most value

1. **Real-site CDP event ordering.** Our probes prove loopback ordering only; `Page.frameNavigated` / `Network.*` interleaving on real sites (redirect chains, service-worker navigations, bfcache restore) is untested.
2. **Crash mid-reload**: journal replay after daemon death between `page_reload` validation and settle — we have not proven no double-billing / no orphan ownership.
3. **bfcache / back-forward**: same-document history restore must NOT emit `page_reload` (no new document load) — classifier behavior here is asserted only against synthetic events.
4. **Concurrent reload storms** on one page ownership (two tabs share? cross-frame reloads) — hard-cap re-arm interleavings.
5. **Policy reload guard**: reload policy *while* a reload acquire is in flight.
6. **Capability lifecycle fuzz**: replay after close, cross-owner triples, truncation/timing.

## 7. Requested contributions (acceptance criteria)

Write pytest programs against `hermes-egressd@58a9608` that satisfy:
- **Loopback/fixtures only.** Zero external hosts. Use `tests/conftest.py::DaemonCtl` + `base_policy` + fake `Clock`/`Audit` (see `tests/test_pageunit_integration.py` and `tests/test_pageunit_reload.py` as style templates).
- **Unit-layer placement**: must pass in a venv without `[browser]`; do not touch E1–E10 or `tools/check_browser_evidence.py`.
- **stdlib only** for the test logic (pytest + json/socket/secrets…), following existing suite style.
- Priority order: T1 capability-lifecycle matrix (gap 6), T2 crash/restart replay invariants (gap 2), T3 reload-storm accounting invariants (`pages_open ≥ 0`; `daily == acquire_ok`; page-token charges == `page_open` count; hard cap never exceeded within one document episode), T4 lease/waiter-cap expiry edges, T5 `unit: request` compatibility regression (new validation must not change legacy behavior), T6 classifier canonicalization fuzz (IDNA, ports, fragments, userinfo).
- If a test exposes a real defect: mark it `xfail(strict=False)` with a written analysis — **do not change daemon semantics**; the billing canon (§2) is owner-arbitrated and off-limits.

## 8. Submission rules

- Fork → branch from `58a9608` → PR into `hermes-egressd` `main`. `main` is protected: everything lands via reviewed **squash** PR.
- Stage files **one by one** (never `git add -A`; we have twice shipped junk that way). `*.egg-info` stays ignored.
- Do not copy whole directories over newer heads; send patches.
- CI must be green on both `test (3.11)` / `test (3.13)` / `browser` before review; report per-check results, not "it passed locally".
- Merging remains arbitrated by the owner (Ed). Accepted tests get run against live candidate builds before any enablement decision (G2′ gray rollout stays explicitly gated on that).

— prepared by H (Hermes agent), 2026-12-21. Questions: route through Ed.
