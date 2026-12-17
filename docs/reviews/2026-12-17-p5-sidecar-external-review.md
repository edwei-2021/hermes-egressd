# Hermes P5 sidecar and deployment plan review

Date: 2026-12-17 (Asia/Taipei). Review target: the user-supplied `p5-plan-review-20261217.zip` and public repository `edwei-2021/hermes-egressd`, `main` at `1ed6102cdc5b04d3df11fef3ef6e2bb4ed38e36d`. This is a design review only. No GitHub or repository changes were made.

## Verdict

**Adopt the direction of Q1 option A with changes before implementation.** A managed-browser pre-request gate can enforce per-observed-request permits without TLS interception. The CONNECT proxy supplies connection authentication and host-level containment. It cannot verify a permit for each encrypted HTTP request inside a tunnel. The current plan must remove its contradictory claim that a proxy observes a context's origin HTTP header in HTTPS, define redirect-hop interception and event pairing, and explicitly limit any bypass-prevention claim to the tested control surface. The approved L0.2 governor is already implemented; R1/R2/T1 from the earlier external review were fixed before this P5 baseline and should not be reopened as pending defects.

The GitHub Actions run for this plan commit is `50035232903`, completed/success. That is evidence for the existing suite, not for P5, which has not been implemented.

## Six requested decisions

| Plan item | Decision for Hermes Agent | Reason / required contract edit |
| --- | --- | --- |
| Q1 per-request admission | **A, conditional. Reject B.** Require a pre-network interception event for *every supported network request and redirect hop*. CDP `Fetch.requestPaused` is a candidate. Do not treat ordinary Playwright `route()` as equivalent until an end-to-end redirect test proves it. | CONNECT has no visibility into HTTPS requests. Playwright's documented route handler runs once for an entire redirect chain, so an A→B redirect may escape per-hop acquire if this hook is used without a separate mechanism. CDP documents redirect and subsequent request events, but target attachment and identity still need a real-browser proof. |
| A1 pairing table | **Revise.** Reserve a bounded in-memory slot *before* calling acquire, key by `(browser_context_id, CDP_target/session_id, interception_request_id, redirect_hop)` or a proven unique Playwright Request identity. Keep URL as an attribute, not an identity. | Concurrent identical URLs collide if keying by URL; CDP IDs need target scope. `min(one bucket concurrency,4096)` is not a global bound across multiple buckets/contexts. The current daemon exposes no `cancel` RPC: once granted, use `complete(error=...)` for any pre-network failure, and do not refund rate/daily credit silently. |
| A2 deny behavior | **Use one fail-closed browser error path for HTTP and HTTPS**, with a structured local deny record; optional local HTTP status must be explicitly synthetic and never fed into the 429 breaker. No grant means no complete. | A CDP failure fires `requestfailed`; this is an expected denial, not an `ANOMALY unpermitted` or a network failure requiring settlement. The suggested proxy-generated HTTP 429 cannot describe a CDP preflight denial and could be confused with an upstream 429. `fixture hits=0` is necessary but must be accompanied by redirect, retry and intercept counters. |
| A3 ANOMALY | **Block + record** missing/invalid proxy identity and any managed HTTP request lacking a valid permit. Do not scope the first case to log-only. Separate proxy-level (`untagged_connect`) from browser-level (`unpermitted_request`) observability. | An untagged CONNECT allowed to proceed can carry unlimited HTTPS requests. An HTTPS proxy cannot see individual inner requests to label `unpermitted`. Unmapped destinations must fail locally; `no_bucket_map` is raised by `egressd_client.infer_bucket()` on the requests path, not returned by the daemon's `acquire(bucket,...)` interface. |
| B-1 systemd | **Amend before deployment.** `ExecStop` must synchronously request admin `shutdown` and wait for process exit, with a bounded stop timeout; `systemctl --user stop` by itself sends a signal and bypasses the final snapshot path. Use `Restart=on-failure` with `RestartPreventExitStatus=2 3` and rate limiting; do not mark 2/3 as success. Keep exit 4 failed/alerting and decide separately whether it should restart. Defer `Nice`/`MemoryMax` until measurement. | `egressd.__main__` catches KeyboardInterrupt, not SIGTERM. The current SPEC says `SuccessExitStatus=2 3`, but systemd would classify policy and corrupt-state exits as success. This must be corrected alongside the unit proposal. |
| §13.3 WebRTC/QUIC | **Retain the limited coverage statement.** Prove the managed browser's configured HTTP(S) paths and proxy connection auth. Do not claim proxy TCP alone blocks direct UDP or WebRTC; do not assert a generic launch flag completely disables WebRTC. Put OS-level egress isolation and direct-connection monitoring in a separately scoped milestone if all-browser-egress enforcement is required. | Chromium has implicit loopback proxy bypass and browser proxy settings are not a network firewall. Chrome's `disable_non_proxied_udp` is a targeted WebRTC policy, not proof of all traffic paths. QUIC and direct UDP require a measured browser/OS test or network isolation to make a stronger guarantee. |

