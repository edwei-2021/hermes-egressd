# Hermes P5 reference modules (review handoff)

Baseline: `edwei-2021/hermes-egressd` `main` at
`1ed6102cdc5b04d3df11fef3ef6e2bb4ed38e36d` (2026-12-17).
This is a standalone code package for Hermes Agent to review and adapt. It
does not modify the repository or deploy a service.

## What is complete and directly reusable

| Module | Responsibility |
| --- | --- |
| `egressd_sidecar/governor.py` | Current L0.2 UDS JSONL methods `domains`, `acquire`, `complete`; typed failures; acquire uncertainty; same-ID complete retry. |
| `egressd_sidecar/ledger.py` | Bound pending/granted entries; reserve before acquire; exact permit ownership; terminal settlement, cancellation and lease expiry. |
| `egressd_sidecar/browser_gate.py` | Pre-network gate and browser terminal-event coordinator behind a `PausedRequest` protocol. |
| `egressd_sidecar/proxy.py` | Authenticated 127.0.0.1 HTTP proxy, host admission, opaque CONNECT relay, bounded active connections and a limited HTTP/1.1 forwarding path. |
| `tests/` | Deterministic contract cases and a 2-seed × 400-action pseudo-random ledger model. |

This package intentionally does **not** claim P5 complete. The key missing
integration is a verified Chromium CDP Fetch adapter that supplies a unique
`PausedRequest` for every supported target and redirect hop, and pairs each
granted request to the correct real response or failure event. Copying these
modules without that adapter would leave requests ungoverned. Ordinary
Playwright `route()` cannot be substituted: its handler runs only for the
first URL of a redirect chain. See `DESIGN.md` for the required test gate.

## Run the self-tests

From the extracted package root, with Python 3.11+:

```bash
python3 verify.py
```

`verify.py` checks SHA-256 for every packaged source and runs the standard
library `unittest` suite. Tests never contact an external site and do not
require Playwright. They use deterministic fake governor/network peers.

## Suggested import into Hermes

1. Add the `egressd_sidecar/` package without modifying `egressd/` or its
   existing client. Review the L0.2 response schema and policy domain matching
   against the pinned commit before using later revisions.
2. Instantiate `UnixGovernor(data_socket)`, `SessionRegistry`,
   `AuthenticatedProxy(governor, sessions)`, and `PairingLedger(governor)`.
   Give each managed browser context a new `SessionRegistry.create(context_id)`
   credential. Use Playwright's `browser.new_context(proxy={"server":
   "http://127.0.0.1:<port>", "username": ..., "password": ...},
   service_workers="block")`.
3. **Before any page can navigate**, install and test the CDP Fetch adapter
   across new pages, popups, subresources and redirects. It must call
   `BrowserGate.on_paused` before `Fetch.continueRequest`, and call
   `on_finished`/`on_failed` only for known granted requests. Treat an
   interception gap as a release blocker. The code here does not supply a
   deceptive partial adapter.
4. Add real-browser and real-socket cases from `DESIGN.md` to CI with a pinned
   Playwright and matching Chromium build. The 14 in-memory tests are not a
   substitute for those cases.

## Intentional limitations

- The proxy cannot see HTTP requests or status codes inside HTTPS CONNECT.
  Per-request authorization is entirely the browser interceptor's duty.
- `proxy.py` supports HTTP/1.1 client requests with `Content-Length` or no
  body. It rejects chunked uploads and Upgrade; these are blocked features
  until deliberately implemented and covered. Its CONNECT tunnel carries
  opaque bytes, including HTTP/2 inside TLS.
- A browser context proxy configuration is not OS network isolation. WebRTC,
  direct UDP, proxy bypass, and processes outside the managed context require
  a separately scoped enforcement milestone.
- Only `127.0.0.1` bind is allowed. For controlled fixture tests,
  Chromium's implicit localhost proxy bypass must be explicitly subtracted
  and the proxy's own log must prove the request traversed it.
- Existing governor permits expire on the daemon's lease. The CDP adapter
  must abort live browser I/O before that deadline; `ledger.expire` requires
  an abort callback that genuinely terminates the request or context.

## Sources

- [Current repository](https://github.com/edwei-2021/hermes-egressd/tree/1ed6102cdc5b04d3df11fef3ef6e2bb4ed38e36d)
- [P5 review and replacement §13 wording](REVIEW.md)
- [Playwright redirect behavior](https://playwright.dev/docs/network#redirects)
- [CDP Fetch](https://chromedevtools.github.io/devtools-protocol/tot/Fetch/)
- [Chromium proxy bypass](https://chromium.googlesource.com/chromium/src/+/HEAD/net/docs/proxy.md)
