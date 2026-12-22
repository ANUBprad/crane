# CRANE RC14 qualification update (2026-12-22)

- **Date:** 2026-12-22
- **Host:** Windows 11 (OS build `10.0.26300.10075`) x64
- **Repository:** `C:\projects\crane`
- **Branch:** `main`
- **Local HEAD (after this update):** see final report / git log at execution time (`3aec78e` before this doc commit)
- **Base remote:** `origin/main` = `5b59f8fc8d2a2597be073d0baea57c97d0a90b40` (`5b59f8f`)
- **Divergence:** local ahead 7, remote ahead 0 (no divergence/rebase needed)
- **Frozen RC14 artifact commit:** `ffdf5c93a57a86de9b20a3bde87df072868f82c7` (unchanged)

This update records only verified results. No release was tagged or published. RC14 artifacts were not modified.

## 1. Repository state / divergence

Commands (observed):
- `git status --short --branch` → `main`, ahead of `origin/main`; local modified/untracked files preserved (see below).
- `git fetch origin` → exit 0.
- `git rev-list --left-right --count origin/main...main` → `0 5` before new commits; `0 7` after CI commits.
- `git log --oneline origin/main..main` / `main..origin/main` → local-only RC14 commits present; no remote-only commits.

The five reported RC14 commits are present and linear on top of `origin/main`:
`ad0e230`, `1940e8f`, `541d261`, `ffdf5c9`, `f84fd9e`.

Preserved (not staged): `crane/python_runtime/workflow_engine.py` (modified), `crane/supervisor/` (untracked), `crane/mcp_runtime/_init__.py`, logo PNGs, `fix_*.py`, `modify*.py`.

## 2. RC14 freeze verification (PASS)

`build/release/0.1.3-rc14` inspected; all seven files present. SHA-256/size/manifest verification:

| Artifact | Size | SHA-256 | Manifest/SHA256SUMS |
|---|---:|---|---|
| `crane-windows-x64-0.1.3-rc14.zip` | 35270072 | `a42e52e4c93c961bcf5d7f0952a16de480b1356858b77b1b25a04e4a64757576` | match |
| `install.ps1` | 34028 | `76f0cdf47a32941c64b77655608ca568e9db5057e0a9960caae97449bad9e040` | match |
| `uninstall.ps1` | 9320 | `76c83c4ddf7fa44ee0d8e265cfb313544e79c0b5fdfba70cbc329bfb6f79d68c` | match |
| `python-requirements.lock.txt` | 6140 | `72efb5624110ba4fcb0c26988d914b260aab81af785e56ede296057d08a8640c` | match |
| `sbom.cdx.json` | 45343 | `5c3963659eb3c7a981222a8bb1d87d26bf17cebe2d68017e9c19bfd684251580` | match |
| `release-manifest.json` | 1387 | `85f64234a06ac736b77c13f74595298f36242ebdb0ea67143a99c9d6ea7599b0` | present; signature `scheme=none/status=unverified` |
| `SHA256SUMS.txt` | 432 | `0504a9e911f90e5cbf336dab866770fcffbb8f345bc73a896eb63e13d4eed436` | present |

No RC14 files were modified, renamed, rebuilt, or regenerated.

## 3. CI Python failure — root cause and fix (FIXED LOCALLY / CI NOT RUN)

**Remote failure (observed):** GitHub Actions Windows CI run 109 / run ID `47271487089` (commit `5b59f8f`, `main`), job "Windows source and packaged smoke tests" failed.
- Link: https://github.com/ANUBprad/crane/actions/runs/47271487089
- Conclusion: `failure`
- Failure: `test_default_fastapi_manifest_is_sqlite_backed_and_validates` (`crane/python_runtime/test_generation.py`) failed because the generated validation command ran `python -m pytest -q` and got `No module named pytest`.
- Evidence: `Ran 183 tests in 28.973s`; `FAILED (failures=1, skipped=1)`.

**Root cause:** `windows-ci.yml` installed only `requirements.lock.txt` (production hashed lock, no pytest). The test uses `unittest`, but it executes the default validation command which invokes `sys.executable -m pytest -q`; pytest was not installed in the CI interpreter.

**Fix (commit `e936116`):**
- Added `requirements-test.txt` (pinned `pytest==9.2.0`, test-only; production `requirements.lock.txt` unchanged).
- Updated `.github/workflows/windows-ci.yml` to install `requirements-test.txt` after the locked production dependencies, before Python tests.

