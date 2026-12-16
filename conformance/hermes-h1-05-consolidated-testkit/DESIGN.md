# H1-05 Consolidated Test Program: Design

**Contract under test:** `SPEC-PROPOSAL.md` (adopted as `docs/SPEC.md` v0.4 / `docs/DESIGN-global-gate.md` v5, interface `l0.2`; not yet implemented at the reviewed revision). Hermes chose exit code **4** for a drain timeout.  
**Audience:** Hermes Agent and independent reviewers.  
**Boundary:** The kit is unpacked beside a checkout. All policies, sockets, journals, HTTP fixtures, and failure traces stay outside the target repository. No test contacts a public site.

## 1. What a green result means

A complete `--mode all` exit 0 means the source checkout identified in `report.json` passed: the existing repository tests, the independent 12-case L0 suite, the earlier 14-case H1 partial suite, and the new consolidated candidate suite, after the kit passed integrity and 12 self-checks. The reference revision is specification-only, so its H1 stages are expected red. The self-check tests validate the *harness and negative controls*, not Hermes behavior.

The kit reports exit codes for every stage even if an earlier stage fails. It keeps reproducible seeds and stores a JSON failure trace outside the integrity-checked package. A verifier must retain the checkout SHA, operating system, Python version, report, and failing trace. No test silently skips an unimplemented candidate method.

## 2. Independent oracle (獨立判定基準)

`h1test/spec_model.py` represents a token bucket as **spent credit** (`Fraction` debt) instead of Hermes' remaining-token float. Each candidate grant first checks the parent and child independently, then commits both; a child denial cannot spend parent credit. The oracle checks every contiguous grant window against the `B + r × T` envelope. This is meaningful only inside a fixed policy epoch; reload starts a new envelope.

`UnitVisitScheduler` stores an explicit active visit with remaining integer quantum. A redundant notification changes no credit. A locally ineligible bucket discards its remaining visit credit. Its hand-checked 3:1 vector is `AAABAAAB` from an initial sorted cursor before A. Candidate implementation tests use both this reference and the real daemon's audit order after deliberately filling both queues before switching the gate from a slow to a fast rate.

The 12 self-check tests include hand-computed credit vectors, negative controls for overgrant, undergrant, and a deliberately unfair 1:1 scheduler, plus seeded-trace replay and package tampering/missing-file detection. A negative control **passes** only when the checker rejects the mutant. Do not modify an oracle assertion merely to make production code pass.

## 3. Execution layers and coverage

| Contract group | Executable test file and principal assertion | Boundary of the assertion |
| --- | --- | --- |
| G01 policy/API | `test_contract_rpc.py`, `test_edges.py`: type/NaN/unknown-key/cross-field/empty-state-dir exit 2; enabled/disabled `gate_state`; `health.api_version` | Real daemon process and UDS. |
| G02 credit/probe | `test_contract_rpc.py`, `test_edges.py`, `test_randomized.py`, old `tests_gate/test_gate_core.py`: shared burst, separate child denial, exact 2,000-step debt comparison per seed, half-open probe blocked by empty parent | The model phase completes each issued permit to isolate rate from slots; separate tests cover slots. |
| G03 DRR | `test_scheduler_live.py`, `test_randomized.py`, `tests_self/test_spec_model.py`: queued 3:1 first eight grants, reference wake invariance | Live test changes rate only after ten waiters are publicly observable. |
| G04 local block/spin | `test_scheduler_live.py`, model self-check: full parent token plus locally full slot; health responsiveness; unused quantum dropped | CPU consumption and a 50 ms p99 target need a controlled performance environment. |
| G05 deadlines/FIFO | `test_contract_rpc.py`, old `tests_gate/test_gate_rpc.py`: non-head short deadline, own FIFO, exactly one terminal result | Real time tolerance is broad; no host scheduler latency claim. |
| G06 reason/queue capacity | `test_contract_rpc.py`, `test_randomized.py`: `queue_full`, `queued_ahead` from own FIFO, `global_rate_exhausted` and `wait_timeout`; randomized terminal exclusivity | The rare 64-grant pass-budget branch is defined by the proposal but needs a scheduler instrumentation seam for a deterministic race test. |
| G07 admission/framing | `test_contract_rpc.py`, `test_edges.py`: 300 idle UDS clients, live `complete`, reachable waiter cap, oversize/idle line errors, bounded large state response, client overload mapping | Maximum-FD exhaustion and slow receiver behavior require a separate load/fault job; the suite checks the specified small and 300-client cases. |
| G08 replay/epoch | `test_persistence_lifecycle.py`, `test_edges.py`: SIGKILL immediately after complete GEP, monotonic enable/disable epochs, old-format snapshot with live permit | A faithful `l0.1` schema fixture is generated at runtime so its lease remains live. |
| G09 journal failure | `fault_hook/sitecustomize.py`, `test_persistence_lifecycle.py`: before/mid/after/kill-after GEP, fail-closed replay, final-snapshot failure nonzero exit | Hooks target `StateStore.append` and `final_snapshot`; update the kit adapter if those internal names change, keeping the injection semantics. |
| G10 retirement | `test_persistence_lifecycle.py`, `test_edges.py`: remove A, crash/restart, same-name new generation, old permit completion, lease-expired late and duplicate completion | A 24-hour retention boundary is too slow for routine CI; exercise it with a clock-injection test in a dedicated job. |
| G11 shutdown/uncertainty | `test_persistence_lifecycle.py`: two waiting responses with `daemon_shutdown`, snapshot-error exit, a fake peer that consumes acquire and drops the reply; client emits uncertain and sends no HTTP | Slow-client two-second drain requires controlled socket write fault injection. |
| G12 real client | `test_edges.py`, earlier L0/legacy tests: localhost HTTP hit count, denied request zero extra hits, redirect/complete/breaker regressions in the old suites | Every destination is a test-owned `127.0.0.1` fixture. |

