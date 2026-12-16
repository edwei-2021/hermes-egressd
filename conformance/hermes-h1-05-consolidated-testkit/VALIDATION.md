# Packaging validation (2026-12-16)

The test kit was assembled outside `edwei-2021/hermes-egressd`.

| Check | Observed result |
| --- | --- |
| Python source compilation | All 22 Python source files compiled in memory (no target checkout writes). |
| Self-check | 12/12 passed under Python 3.12.16; includes negative controls for parent/child credit, unfair scheduling, overgrant/undergrant, seeded replay and package integrity. |
| Expected red probe | Against a read-only source snapshot fetched from `bb1172ea7976c2ed4c6f53af30fe39b97425dc95`, `test_gate_state_has_complete_enabled_shape` failed at daemon startup with `exit 2: unknown top-level egress_gate`, consistent with a published contract and unimplemented H1. |
| Full repo baseline and candidate suite in this execution environment | Not claimed: this execution Python lacks `pytest` and `requests`, and the older local checkout has a different `--state` CLI. Do not substitute that checkout's failures for the reviewed main commit. Install the pinned `requirements.txt` and use a fresh target checkout for independent full results. |

The earlier L0 package contains 12 cases and the earlier H1 kit contains 14 partial cases. The consolidated package adds 29 discovered `tests_spec` cases plus five new self-checks, for 12 self-checks total. These counts describe test definitions, not a passing production implementation. `DESIGN.md` distinguishes automated checks from the additional controlled stress jobs needed for the 64-grant boundary, 24-hour retention edge, slow receiver drain, and performance target.