**Local validation (this host):**
- Affected test: `python -m unittest crane.python_runtime.test_generation.GenerationSafetyTests.test_default_fastapi_manifest_is_sqlite_backed_and_validates -v` → `Ran 1 test in 3.218s`, `OK`, exit 0.
- Python compile: `python -m compileall -q crane` → exit 0.
- Full Python suite (before fix, same host): `python -m unittest discover -s crane -p "test_*.py" -v` → `Ran 183 tests ... FAILED (failures=9, skipped=1)`, exit 1. Log: `C:\Users\ANUBHAV\AppData\Local\Temp\crane-py-full.log`.
- Root cause (all 9): MCP stdio integration tests hardcoded `command: "python"`. On this Windows host, `python` resolves to the broken Microsoft Store alias (`C:\Users\ANUBHAV\AppData\Local\Microsoft\WindowsApps\python.exe`) which emits "Python was not found..." and exits; MCP connect therefore failed (`mcp_connect_failed`), causing workflow/tool assertions to fail. Reproduced on clean detached worktree at HEAD (same 9 failures). This was a test portability/environment assumption defect (not an MCP product/runtime defect).
- Initial fix (commit `0e6cc33`): tests now use `sys.executable`. A first allowlist change used basename matching, which was rejected in pre-push security review as an executable path-substitution weakness.
- Security fix (commit `075a60e`): `crane/mcp_runtime/__init__.py` now enforces canonical executable identity. Bare allowlist entries remain PATH-resolved; path-like commands must resolve (including symlink/junction resolution) to an explicitly allowlisted executable identity, re-checked at launch against the server workspace cwd. Tests explicitly allowlist `sys.executable`. Regression coverage: `crane.mcp_runtime.test_manager.StdioAllowlistSecurityTest` (8 tests: explicit trusted path, relative path + launch re-check, disallowed executable, untrusted-directory basename, Windows `.exe` case variations, paths with spaces, junction/symlink resolution, PATH compatibility).
- Affected modules after fix: `python -m unittest crane.python_runtime.test_mcp_workflow crane.python_runtime.test_multi_mcp_orchestration` → `Ran 32 tests in 25.707s`, `OK`, exit 0.
- Security regression tests: `python -m unittest crane.mcp_runtime.test_manager.StdioAllowlistSecurityTest -v` → `Ran 8 tests in 0.480s`, `OK`, exit 0.
- Full Python suite after fix: `python -m compileall -q crane` exit 0; `python -m unittest discover -s crane -p "test_*.py" -v` → `Ran 191 tests in 41.824s`, `OK (skipped=1)`, exit 0.
- Desktop: `npm run typecheck` → exit 0; `npm run build` → exit 0.

## 4. Go validation (PASS) / race gate (NOT RUN locally)

Environment for Go runs: `CRANE_PYTHON`/`CRANE_PYTHON_HOME` set to real Python (avoids Windows Store python shim); stray untracked `crane/crane/supervisor/supervisor_test.go` quarantined and restored byte-identical (`6CB7B916...EEAE`).

- `go vet ./...` → exit 0 (with quarantine/restore).
- `go test ./... -count=1` → exit 0 (with quarantine/restore). Packages: `cmd/agent`, `internal/localclient`, `internal/runtimeenv`, `internal/workspace`, `localapi`, `localauth`, `mcpruntime`, `persistence`, `python_protocol`, `supervisor` all `ok`.

**Race detector (BLOCKED locally / CI job added, not executed):**
- Local: `CGO_ENABLED=0`; no gcc/clang/MSYS2/TDM-GCC. Race command not run.
- Fix: commit `3aec78e` added job `race` (`Go race detector`) to existing `.github/workflows/windows-ci.yml` on `ubuntu-24.04` with Go from `go.mod`, Python 3.12.7, locked deps, explicit `go env CGO_ENABLED` / `gcc --version` evidence, and exact command: `go test -race ./supervisor/... ./localapi/... ./mcpruntime/...`. Commit `075a60e` set job-level `CGO_ENABLED: "1"` so printed evidence matches the race step.
- Status: **NOT RUN** (no push/workflow execution). Do not mark PASS until the workflow succeeds.

## 5. Windows 11 acceptance on this host (PASS, not clean-machine)

Command (isolated temp install/data roots; release root read-only):
```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File scripts\acceptance-windows.ps1 -ReleaseRoot C:\projects\crane\build\release
```

Result: `ACCEPTANCE RESULT: ALL ISOLATED CHECKS PASSED`, exit code `0`.
Evidence log: `build/evidence/acceptance-windows11-host.log` (copied from temp).