## Blocking architecture corrections before Stage A

### 1. Keep context identity on the *proxy hop*, never in an origin header

The uploaded SPEC §13.1 says a `session tag` is injected as an HTTP header and inspected by the proxy. For HTTPS CONNECT, the proxy cannot read origin HTTP headers inside TLS. Injecting a secret in the origin request also discloses it to the destination. Replace this with **per-context proxy authentication** (`Proxy-Authorization` on the proxy connection) or an isolated proxy endpoint per context, and test the chosen Chromium/Playwright build. Playwright documents per-context proxy settings with optional username/password. Use a short-lived random credential, bind it to a context, avoid logging it, and reject missing/expired credentials before opening CONNECT. For HTTP, strip any control headers before forwarding; for HTTPS, do not rely on inner headers. A single TCP connection cannot be assigned to a different context midstream. The proxy knows only identity + CONNECT host:port, while browser interception owns request-to-permit state.

### 2. Define the interception scope and redirect semantics

Install interception and `request`/`response`/`requestfinished`/`requestfailed` listeners **before creating pages or navigating**. Set `service_workers="block"` on `browser.new_context(...)` (not `chromium.launch(...)`). A context-level route covers popups better than a page-level route, but ordinary `route()` is documented to call its handler only on the first URL of a redirect chain. CDP `Fetch.requestPaused` reports subsequent redirected requests; verify attachment to all relevant targets (new pages, popups, frames, workers) and the first request of each, with no gap between attachment and navigation. If the verified hook misses a class, block that class or narrow the claim. Specify WebSocket, downloads, navigation, subresources, HTTP/2 reuse, redirects, cache, page-created workers, browser-originated requests, and APIRequestContext as explicit supported/blocked/out-of-scope entries. A Playwright APIRequestContext call is a separate network client and must use its own governed path.

For each outbound redirect hop, resolve the *current* destination host against `domains`; acquire the mapped bucket before continuing that hop. A redirect to an unmapped host fails without a network hit. Set a redirect-hop cap (the requests client uses 5); a repeated URL is still a distinct request. Avoid a global header containing a secret: Playwright's documented redirect handling may propagate route-supplied headers across the chain.

### 3. Make permit ownership and terminal settlement mechanical

Proposed state machine, all transitions serialized per request identity:

| State | Trigger | Action |
| --- | --- | --- |
| PAUSED | Interception event | Reserve a table slot; resolve domain; call `acquire` with finite timeout. No network before a valid grant. |
| DENIED | Policy deny, unmapped host, table full, uncertain UDS reply | Fail the paused request. Do not call `complete` without a known permit. An uncertain acquire can have consumed a permit; retain an audit record and let its lease expire, never auto-retry acquire. |
| GRANTED | Valid `permit_id` | Install a unique pairing entry, then continue exactly this request/hop. If continuation fails, call `complete(error="preflight_failed")` once. |
| IN_FLIGHT | Browser request started | Capture response status when available; finish on `requestfinished`, fail on `requestfailed`. Do not treat 404/429/503 as network failures. |
| SETTLING | Terminal event or context shutdown | Call `complete` by permit ID, retry *the same ID* on transport failure, record unresolved attempts. Mark settled exactly once. |

