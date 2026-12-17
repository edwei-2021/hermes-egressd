# Reference design and acceptance boundary

## Roles

1. `UnixGovernor` translates the existing L0.2 UDS interface. An acquire
   transport error is *uncertain* (結果未確定): the browser must not send HTTP.
2. `PairingLedger` reserves memory first, owns a known permit from grant to
   settlement, and retains unresolved completion state for same-ID retry.
3. `BrowserGate` is called by a verified pre-network interception adapter. It
   never continues a request before a grant and never treats local denials as
   upstream responses.
4. `AuthenticatedProxy` authenticates the browser context and applies host
   policy. It is intentionally blind to HTTPS request count and status.

## Exact adapter contract for Hermes to implement

The CDP adapter must create a unique key for `(context, target/session,
Fetch.requestId, redirect hop)`. It must attach request-stage interception to
every in-scope target before its first network request. At `requestPaused`, it
calls `BrowserGate.on_paused`. Only True permits the CDP continue operation.
It records the mapping between Fetch IDs, Network IDs and the Playwright
Request object or CDP terminal events. Each server redirect response settles
its old hop, and the next hop must be newly acquired. A final response
settles at body completion with its *real* status; a transport failure settles
with an error. The adapter must serialize each terminal transition and ignore
the `requestfailed` event produced by its own denial, which has no permit.

Use `context.new_cdp_session(page)` only after proving it catches popups'
first requests and worker targets. If it does not, use an earlier target
attachment mechanism or block that traffic class. Do not promote `page.route`
or `context.route` to a per-hop gate: Playwright documents a single handler
invocation for the redirect chain. Service Workers must be blocked on the
context, not passed as an argument to Chromium launch. A browser context's
origin headers are not a proxy identity for HTTPS; use proxy credentials.

## Terminal invariants

For every observed managed origin request:

- Before any origin I/O: one verified domain mapping and one granted permit.
- A denied or uncertain acquisition: zero origin hits, zero `complete` calls
  without a known permit.
- A known grant: exactly one terminal outcome, `status` or `error`, settled by
  its permit ID. An unresolved complete remains visible for same-ID retry.
- A real origin HTTP 429: `complete(http_status=429)`. A synthetic local deny
  must never trip the breaker.
- At expiration: abort request or context before `complete(error=...)`; if
  abort fails, retain the entry and surface the failure.
- Pairing capacity includes pending acquires and unresolved completions.

## Required real-browser tests before production use

| ID | Test | Expected evidence |
| --- | --- | --- |
| E1 | HTTP and HTTPS main page, 20 subresources, parallel identical URLs | One grant/settlement per fixture hit; no key collisions. |
| E2 | HTTP→HTTPS→other-domain redirect and unmapped final hop | One permit per allowed hop; unmapped hop zero hits. |
| E3 | Popup first navigation, iframe, worker, WebSocket, download | Each class is gated, explicitly blocked, or documented out of scope and demonstrably contained. |
| E4 | Deny, daemon SIGKILL, lost acquire reply, sidecar SIGKILL | Zero unpermitted hits; uncertain grant not retried; lease/replay observed. |
| E5 | Origin 429 vs local deny, 404/503, requestfailed | Correct breaker changes and exactly one terminal outcome. |
| E6 | Local `127.0.0.1` fixture with Chromium `<-loopback>` | Fixture hit and proxy log both increase; missing proxy log fails. |
| E7 | Wrong/missing/expired proxy credentials | No upstream connect. Distinguish ordinary Basic 407 challenge from sustained invalid credentials in audit. |
| E8 | Global/one-context pairing saturation and lease deadline | No acquire after reservation fails; no live network after lease expiry. |

`proxy.py` is a small reference, not a production hardened HTTP proxy. Before
accepting unrestricted browser HTTP traffic, implement chunked upload,
connection upgrades and the policy for all unsupported methods, bound total
response bytes/time, and run parser fuzzing plus real-browser HTTP/2/CONNECT
tests. Alternatively narrow the supported P5 traffic classes and fail closed.