This matrix distinguishes **automated assertions** from remaining environment-dependent stress and instrumentation checks. It does not claim that a red specification-only daemon passes H1. Hermes Agent should add the four dedicated performance/fault tests named in the boundary column before describing coverage as exhaustive across all deployment failure modes.

## 4. Fault and crash ordering

`fault_hook/sitecustomize.py` is added to `PYTHONPATH` **only in a subprocess**. Python imports it before the daemon. It wraps `StateStore.append` for `t="G", epoch=2`:

- `before`: raise before writing a GEP; an intent already exists, so the next boot must refuse service.
- `mid`: write a deliberately torn GEP without newline, then raise; ordinary torn-tail recovery must not discard it as safe.
- `after`: complete and fsync GEP, then report an I/O failure; live daemon exits 3, next boot can apply the complete matching record.
- `kill_after`: complete and fsync GEP, then `os._exit(77)` before live mutation; next boot reconstructs epoch 2 and its clamped waterline.
- `HERMES_FAULT_SNAPSHOT=1`: fail the final snapshot; the daemon must never report a successful exit.

Every test uses a fresh state directory and process. A first daemon commits two permits, is killed before graceful snapshot, and the second boots with an edited policy. This forces real journal replay. The hook is intentionally isolated in one file: if Hermes renames its persistence implementation, update this **adapter**, preserve every boundary and assertion, and rerun the self-check and full suite.

## 5. Pseudo-random strategy and failure replay

Fixed seeds `0x1A05` and `0xD2A7` generate 2–8 child buckets, several local rates/bursts, zero-gap arrival bursts, and 2,000 virtual-time requests per seed. The candidate is compared at every step to the independent debt oracle. A separate 300-action run crosses valid and invalid policy reloads. A 120-call real UDS run checks unique permits/accounting; a 100-request concurrent mixed-timeout run checks one terminal result per request, unique permits, and zero residual waiters without inventing an OS thread order.

On disagreement, the failure message contains seed, step, virtual millisecond, bucket, expected result and observed result. The last 60 actions are written to `--report`'s sibling `failures/seed-<hex>-step-<n>.json`. Reproduce with the same checkout SHA and Python version, then minimize the JSON actions into a permanent regression fixture. Metamorphic checks insert extra scheduler notifications and verify the independent weighted trace is unchanged. No pseudo-random test replaces the explicit boundary tests.

## 6. Operational and interpretation rules

1. Use a new temporary directory for each daemon test. No test should depend on another test's journal, policy mtime, port, or wall-clock date.
2. `--mode verify` checks every packaged source/document against `SHA256SUMS`; the manifest detects accidental changes, not a malicious replacement of both files and manifest.
3. `--mode selfcheck` is dependency-free. Baseline/legacy/spec stages need `pytest`, `PyYAML`, and `requests` in the chosen Python environment.
4. Repo tests run with bytecode and pytest cache writes disabled. The package report and failure JSON live beside the extracted kit, not inside it. The target checkout is read-only to this program.
5. On a candidate mismatch, fix the implementation or publish an explicit approved contract revision with a corresponding oracle change; do not weaken an assertion or silently skip a failing H1 test.
6. For a CI gate, run Linux/WSL2 and two supported Python versions; publish per-stage counts, seeds and exact commit. Performance targets and power-loss durability need their own controlled environment and cannot be inferred from SIGKILL tests.