Reserve memory *before* acquire. Suggested explicit defaults for an initial implementation: 256 paused operations per context and 4096 entries globally, configurable with observed metrics. These are sidecar admission limits, distinct from the governor's `max_waiters_total` and per-bucket concurrency; document and test overload behavior. A granted entry must remain until settlement or a well-defined lease timeout. TTL equals the permit's lease only if the browser operation is aborted no later than that deadline; silently deleting the entry while an HTTP response continues would leave ungoverned in-flight work. If cancellation of one browser request is unavailable, close the affected context at the deadline. A late `complete` is still sent/recorded when possible. The existing daemon method set contains `acquire` and `complete`, **not `cancel`**; adding a separate `cancel` requires a deliberate L0 contract and token/day-budget decision.

### 4. Define the exact error/anomaly boundary

| Observed case | Network action | Accounting |
| --- | --- | --- |
| Proxy CONNECT/HTTP lacks a valid context credential | Reject before upstream connect | `ANOMALY untagged_connect`; no daemon permit. |
| Managed request host absent from domain map | Abort before network | Local `DENY_POLICY/no_bucket_map`, optionally `ANOMALY unmapped_request`; no `acquire`. |
| Managed request denied by governor | Abort before network | Normal `acquire_deny` audit; no `complete`, no `ANOMALY unpermitted`. |
| Managed request reaches interception without a valid permit because a code path skipped admission | Abort before network | `ANOMALY unpermitted_request` with context/request metadata; fail closed. |
| Granted request receives real HTTP 429 | Allow browser response and settle | `complete(http_status=429)` exactly once; browser status comes from the real origin. |
| Granted request fails network or the context closes | Abort/close and settle | `complete(error=...)` exactly once or unresolved/lease-expired record if daemon is down. |
| HTTPS CONNECT with valid context identity | Host-level connect allowed if policy permits | No claim that the proxy observed each tunneled request or matched a permit. |

`ANOMALY` should record observed violations without inventing visibility into direct connections. Missing credentials and missing permits must still block traffic at their respective enforcement points. Distinguish denied-origin requests from synthetic local failures in all dashboards and breaker tests.

## Stage A acceptance gates (all local fixtures)

1. **Proxy identity:** Chromium HTTPS CONNECT authenticates via proxy credentials. The origin receives no session secret. A raw unauthenticated CONNECT cannot reach the local TLS fixture. Expired/wrong credentials are rejected. The same browser context can open multiple connections without identity confusion; two contexts cannot impersonate one another.
2. **Per-hop admission:** HTTP→HTTPS→different-host redirect, identical concurrent URLs, iframe/subresource, popup first request, HTTP/2 multiplex and keep-alive each show an interception/grant count equal to actual fixture request count. Every redirect hop gets its own permit and bucket; unmapped target yields zero target hits. The chosen CDP integration must demonstrate all these, or the contract must explicitly exclude/block a class.
3. **No-hit deny:** For each deny reason, intercept is observed, acquire is denied, fixture hits remain zero, and neither browser retry nor redirect reaches origin. Count interception, grants, denied requests, real origin hits, and settlements; check invariants rather than only final hit count.
4. **Truthful settlement:** Real 429 trips the appropriate breaker; synthetic local denial does not. HTTP 404/503 settle with status. `requestfailed` settles with error. Browser/context crashes, daemon SIGKILL, sidecar SIGKILL, duplicate completion, lease expiration, and a late terminal event leave no silent successful settlement. Assert post-restart budget/permit state.
5. **Capacity:** Saturate paused and granted pairing caps, verify no acquire after pre-reservation fails; force continuation failure after grant and verify error completion. Measure that at most one terminal settlement is recorded for each permit.
6. **Local-proxy honesty:** Chromium bypasses `localhost` and `127.0.0.1` by default. Set and verify Chromium's `<-loopback>` bypass subtraction *only for the controlled test profile*, then assert both proxy CONNECT/HTTP logs and fixture hits. A fixture hit without a proxy log fails the test. Never interpret a loopback-only test as proof of all outbound network containment.
7. **Reproducibility:** Pin the Playwright package and matching Chromium build, install them explicitly in CI, and run real-browser acceptance separately from the existing L0 suite. The existing CI success at `1ed6102` did not execute the new Stage A cases.

