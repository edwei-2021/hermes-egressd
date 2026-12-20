# Hermes expert review — frozen L4/L0 pins (2026-12-20)

## Scope and decision

Reviewed the attached `EXPERT-REVIEW-20261220.md`, L4 `hermes-realestate-core` at `2f940dda4ce1a6ae53352d3530c5004090e06218`, and L0 `hermes-egressd` at `fcc29a2f12457e883cd6d94ce920565f7e773cff`. This package proposes local patches only. No GitHub repository, branch, or pull request was changed. The attachment describes PR #2 as open; GitHub subsequently reports it merged. Review and patches remain anchored to the frozen commit. The L4 `adapters.py` blob was checked against the later PR head and is unchanged there; still rebase and rerun before applying on a later branch.

**Decision:** accept the Q2 parser and Q3 shutdown fixes. Keep Q1 Sinyi sale and Q4 land source in degraded/probe state pending bounded source evidence. Do not promote the 11/11 probe matrix to full-source acceptance.

## Proven defects and patches

| ID | Evidence on frozen pin | Proposed fix | Acceptance |
| --- | --- | --- | --- |
| B1 / Q2 | `rows_sinyi_rent` silently skips failed detail fetches and unparseable titles; a soft-200 sitemap with no codes yields an empty, complete iterator. With a seeded real L1 pool and `gone_rounds=1`, the missing old listing receives `gone_at`. | Validate XML `urlset` and detail links; treat any failed/malformed detail as `SourceDegraded(source="sinyi")`. Do not declare an empty sitemap complete without a documented explicit-empty contract. | `test_sinyi_rent_failure_does_not_mark_existing_listing_gone` (two cases), `test_sinyi_empty_sitemap_requires_explicit_source_decision`. |
| B2 / Q2 | 591 list JSON with missing `data`/`total`/list shape raises an unclassified exception; an explicit `total=0` and empty list was labeled `Capped`. A positive total with an empty page was also labeled `Capped`. | Validate BFF envelope, total and row identity; only `total=0` with an empty list is complete-empty; positive total with an empty page is degraded. Preserve `Capped` when the page limit is reached with more rows. | Six 591/soft-200 and malformed-row tests, plus existing cap tests. |
| B3 / Q2 | A soft-200 court shell was reported as `Capped`; a ZIP whose selected CSV had wrong headers could yield zero rows as complete. | Validate the court table and parseable lot links; validate the selected CSV headers before yielding. Invalid content raises `SourceDegraded` with source attribution. | Court shell and wrong-header ZIP tests; existing parser fixtures. |
| B4 / Q3 | `ManagedBrowser.close()` samples only granted entries. An `acquire` RPC awaiting a delayed reply is invisible in that snapshot. The deterministic test makes old `close()` return, then exposes a new unclosed grant. | `PairingLedger.quiesce()` blocks admission, cancels pending claims logically, and waits for the RPC result and settlement. `continued()` rejects after quiescing. Close the browser process before settling remaining in-flight grants. Keep proxy teardown in a `finally` even when Chromium launch or close fails; clean up Chromium on launch failure. | `test_close_waits_for_pending_grant_and_settles_it`: red on frozen L0, green after patch; L4 launch-cleanup regression. |
| B5 / matrix | M08 accepts `Capped` as PASS for a claimed complete empty price band. This cannot prove “empty != error.” | M08 requires a validated empty result to finish normally. Any `Capped`, `SourceDegraded`, or nonzero rows fails this case. | Offline 591 empty response test; next bounded live M08 run is required. |

The L4 patch is `l4-source-shape.patch`; the L0 patch is `l0-close-race.patch`. Full replacement modules and tests are included under `modules/` and `tests/` for direct reuse. Apply each patch to its **own** repository; do not put L0 files in L4.

### Evidence and limits

* Frozen L4 suite before changes: **115 passed**. The first six new Q2 cases: **6 failed**, including two real-L1 false-removal cases. After patch and 12 new offline cases total: **127 passed**. A clean copy accepted `git apply --check` and the applied patch passed 127 tests again.
* L0 close-race test: **failed on frozen code**, **passed after patch**. A clean copy accepted `git apply --check` and passed the applied test. This is an offline controlled-order test. The entire L0 E1–E10 browser suite and real sites were not rerun here; Hermes must run them in its configured CI/fixture environment before merging.
* A process killed by SIGKILL cannot execute Python cleanup. A lost/uncertain daemon reply can still require daemon lease reconciliation. The patch closes the *normal close* race; it does not claim crash-proof exactly-once delivery.
* The parser rejects an empty Sinyi sitemap until Hermes documents a reliable explicit-empty marker. This conservative behavior may keep that source partial when it is genuinely empty; it prevents a false removal.

