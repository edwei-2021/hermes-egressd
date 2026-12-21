# Page-Unit Billing v1.1 — Implementation Contract

Target: `edwei-2021/hermes-egressd` baseline `04ffbb0b7df8f1d0642691f04b4e66b7750e16d4` (also the code tree at `add520ae94063d7c37bd5468b9a71e2134e80361`). This is a proposed implementation for Hermes to review. It does not change a remote repository.

## Goal and boundaries

The L0 bucket token represents one verified top-level browser page (頁次). Repeated requests to the same canonical main address, its same-bucket redirects, and verified child resources do not debit a second **bucket** token. Every actual HTTP request still needs its own permit, daily reservation, settlement, breaker observation, and, when enabled, **global** gate credit. A page slot remains occupied after its document permit settles, until explicit close or a missed heartbeat. L0 stores ownership and accounting metadata only; application-specific response bodies, headers, and cookies belong in an upper-layer service instance.

`unit: request` remains the default and uses the existing per-request path. A `unit: page` bucket requires a managed sidecar for page classification; ordinary L0 HTTP clients continue using `per_request` and consume one bucket token per request. No unverified request receives a free child classification.

## Policy example

The values below are an **illustration**, not observed production limits. Hermes must set them from a local fixture and workload measurement before enabling page mode for a real domain.

```yaml
buckets:
  site:
    rate_per_min: 60
    burst: 3
    concurrency: 2
    daily: 50
    protected: true
    unit: page
    page_hard_cap: 300
    child_inflight_cap: 8
    page_lease_s: 30
    max_page_waiters: 16
```

`page_hard_cap` counts the opening request plus all granted children, including redirects. The cap bounds ONE document load: a top-level reload of the same main address stays the same page unit (no second page token, daily keeps charging) but re-arms the counter — the reload request is validated with phase `page_reload` (side-effect-free owner check), and only after child-slot and global-gate admission does the daemon zero `request_count` and emit `page_document_reload`, then settle the permit as a child; a reload denied by child capacity or exhausted global credit re-arms nothing and produces no reload audit (external review R2, 2026-12-21; Ed decision (b)). `child_inflight_cap` bounds simultaneous child permits per page. `concurrency` counts live page slots plus legacy per-request permits in the same bucket. A child waiting for a child slot uses the existing bounded queue. Page-mode queues may serve an eligible child ahead of a rate-blocked page opener in the same bucket; legacy request-mode FIFO behavior stays unchanged. Global gate DRR still controls bucket visits and debits one global credit per granted HTTP request.

## Wire contract

`acquire` adds optional `phase`, `page_id`, `context_id`, `top_target_id`, and `page_capability`. `phase` defaults to `per_request`. The other four fields are absent for that default. A verified `page_open` supplies the first three ownership fields. A `page_subresource` supplies all four, including the random server-issued capability. A `page_reload` (same-address top-level document) also supplies all four; the daemon validates it exactly like a child, and — only once child-slot and global-gate admission succeed — resets the page's document counter and settles the permit as a child. The server refuses page phases on a request-mode bucket and never trusts a child-supplied page ID alone.

Successful `page_open` returns the normal request permit plus `page_capability`. Keep this bearer capability inside the trusted sidecar; do not log or persist it. The daemon enforces the same rule: `page_capability` is stripped at the single closed-record append point, filtered again at snapshot serialization, and sanitized when an older snapshot is loaded — the value lives only in the live page book and the grant reply (external review R1, 2026-12-21). The sidecar uses `page_heartbeat` and `page_close` with the same owner fields and capability. Each request, including the opener, must be completed with the real HTTP status or an error. A failed acquire is denied at `Fetch.requestPaused`; it cannot reach the origin.

| Event | Bucket token | Daily unit | Global gate credit | Slot |
| --- | ---: | ---: | ---: | --- |
| `page_open` | 1 | 1 | 1 if enabled | Page slot until close/expiry |
| Verified `page_subresource` | 0 | 1 | 1 if enabled | Child in-flight cap |
| `per_request` | 1 | 1 | 1 if enabled | Request permit lifetime |
| Denied or queued request | 0 | 0 | 0 | None |

No refund is issued after a grant, including a transport failure. The normal 429 breaker path receives every settled response. The hard cap denies only the excess requests of the affected page and emits `page_hard_cap`. The global gate can deny a child independently from its bucket page token.