Coverage observed by harness: install/init/doctor/version, durable task run/status/result, supervisor status/tasks list/mcp list/models/start/stop/restart, update/rollback with data preservation, uninstall preserve-data and explicit remove-data, tampered manifest/signature metadata rejection, tampered payload checksum rejection, SBOM/manifest/SHA256SUMS checks, unsupported OS/arch rejection, remote-source opt-in rejection, update failure rollback, user PATH add/remove restoration, workspace isolation (Unicode path, explicit workspace, JSON output, restart persistence, invalid root rejection). Minimal-environment PATH tool absence assertions also passed in harness.

This is **existing Windows 11 host** acceptance only (not clean-machine). No RC14 release artifacts were overwritten.

## 6. Cross-machine qualification (NOT RUN / BLOCKED)

- No second Windows 10/11 x64 VM/machine available (no Hyper-V VMs, no VirtualBox/QEMU, WSL only has stopped docker-desktop).
- Prepared: `docs/release-readiness/CROSS-MACHINE-QUALIFICATION-PACKAGE.md` with frozen hashes, rebuild commands, acceptance commands, and result template.

## 7. Authenticode signing readiness (BLOCKED)

- No code-signing certificates found in CurrentUser/LocalMachine "My" stores (public metadata only; no private key material accessed/exported). `certutil -user -store My` shows only self-signed trust certificates without code-signing EKU.
- `signtool.exe` is not on PATH but is present in the installed Windows SDK at `C:\Program Files (x86)\Windows Kits\10\bin\10.0.26100.0\x64\signtool.exe`.
- GitHub-hosted runner labels `crane-clean-win11`/`crane-clean-win10` are declared in `.github/workflows/clean-windows-acceptance.yml`; no registered self-hosted runners were visible via `gh api repos/ANUBprad/crane/actions/runners` (no runners or no permission).
- No approved signing script/process in repo; build manifest records `signature.scheme=none`, `status=unverified`.
- RC14 artifacts remain unsigned. No certificate was created/exported/used.

Required certificate acquisition/authorization checklist for release owner (not performed):
1. Acquire an approved production Authenticode code-signing certificate (OV/EV as required by the release owner), with code-signing EKU `1.3.6.1.5.5.7.3.3`, valid validity window, and full chain to a trusted root.
2. Confirm authorization/signing permissions for the CRANE release owner and designated signer; keep private keys protected (HSM/token/authorized signing service, no exported PFX unless explicitly permitted).
3. Stage **copies** only in a separate directory; never modify `build/release/0.1.3-rc14` or its manifest/hashes.
4. Sign with the Windows SDK `signtool.exe` (`sign /fd SHA256 /tr <approved RFC3161 timestamp URL> /td SHA256`) and verify with `Get-AuthenticodeSignature` plus chain/trust and timestamp checks.
5. Record signer subject, issuer, thumbprint, timestamp, verified signature status, and signed-copy hashes separately from the frozen unsigned candidate.

No certificate acquisition, signing, or private-key access/export was performed here.

## 8. Remaining release blockers

- **BLOCKED:** Race detector not executed (CI job added but not run; no local CGO toolchain). Local `go test -race ./supervisor/... ./localapi/... ./mcpruntime/...` cannot run with `CGO_ENABLED=0` and no gcc/clang/MSYS2/TDM-GCC.
- **BLOCKED:** Authenticode signing (no approved production certificate).
- **NOT RUN:** Clean physical Windows 10/11 x64 acceptance.
- **NOT RUN:** Cross-machine reproducibility.
- **NOT RUN:** Controlled release host/publish.
- **NOT VERIFIED:** Offline/no-egress instrumentation; live MCP Streamable HTTP against external servers; interactive approval prompt end-to-end on clean machine. Loopback MCP stdio and Streamable HTTP connect/discover/invoke are PASS in the Python integration suite.
- **Resolved (2026-12-22, post-update):** the 9 MCP workflow/orchestration Python failures were caused by tests hardcoding `python` (Windows Store alias on this host). Fixed by using `sys.executable` in tests and enforcing canonical executable identity in the stdio allowlist (`0e6cc33`, `075a60e`). Full suite now passes (`Ran 191 tests, OK (skipped=1)`, exit 0).

## 9. Commits created by this update

- `e936116` — `CI: install test Python dependencies for source validation`
- `3aec78e` — `CI: add race-enabled Go validation job`
- `8898126` — `Docs: record RC14 qualification update and cross-machine package`
- `0e6cc33` — `Tests: make MCP stdio integration tests deterministic on Windows`
- `c95a935` — `Docs: record full Python suite pass and signing toolchain findings`
- `075a60e` — `Security: enforce canonical executable identity in MCP stdio allowlist`

No push/tag/publish performed.