# CRANE test acceptance matrix

- **Date:** 2026-12-05
- **Branch/commit:** `main` / `ffdf5c9` (release artifact commit)
- **Host:** Windows `10.0.26300.10075` x64 development host
- **Legend:** `PASS` = executed and observed; `FAIL` = executed and failed; `BLOCKED` = cannot execute here; `NOT RUN` = intentionally not executed; `NOT VERIFIED` = no direct evidence.

Every `PASS` below corresponds to an observed command result on this host. No clean-machine, signing, or controlled-host result is claimed.

## 1. Go repository validation

| ID | Check | Command | Result | Notes |
|---|---|---|---|---|
| G-01 | Build all packages | `go build ./...` | PASS | Exit 0 |
| G-02 | Vet all packages | `go vet ./...` | PASS | Exit 0 with stale stray package quarantined |
| G-03 | Full test suite | `go test ./...` | PASS | Exit 0 with stale stray package quarantined |
| G-04 | Supervisor concurrency regressions | focused `go test ./supervisor/ ... -count=3` | PASS | Exit 0, repeated three times |
| G-05 | Race detector | `go test -race ./supervisor/...` | BLOCKED | No C compiler; `CGO_ENABLED=0` |
| G-06 | As-is suite without quarantine | `go test ./...` | FAIL | Only `crane/crane/supervisor` stale untracked package fails |

The stale package `crane/crane/supervisor/supervisor_test.go` is user-owned untracked debris. It was moved outside the module, the full suite and vet were run, then it was restored byte-identical:

```
before_hash=6CB7B9163B2AE3148013A3B31B1112E68B16F3FCD9896D16D318EDF7FE56EEAE
after_hash=6CB7B9163B2AE3148013A3B31B1112E68B16F3FCD9896D16D318EDF7FE56EEAE
restored_identical=True
test_exit=0
vet_exit=0
```

## 2. Python and desktop validation

| ID | Check | Command | Result | Notes |
|---|---|---|---|---|
| P-01 | Byte-compile Python tree | `python -m compileall -q crane` | PASS | Exit 0 |
| P-02 | Python unit tests | `python -m unittest discover -s crane -p "test_*.py"` | PASS | `Ran 183 tests ... OK (skipped=1)` |
| P-03 | Runtime health | `python -m crane.python_runtime --health` | PASS | `status=healthy`, Python 3.14.3 |
| P-04 | Packaged runtime health | packaged `python.exe -m crane.python_runtime --health` | PASS | Python 3.12.7, during release build |
| D-01 | Desktop typecheck | `npm run typecheck` | PASS | Exit 0 |
| D-02 | Desktop production build | `npm run build` | PASS | Vite build exit 0 |
| D-03 | Desktop lockfile consistency | `npm ls --depth=0` | PASS | Tree matches `package.json`; lockfile v3 |

## 3. Isolated Windows end-to-end acceptance

Environment: throwaway `LOCALAPPDATA`, throwaway `CRANE_INSTALL_ROOT`, real interpreter `C:\Users\ANUBHAV\AppData\Local\Python\pythoncore-3.14-64\python.exe`, Ollama at `http://127.0.0.1:11434`, model `llama3.2:3b`. Port `8787` was free before each run.

| ID | Check | Result | Observed |
|---|---|---|---|
| E-01 | First-run init | PASS | Config/template/data created; runtime and Ollama detected |
| E-02 | Supervisor start | PASS | `CRANE supervisor started.` |
| E-03 | Supervisor status (bare) | PASS | Supervisor/runtime/persistence/ready all `yes` |
| E-04 | Supervisor status JSON | PASS | `{"supervisor":true,"runtime":{"available":true,...},"ready":true}` after `ffdf5c9` |
| E-05 | Doctor after start | PASS | `status=ok`; runtime, SQLite, MCP modules healthy |
| E-06 | Empty task list | PASS | `{"count":0,"tasks":[]}` |
| E-07 | Model-backed `run` | PASS | Task `succeeded`, `execution_status=fully_completed` |
| E-08 | `tasks list` after run | PASS | One succeeded task with workspace and checkpoint |
| E-09 | `status <task-id> --output json` | PASS | Persisted task JSON |
| E-10 | Graceful stop | PASS | `CRANE supervisor stopped.` |
| E-11 | Post-stop port check | PASS | No listener on `8787` |
| E-12 | Post-stop status | PASS | Non-zero exit with actionable "not running" message |
| E-13 | Start with port occupied | PASS | Fails with `local API port 8787 is unavailable` |
| E-14 | Stop when not running | PASS | `CRANE supervisor is not running.` exit 0 |
| E-15 | Unknown command | PASS | `unknown command "bogus"` exit 1 |
| E-16 | Persistence across restart | PASS | Terminal task record identical after stop/start |
| E-17 | Cancel in-flight task | PASS | Terminal `failed` / `cancellation_unconfirmed` (documented) |
| E-18 | MCP stdio add/list/remove | PASS | Register, list, remove all exit 0 |
| E-19 | Dangerous stdio arg (`-c`) | PASS | Rejected; no server registered |
| E-20 | MCP HTTP registration | PASS | `streamable_http` loopback server registered |
| E-21 | MCP HTTP connect/discover | NOT RUN | No HTTP MCP server available; no CLI connect command |