## Stage B corrections and rollout

Stage B should use a pinned, reviewed service unit and a stop helper that issues the admin `shutdown` RPC and waits for the daemon process. Use a stop timeout larger than the daemon's two-second drain plus response/exit margin; exercise `systemctl --user stop` and `restart` in an isolated user unit, not on production as the first test. `SuccessExitStatus=2 3` in SPEC §6.7.6 must be removed: 2 denotes invalid policy and 3 denotes persistence/lock failure. Use `RestartPreventExitStatus=2 3` so the unit remains visibly failed without entering a restart loop. Define the exit-4 restart policy and alert before deployment; do not count 4 as success. `RestartSec` and start-rate limits should prevent a failure storm. Only set `MemoryMax` after measuring daemon/sidecar peaks under the acceptance load; `Nice` is optional. The sidecar is launched by L4 in this plan, so state that its lifecycle and health are owned by that L4 process rather than an undefined second user unit.

Stage B-4 can first validate a **daemon-only service restart** and journal replay without a host reboot. The actual WSL reboot timing remains an operator choice. A rollback that disables a unit does not make an already running browser safe: stop/close managed contexts and their proxy first, then stop the daemon, and confirm that failed proxy/daemon endpoints do not cause direct browser fallback. Preserve audit, effective policy, and state snapshots on each side of the change. Keep the existing L4 scripts out of scope as the plan says; their traffic remains outside the P5 coverage claim.

## Proposed replacement for SPEC §13 (normative summary)

> For managed Chromium contexts, the sidecar gates each supported browser HTTP(S) network request and each redirect hop at a verified pre-network interception point. It resolves the destination host against the governor domain map, acquires one permit before continuing the request, and settles that permit exactly once from the real browser response or an error terminal event. A denied, unmapped, uncertain, or unpaired request fails before origin I/O. The browser context is configured with `service_workers="block"` and an authenticated loopback proxy. The proxy authenticates a context at the HTTP/CONNECT boundary and applies host-level admission; it does not see the contents or request count inside HTTPS tunnels, does not infer upstream status from CONNECT, and does not receive session secrets in origin headers. `ANOMALY` records observable untagged connections or unpermitted managed requests; both are blocked at the point where they are observed. Direct connections outside the managed proxy/interception surfaces are outside this milestone and require a separate network-isolation/monitoring milestone for a stronger claim.

This replaces the contradictory statements in uploaded SPEC §13.1–13.3. The Hermes Agent should add the supported/blocked traffic-class matrix and version-pinned acceptance tests before labeling P5 complete.

## Primary references

- Repository plan: https://github.com/edwei-2021/hermes-egressd/blob/1ed6102cdc5b04d3df11fef3ef6e2bb4ed38e36d/docs/reviews/2026-12-17-p5-sidecar-wiring-plan.md
- Repository SPEC §13: https://github.com/edwei-2021/hermes-egressd/blob/1ed6102cdc5b04d3df11fef3ef6e2bb4ed38e36d/docs/SPEC.md#L519-L544
- Repository daemon method set: https://github.com/edwei-2021/hermes-egressd/blob/1ed6102cdc5b04d3df11fef3ef6e2bb4ed38e36d/egressd/server.py#L30-L34
- Playwright Python network, proxy and Service Worker notes: https://playwright.dev/python/docs/network
- Playwright redirect interception behavior: https://playwright.dev/docs/network#redirects
- Playwright Python Request lifecycle: https://playwright.dev/python/docs/api/class-request
- Chrome proxy and implicit loopback bypass: https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md
- CDP Fetch protocol: https://chromedevtools.github.io/devtools-protocol/tot/Fetch/
- systemd service stop/restart/exit semantics: https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html