Relevant frozen code: [L4 adapters](https://github.com/edwei-2021/hermes-realestate-core/blob/2f940dda4ce1a6ae53352d3530c5004090e06218/realestate/adapters.py), [L4 scan](https://github.com/edwei-2021/hermes-realestate-core/blob/2f940dda4ce1a6ae53352d3530c5004090e06218/realestate/scan.py), [L4 matrix](https://github.com/edwei-2021/hermes-realestate-core/blob/2f940dda4ce1a6ae53352d3530c5004090e06218/scripts/live_matrix.py), [L0 ledger](https://github.com/edwei-2021/hermes-egressd/blob/fcc29a2f12457e883cd6d94ce920565f7e773cff/egressd_sidecar/ledger.py), [L0 CDP](https://github.com/edwei-2021/hermes-egressd/blob/fcc29a2f12457e883cd6d94ce920565f7e773cff/egressd_sidecar/cdp.py).

## Q1 — Sinyi sale hydration

**Do not adopt stealth or a guessed private endpoint now.** The observed zero cards, shell-only `__NEXT_DATA__`, and no list XHR support `SourceDegraded`, but do not uniquely identify why hydration stopped. Maintain Sinyi sale as a configured source with `complete=False`; never make its zero rows a complete snapshot.

Next bounded probe, through the existing managed browser and L0 policy: on one permitted page, collect CDP `Network.requestWillBeSent`, `responseReceived`, `loadingFailed`, and `Runtime.exceptionThrown` metadata. Record URL origin/path, status, resource type, content type, loader/target ID, and error class; redact cookies, credentials, and full response bodies. Inspect the page's required scripts and CSP errors. Do not inject an ungoverned `fetch` or use a bare browser. If the trace identifies a documented/authorized JSON endpoint, add its host to the L0 domain policy by review, fetch through `EgressClient`, and validate its schema/pagination and cap behavior with fixture tests. If there is no stable permitted source, propose explicit Sinyi-sale retirement as a separate SPEC change approved by Ed; update dual-source acceptance, calibration, and coverage wording together. Never silently remove it from `sources`.

A browser fingerprint or stealth layer would change L0's threat model and operational policy. Defer that proposal unless the bounded trace proves the need and an explicit policy decision authorizes it.

## Q2 — source-shape contract

L4 parsers should decide content validity because only they know the expected JSON fields, XML document type, court lot structure, and ZIP/CSV schema. The HTTP port continues to report transport/status failures. For each source, `complete=True` requires: valid structure, stable row identity, and demonstrable pagination exhaustion or an explicit empty marker. A shell/unknown shape, missing detail, or short page without an exhaustion contract is `SourceDegraded`. A known continuation beyond the local limit is `Capped`. The patch applies this to 591 sale/rent, Sinyi rent, Toestate house, and plvr ZIP. Sinyi sale's existing zero-card degraded rule remains. Future land parsing requires its own fixture and exhaustion contract.

One limitation remains source-specific: Toestate's legitimate empty marker was not evidenced in the attachment. The patch accepts explicit no-data text within the expected table; Hermes should replace that condition with a captured, redacted real fixture before allowing a full-round empty court scan.

## Q3 — shutdown contract

Sequence: (1) stop new permit admission and wait for pending acquire outcomes; (2) terminate browser I/O and close CDP; (3) settle every remaining known grant by permit ID; (4) close proxy even when earlier steps fail. The patch implements this in `ledger.py`, `cdp.py`, and L4 `managed_browser.py` without bypassing the proxy. A 75-second quiesce timeout surfaces failure; it must not be reported as a clean shutdown. Keep unresolved permit IDs visible for daemon lease recovery. Hermes should run E1–E10 and a real loopback E9 shutdown test after application.

## Q4 — Toestate land

**Keep it as a probe, not an accepted source.** M09's PASS means the probe function ran: it reports `/land` and zero matches for the house-specific `lot?key=` regex. It neither proves the land page is empty nor proves it has no value. Use one L0-governed GET (or the governed browser only if the page needs rendering) and save a redacted fixture of status, final URL, content type, title, a small DOM/JSON structure excerpt, and candidate detail-link path patterns. Compare two known distinct pages if a next link exists, then define land identity, pagination termination and explicit-empty evidence. Add fixture tests before inserting land into a production calibration. If the page is inaccessible or lacks stable listing identity, defer/retire land explicitly; do not write an empty `full_round` for it.

## Q5 — staged promotion gates

The reported 11/11 is probe-execution success. M01 and M02 are partial; M05 has zero cards; M09 has zero matched lots. [Matrix evidence](https://github.com/edwei-2021/hermes-realestate-core/blob/2f940dda4ce1a6ae53352d3530c5004090e06218/docs/live-matrix-20261220.md).

| Stage | Bound and action | Pass condition |
| --- | --- | --- |
| 0: offline | Apply both patches; run L4 suite and L0 fixture suite. | New red-to-green evidence; no pre-existing regression; E1–E10 green. |
| 1: source sample | Separate scratch pool for each source; one page / at most three details. | Each source reports `done`, `partial`, or `degraded` truthfully; no zero-card source is counted complete; permit count/settlement and breaker snapshots recorded after close. |
| 2: bounded expansion | At most three pages / eight details per source, one source at a time. Target no more than half the configured bucket rate: 591/Sinyi 5/min, Toestate 3/min, government 10/min; actual L0 limits remain authoritative. | Stable keys, no unexplained 403/429 or breaker trip, no new violations against the before-run baseline, cap remains partial, and seeded old rows remain present after a degraded/capped run. |
| 3: one complete partition | One city/price partition or one explicit season in scratch. Estimate request count first; use no more than 25% of currently remaining daily budget for that run. | Pagination exhaustion/explicit empty supported by fixture and live trace; two identical replays do not create false `gone_at`; identity and row counts reconcile. Promote each source individually, with a human review of evidence. |

Do not schedule a full-domain scan while Sinyi sale and land lack validated enumeration. Preserve the prior violation baseline; require **zero new** violations, not an impossible absolute zero if the baseline already contains one.

## Optional extensions — outside this fix

1. A small redacted per-source coverage manifest (last successful complete partition, cap, schema version and fixture hash) would make promotion audits easier. It must not change L1 absence semantics.
2. A compact CDP diagnostic mode for one governed browser session could emit status/error metadata without storing page bodies. This is instrumentation only; do not couple it to stealth or a new network path.