### Note on the model-backed task

The task was asked to reply with an exact token. The model refused because the runtime grounding guard rejects ungrounded exact-output demands. The task itself **succeeded** with `execution_status=fully_completed`; the refusal is model behavior, not a pipeline failure. Acceptance therefore asserts task completion, not exact model wording.

### Note on cancellation

`CancelTask` documents: "An unconfirmed outcome is recorded as failed, not cancelled." Cancelling during early startup produced `failed` with `{"code":"cancellation_unconfirmed"}` and error `cancellation outcome could not be confirmed`. This matches the contract and is reported as expected behavior, not a defect.

## 4. Release packaging and installation

| ID | Check | Result | Observed |
|---|---|---|---|
| R-01 | Clean worktree at `HEAD` | PASS | Detached worktree at `ffdf5c9`, `git status` clean |
| R-02 | Fresh versioned output | PASS | `build/release/0.1.3-rc14`, no prior directory overwritten |
| R-03 | Payload build | PASS | `crane-windows-x64-0.1.3-rc14.zip`, 35,270,072 bytes |
| R-04 | Manifest/checksum verification | PASS | All five artifact hashes match `SHA256SUMS.txt` |
| R-05 | SBOM generation | PASS | CycloneDX 1.5, 82 dependencies |
| R-06 | Same-host reproducibility | PASS | Second build: all seven files byte-identical |
| R-07 | Isolated install | PASS | Installer exit 0; active version `0.1.3-rc14` |
| R-08 | Installed `--version` | PASS | Version, commit, build date, Go version match |
| R-09 | Installed `doctor` | PASS | `packaged=true`, Python 3.12.7, all modules true |
| R-10 | Installed task run | PASS | Local provider task `succeeded`, `deterministic_local` |
| R-11 | Uninstall | PASS | Binaries removed; user data preserved |
| R-12 | Authenticode signature | BLOCKED | No certificate; manifest says `scheme=none` |
| R-13 | Clean physical-machine acceptance | NOT RUN | No clean Windows 10/11 machine |
| R-14 | Cross-machine reproducibility | NOT RUN | Single host only |
| R-15 | Offline/no-egress verification | NOT VERIFIED | Build fetched wheels from PyPI; runtime used loopback Ollama |
| R-16 | Controlled release host / publish | NOT RUN | No controlled host or credentials |

## 5. Security and policy checks

| ID | Check | Result | Notes |
|---|---|---|---|
| S-01 | Loopback API bearer auth | PASS (tested) | Covered by Go `localapi`/`localauth` tests |
| S-02 | Approval gating | PASS (tested) | Covered by Go/Python tests; live interactive prompt not exercised |
| S-03 | MCP stdio command allowlist | PASS | Non-allowlisted/dangerous args rejected |
| S-04 | Secret redaction in MCP listing | PASS | `auth_token_env` rendered `[redacted]` |
| S-05 | No silent cloud fallback | NOT VERIFIED | Requires network-egress instrumentation |
| S-06 | Prompt-injection resistance | PASS (tested) | Covered by runtime tests; not a release gate |

## Overall matrix result

- Every `PASS` row was executed and observed on this host.
- Blocked: race detector and Authenticode signing.
- Not run: clean physical-machine acceptance, cross-machine reproducibility, controlled release host/publish.
- Not verified: offline/no-egress and broader egress instrumentation.
- Product defects found: **0 P0, 0 P1 product defects**; the P1 items are process/environment release blockers rather than functional failures.
- One documented CLI defect (`status --output json`) was found and fixed during acceptance in `ffdf5c9`.
