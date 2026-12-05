# CRANE known limitations and blockers

- **Date:** 2026-12-05
- **Candidate:** `0.1.3-rc14`
- **Artifact commit:** `ffdf5c93a57a86de9b20a3bde87df072868f82c7`

This file lists only limitations and blockers supported by evidence from this execution. Items that could not be executed are explicitly marked `BLOCKED` or `NOT RUN`.

## Release blockers (P1)

### L-01 — Artifacts are unsigned

- **Status:** BLOCKED (external)
- **Impact:** Users cannot verify publisher authenticity with Windows Authenticode; SmartScreen reputation is undefined.
- **Evidence:** `release-manifest.json` contains `"signature": {"scheme": "none", "status": "unverified"}`.
- **Resolution:** Acquire a production code-signing certificate, sign `agent.exe` and installer artifacts, and verify on a clean machine.

### L-02 — No clean physical Windows acceptance

- **Status:** NOT RUN
- **Impact:** Behavior on a machine without Python, Go, Node, Ollama, or a prior CRANE install is unproven for this candidate.
- **Evidence:** All acceptance ran on the development host with an isolated `LOCALAPPDATA` and install root.
- **Resolution:** Execute the checklist in [RELEASE-CHECKLIST.md](RELEASE-CHECKLIST.md) on fresh Windows 10 and Windows 11 x64 machines/VMs.

### L-03 — Race detector not run

- **Status:** BLOCKED (toolchain)
- **Impact:** The supervisor concurrency hardening is covered by deterministic regressions but not by Go's race detector.
- **Evidence:** `CGO_ENABLED=0`; no gcc/clang/MSYS2/TDM-GCC available on this host.
- **Resolution:** Run `go test -race ./supervisor/... ./localapi/... ./mcpruntime/...` in CI or on a host with a C toolchain, and record the result.

## Verification gaps (P2/P3)

### L-04 — Cross-machine reproducibility not demonstrated

- **Status:** NOT RUN
- **Impact:** Same-host builds are byte-identical; another machine may differ.
- **Evidence:** Two builds on this host produced identical hashes for all seven artifacts.
- **Resolution:** Rebuild on an independent host and compare `SHA256SUMS.txt`.

### L-05 — Offline/no-egress behavior not instrumented

- **Status:** NOT VERIFIED
- **Impact:** The build fetched Python wheels from PyPI; runtime model calls used loopback Ollama. No packet capture proves the absence of other egress.
- **Resolution:** Run a network-capture or firewall test for build and runtime paths and document allowed endpoints.

### L-06 — Streamable HTTP MCP connect/discover not exercised

- **Status:** NOT RUN
- **Impact:** HTTP server registration was verified, but connection and tool discovery against a live HTTP MCP server were not.
- **Evidence:** No HTTP MCP server was available; the CLI exposes registration, not connect/discover.
- **Resolution:** Exercise against a controlled HTTP MCP server and record approval/redaction behavior.

### L-07 — Interactive approval prompt not exercised live

- **Status:** NOT RUN (live)
- **Impact:** Approval gating is covered by Go/Python automated tests but the interactive CLI prompt + grant/reject flow was not driven end-to-end in this run.
- **Resolution:** Add a scripted approval grant and reject scenario to clean-machine acceptance.

### L-08 — Development host Python differs from target

- **Status:** MITIGATED
- **Impact:** The dev host has Python 3.14.3 while the project targets 3.12.x.
- **Mitigation:** The packaged release embeds Python 3.12.7 and its `doctor`/task paths were validated using that runtime.
- **Resolution:** Optionally pin a 3.12 development environment for parity.

## Repository hygiene findings (P3)

### L-09 — Stale untracked `crane/crane/supervisor` test

- **Status:** Excluded; left in place
- **Impact:** `go test ./...` fails as-is because this untracked test references removed symbols and wrong imports.
- **Mitigation:** Full validation quarantines the directory, runs the suite, then restores it byte-identical (SHA-256 `6CB7B916...EEAE`).
- **Resolution:** Owner decision to delete or repair. The file was not deleted by this program.

### L-10 — Stale `crane/mcp_runtime/_init__.py`

- **Status:** Excluded; left in place
- **Impact:** Single-underscore duplicate is not a valid Python module and is not referenced.
- **Resolution:** Owner decision to remove.

### L-11 — Other untracked scratch files

- **Status:** Preserved
- **Impact:** `fix_*.py`, `modify*.py`, unreferenced logo PNGs, and local backups remain untracked by design.
- **Resolution:** Owner cleanup if desired.

## Usability findings (P3)

### L-12 — Generic MCP rejection message

- **Status:** Open
- **Impact:** A dangerous stdio argument (for example `-c`) is correctly rejected, but the CLI reports only `local API: mcp_request_failed` without the specific rule.
- **Resolution:** Return a structured, non-secret reason code/message for allowlist and argument rejections.

### L-13 — Cancellation near startup reports unconfirmed failure

- **Status:** Expected behavior
- **Impact:** Cancelling during early startup records `failed` with `cancellation_unconfirmed` rather than `cancelled`.
- **Evidence:** `CancelTask` explicitly documents that an unconfirmed outcome is recorded as failed, not cancelled.
- **Resolution:** No change required; document in user-facing cancellation guidance if needed.

## Explicit non-claims

- CRANE is **not production-ready**.
- No release was published, tagged, or pushed.
- No Authenticode signature, clean-machine pass, cross-machine reproducibility, or controlled-host verification is claimed.