## Classification and lifetime

The sidecar identifies the top-level page through CDP target ancestry and the main frame. Two independent gates must both be open before any page phase is emitted: the bucket policy `unit: page` and the sidecar's own `ManagedBrowser(page_unit=True)`. When `page_unit` is false the sidecar never classifies page phases — even if diagnostics enabled the CDP Page domain and an operator switched the bucket to `unit: page`, every request stays `per_request` (external review R3, 2026-12-21). The first verified top-level `Document` opens a page. Its same-bucket redirect hops and subsequent requests to the same canonical main URL reuse that page ID. Canonicalization lowercases the host, removes a default port and fragment, and retains the path and query. Host canonicalization passes registry keys and incoming hosts through one shared IDNA helper (`host_to_ascii`, SPEC §5 canon, Ed ruling 12-21 second edition: Unicode keys normalize to ACE at load, collisions and invalid ACE are `PolicyError`); an unconvertible host remains unmapped and denied (fail-closed). A different committed main address starts a new epoch; a same-document navigation closes the prior epoch and opens the next on its first request. Requests with an unknown frame or ancestry use `per_request`. A different destination bucket uses its own per-request policy unless it independently opens a verified page.

Children arriving while the opener waits remain paused. The sidecar wakes them only after the opening permit has been granted and the page capability is known. A failed opener aborts those children. Target detach, context close, and browser close request `page_close`. A failed close remains pending for retry, marks the browser `page_degraded`, and prevents further free page admission. The page lease (minimum 5 seconds) bounds leaked slots when the sidecar is lost; the sidecar heartbeats once per second while running. L4 must treat `page_degraded` as an incomplete source scan, rather than publishing an apparently complete scan.

The page book is process memory only. Restart discards page capabilities and page slots. The existing journal/snapshot preserves already debited bucket tokens, daily reservations, global credits, request permits, and breaker state. Old in-flight request permits may still complete by ID after restart, but their former page cannot issue a free child. This design does not restore an earlier browser tab after a restart.

## Configuration changes and rollback

Policy reload rejects a page-mode or page-limit change while a page, page permit, or page waiter is live. Drain managed browser contexts and their page permits, then edit the YAML and reload. This avoids silently dropping a live page book. A process restart invalidates outstanding page capabilities and lets clients create fresh pages; it does not refund already committed credits. The sidecar and daemon should be rolled out together, with the sidecar kept on per-request mode until the new daemon methods are available.

## Verification matrix

| Test | Evidence |
| --- | --- |
| `test_pageunit_integration.py` | Direct Governor accounting, bounded queue, global gate, seeded 240-step random trace, journal restart, synthetic CDP phase/redirect/navigation/429 chain |
| `test_pageunit_uds.py` | Real daemon JSONL dispatch, request compatibility, page close, crash/replay; needs AF_UNIX socket access |
| Existing `test_scheduler_gate.py` | Legacy global scheduling regression |
| Existing `tests/` and browser-marked tests | Full regression and real Chromium coverage in Linux/WSL CI |

Run from the repo root after applying the patch:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev,browser]'
.venv/bin/python -m playwright install chromium
.venv/bin/python -m unittest discover -s tests -p 'test_pageunit_integration.py' -v
.venv/bin/python -m pytest tests/test_pageunit_uds.py tests/test_scheduler_gate.py -q
.venv/bin/python -m pytest tests -q
```

The authoring sandbox permits Python and synthetic CDP events, but denies creation of AF_UNIX sockets (`PermissionError: Operation not permitted`). Therefore the UDS and Chromium legs are supplied as acceptance tests for Hermes CI, not reported as passed here. Hermes should require these green results, then run a local loopback Chromium probe with main document, repeated same URL, redirect, delayed images, 429, popup, and close. Compare bucket tokens, daily count, global credit, page slots, completed permits, and audit events before production rollout.

## Review notes for Hermes

The original v1.0 draft had no bounded child queue, page ownership capability, page-lifetime slot, or global gate accounting distinction. Those are added to prevent free unbounded resources and slot release on document settlement. The draft's immediate YAML rollback sentence also needs the drain condition above. This patch intentionally does not add application-specific raw pages, headers, cookies, or real-estate fields to L0. Browser-process and UDS integration remain a release gate because synthetic CDP cannot prove target coverage or exact event ordering for a particular Chromium build.
