# CRANE release-readiness master execution report

- **Execution date:** 2026-12-05
- **Repository:** `C:\projects\crane`
- **Branch:** `main`
- **Evidence commit for release artifacts:** `ffdf5c93a57a86de9b20a3bde87df072868f82c7`
- **Host:** Windows `10.0.26300.10075` x64, Go `go1.26.5`, Node `v24.22.2`, npm `11.19.1`
- **Dev-host Python:** `3.14.3` (packaged runtime validated on the project target `3.12.7`)
- **Verdict:** **Release candidate builds reproducibly on this host and passes functional acceptance. Not production-ready and not release-approved.** Authenticode signing, clean physical-machine Windows acceptance, a race-detector run, cross-machine reproducibility, and a controlled release host remain external or environment blockers.

This report records only work actually executed on this host. Environment-dependent items are marked `BLOCKED` or `NOT RUN`, never passed by assumption.

## Scope delivered

1. Supervisor lifecycle, health-probe, admission and task-ownership concurrency hardening.
2. Reproducible repository validation across Go, Python, and the desktop client.
3. Isolated Windows end-to-end acceptance on the development host.
4. A fresh `0.1.3-rc14` release directory built from a clean worktree at `HEAD`.
5. Documentation of evidence, acceptance status, blockers, and residual findings.

## Commits created in this program

| Commit | Change |
|---|---|
| `ad0e230` | Supervisor: harden lifecycle, health probe and admission concurrency |
| `1940e8f` | Tests: isolate built-in MCP configuration test from installed runtime |
| `541d261` | Chore: track desktop lockfile and ignore local build artifacts |
| `ffdf5c9` | CLI: route status output flags to supervisor status |

No push, tag, publish, or history rewrite was performed. Existing user changes and untracked files were preserved.

## What changed

### Supervisor concurrency (`ad0e230`)

- The Python health probe is single-flight: concurrent callers share one subprocess, and timeout, cancellation, and failure remain distinct outcomes.
- `Start` and shutdown are serialized; each `Start` installs a fresh live context and a per-lifecycle `*sync.WaitGroup`, so an abandoned waiter from a timed-out shutdown cannot be reused.
- Task admission is gated against shutdown with an RWMutex, preventing a late `wg.Add` from racing `wg.Wait`.
- Per-task execution ownership uses generation tokens: startup recovery skips a task still owned by an execution that outlived a timed-out shutdown, while runtime-crash self-resume and approval-triggered takeover preserve exactly-once execution.
- A task still owned after a timed-out shutdown is skipped by the next lifecycle and left for a later `Start`; it is not executed twice.

### Correctness fixes found during acceptance

- `1940e8f`: a built-in MCP configuration test inherited any installed runtime through ambient discovery; it now isolates `CRANE_PYTHON_HOME`.
- `ffdf5c9`: `crane status --output json` fell through to task status and failed with `status requires exactly one task ID`, contradicting `docs/cli.md`. Status invocations with flags and no task ID now route to the supervisor; task status with an ID is unchanged.

## Validation summary

| Area | Result | Evidence |
|---|---|---|
| Go build | PASS | `go build ./...` exit 0 |
| Go vet | PASS | `go vet ./...` exit 0 with stale stray package quarantined |
| Go tests | PASS | `go test ./...` exit 0 with stale stray package quarantined |
| Supervisor concurrency regressions | PASS | Focused tests, `-count=3`, exit 0 |
| Race detector | BLOCKED | No C toolchain (`CGO_ENABLED=0`); no gcc/clang/MSYS2 |
| Python compile | PASS | `python -m compileall -q crane` exit 0 |
| Python unit tests | PASS | `Ran 183 tests ... OK (skipped=1)` |
| Python runtime health | PASS | `{"status": "healthy", "python_version": "3.14.3"}` |
| Desktop typecheck | PASS | `tsc --noEmit` exit 0 |
| Desktop build | PASS | Vite production build exit 0 |
| Isolated lifecycle | PASS | init, start, status, stop all exit 0; no listener after stop |
| Model-backed task | PASS | Ollama `llama3.2:3b`; task `succeeded`, `fully_completed` |
| Persistence across restart | PASS | Terminal task record survived stop/start |
| Cancellation | PASS | Terminal `failed` / `cancellation_unconfirmed`, the documented contract |
| MCP stdio registration | PASS | add/list/remove exit 0; dangerous `-c` arg rejected |
| Release build | PASS | `build/release/0.1.3-rc14`, all hashes verified |
| Same-host reproducibility | PASS | Second build byte-identical for all seven artifacts |
| Isolated install / uninstall | PASS | Installed `rc14`; doctor healthy; uninstall preserved data |
| Authenticode signing | BLOCKED | No production certificate |
| Clean physical Windows acceptance | NOT RUN | No clean machine/VM |
| Cross-machine reproducibility | NOT RUN | Single host only |
| Controlled release host/publish | NOT RUN | No controlled host/credentials |

## Release artifact decision

A fresh directory `build/release/0.1.3-rc14` was created from a clean detached worktree at `ffdf5c9`. No existing release directory was overwritten. The payload was built from the tracked tree only, so the uncommitted user change in `crane/python_runtime/workflow_engine.py` and all untracked scratch files were excluded.

The release remains explicitly unsigned (`signature.scheme=none`, `signature.status=unverified`). Checksums and manifest integrity verification are **not** Authenticode publisher verification.

## Findings

| ID | Severity | Finding | Status |
|---|---|---|---|
| R-01 | P1 | Release artifacts are unsigned; no publisher authenticity | BLOCKED (external) |
| R-02 | P1 | No clean physical Windows 10/11 x64 acceptance | NOT RUN |
| R-03 | P1 | Concurrency changes were not exercised under the Go race detector | BLOCKED (toolchain) |
| R-04 | P3 | Dangerous MCP stdio arguments are rejected with a generic `mcp_request_failed` message | Open (observability) |
| R-05 | P3 | Stale untracked `crane/crane/supervisor` test makes `go test ./...` fail as-is | Excluded from validation; left in place |
| R-06 | P3 | Dev-host Python is 3.14.3 while the project targets 3.12.x | Mitigated: packaged 3.12.7 validated |
| R-07 | P3 | No CLI connect/discover command exists for Streamable HTTP MCP servers | HTTP register tested; connect NOT RUN |

`P0: none identified.`

## Highest evidence-backed verdict

> **RC-ready on this host, functionally accepted, not production-ready.**

The implementation and packaging path are internally consistent and reproducible same-host. Promotion requires resolving R-01 through R-03 on controlled infrastructure and completing the clean-machine checklist in [WINDOWS_ACCEPTANCE_TESTS.md](../../WINDOWS_ACCEPTANCE_TESTS.md).

See [TEST-ACCEPTANCE-MATRIX.md](TEST-ACCEPTANCE-MATRIX.md), [RELEASE-CHECKLIST.md](RELEASE-CHECKLIST.md), [KNOWN-LIMITATIONS.md](KNOWN-LIMITATIONS.md), and [RELEASE-MANIFEST.md](RELEASE-MANIFEST.md).

**2026-12-22 qualification update:** [RC14-QUALIFICATION-UPDATE-2026-12-22.md](RC14-QUALIFICATION-UPDATE-2026-12-22.md) records CI remediation commits, Windows 11 host acceptance-harness PASS, race-job addition (NOT RUN), full Python suite PASS (`191 tests, OK (skipped=1)` after MCP stdio test determinism and allowlist security fixes `0e6cc33`, `075a60e`), and remaining blocked/not-run gates.
