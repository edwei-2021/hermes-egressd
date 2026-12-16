# Hermes H1-05 Consolidated Independent Test Kit

**Contract:** [SPEC-PROPOSAL.md](SPEC-PROPOSAL.md), adopted in repository `docs/SPEC.md` v0.4 / `docs/DESIGN-global-gate.md` v5 as interface `l0.2` (全球額度閘與加權佇列).  
**Test design:** [DESIGN.md](DESIGN.md).  
**Reviewed specification-only source:** `edwei-2021/hermes-egressd` main at `bb1172ea7976c2ed4c6f53af30fe39b97425dc95` (2026-12-16).  
**Status:** The contract is adopted in docs; H1 implementation is pending. H1 tests are expected red until Hermes Agent implements it. No GitHub repository files are modified by this kit.

## Run independently on Linux or WSL2

Extract the ZIP beside a separate Hermes checkout. The runner uses the Python interpreter that invokes it, so install dependencies into that interpreter's virtual environment.

```bash
unzip Hermes-H1-05-Consolidated-Testkit-2026-12-16.zip
git clone https://github.com/edwei-2021/hermes-egressd.git hermes-egressd-review
python3 -m venv .venv-h1
.venv-h1/bin/python -m pip install -r hermes-h1-05-consolidated-testkit/requirements.txt

.venv-h1/bin/python hermes-h1-05-consolidated-testkit/run.py --mode verify
.venv-h1/bin/python hermes-h1-05-consolidated-testkit/run.py --mode selfcheck
.venv-h1/bin/python hermes-h1-05-consolidated-testkit/run.py --mode baseline --repo hermes-egressd-review
.venv-h1/bin/python hermes-h1-05-consolidated-testkit/run.py --mode spec --repo hermes-egressd-review
```

To run every stage, including the prior 14-case H1 partial kit:

```bash
.venv-h1/bin/python hermes-h1-05-consolidated-testkit/run.py --mode all --repo hermes-egressd-review
```

For a reproducible **red baseline**, check out the reviewed specification-only SHA in the *separate review checkout* before `--mode spec`. For a Hermes Agent implementation, use that implementation's checkout and preserve its `git rev-parse HEAD` in the report. Do not confuse expected-red H1 tests on the spec-only revision with a failed harness self-check.

## Stage and exit semantics

| Mode | What runs |
| --- | --- |
| `verify` | SHA-256 of every packaged file; exit 3 if altered or missing. |
| `selfcheck` | Integrity, then 12 golden/negative-control harness tests; no Hermes checkout or dependencies needed. |
| `baseline` | Entire target `tests/` plus bundled independent 12-case L0 suite. |
| `legacy` | Earlier 14-case H1 candidate suite; it remains a **partial** gate. |
| `spec` | Consolidated G01–G12 candidate tests, real UDS and deterministic pseudo-random checks. |
| `all` | Self-check, repo, independent L0, legacy H1, consolidated H1; runs each stage even after a failure. |

Exit 0 means every selected stage passed, exit 1 means at least one test stage failed, exit 2 means invalid arguments, and exit 3 means integrity verification failed. `--report /path/report.json` changes the machine-readable output location; the default is `h1-test-results/report.json` **beside** the extracted kit. A mismatch saves its recent deterministic actions in a sibling `failures/` folder. Both fixed model seeds (`0x1A05`, `0xD2A7`) always run. `--seed` controls only the older partial kit.

No public HTTP host is contacted. Real HTTP checks bind their own fixture to `127.0.0.1`; daemon RPC uses private Unix sockets and private temporary state directories. Fault injection is subprocess-only and lives in `fault_hook/`; it never edits the checkout.

## Reading the result

A green `selfcheck` certifies the integrity and basic sensitivity of this **test harness**. It cannot certify Hermes. A green `spec` identifies behavior exercised by the actual candidate daemon; see the group matrix and remaining dedicated stress cases in [DESIGN.md](DESIGN.md). Keep the complete stage report and failing trace when sending findings to Hermes Agent. Avoid changing a test's expected result until the written contract is explicitly revised.
