# CRANE release checklist

- **Checklist date:** 2026-12-05
- **Candidate:** `0.1.3-rc14`
- **Artifact commit:** `ffdf5c93a57a86de9b20a3bde87df072868f82c7`
- **Current decision:** **DO NOT PUBLISH YET**

A checked box means the item was executed and observed on this host. Unchecked items are blockers or not applicable to this environment.

## Build and integrity

- [x] Build from a clean worktree at the intended commit, excluding uncommitted changes
- [x] Use a fresh versioned output directory; do not overwrite a prior release
- [x] Build `agent.exe` with `-trimpath` and embedded version/commit/date
- [x] Package the pinned CPython 3.12.7 embeddable runtime
- [x] Install hashed, pinned Python dependencies (`--require-hashes --only-binary`)
- [x] Validate packaged runtime health and imports
- [x] Generate payload ZIP, installer, uninstaller, dependency lock, manifest, SBOM, checksums
- [x] Verify every `SHA256SUMS.txt` entry against the manifest
- [x] Reproduce the build same-host and confirm byte-identical artifacts
- [ ] Cross-machine reproducibility
- [ ] Verify on a network-isolated build host

## Signing and authenticity

- [ ] Acquire a production Authenticode code-signing certificate
- [ ] Sign `agent.exe` and installer artifacts
- [ ] Record the signing thumbprint and verification command in the manifest
- [ ] Verify publisher identity on a clean machine
- [ ] Document SmartScreen behavior for the signed build

The current manifest is explicit: `signature.scheme=none`, `signature.status=unverified`.

## Clean-machine acceptance

- [ ] Fresh Windows 10 x64 physical machine or VM
- [ ] Fresh Windows 11 x64 physical machine or VM
- [ ] No pre-existing Python, Go, Node, Ollama, or CRANE runtime
- [ ] Install from the built payload
- [ ] `crane --version`, `crane doctor`, `crane init`
- [ ] Supervisor start/status/stop and no orphan process
- [ ] Task submission, persistence, restart, and cancellation
- [ ] MCP stdio registration and connection
- [ ] MCP Streamable HTTP registration and connection against a controlled server
- [ ] Approval prompt grant and reject paths
- [ ] Upgrade and rollback from a prior signed release
- [ ] Uninstall preserves user data by default and removes data with `-RemoveData`
- [ ] Defender/SmartScreen observation recorded

## Security and privacy

- [x] Loopback API requires bearer authentication
- [x] MCP stdio allowlist rejects unapproved executables and dangerous arguments
- [x] MCP listing redacts secret-like environment values
- [ ] Verify no unexpected network egress with capture/instrumentation
- [ ] Verify no secrets in logs, events, diagnostics, or crash output on a clean machine
- [ ] Re-review approval policy for all consequential tools

## Documentation and evidence

- [x] Record acceptance evidence in `docs/release-readiness/`
- [x] Record known limitations and blocked items
- [x] Update stale CLI documentation behavior (status JSON routing fixed in `ffdf5c9`)
- [x] Stage only reviewed files; no broad staging
- [x] Commit validated logical changes
- [ ] Update public changelog/release notes
- [ ] Obtain release-owner approval

## Publication

- [ ] Choose controlled release host/domain
- [ ] Upload payload, installer, manifest, SBOM, and checksums
- [ ] Verify hosted artifacts match local hashes
- [ ] Publish release notes with correct limitations
- [ ] Tag the release
- [ ] Announce only after clean-machine and signing gates pass

## Promotion criteria

Promote `0.1.3-rc14` from candidate to publishable only when:

1. Artifacts are Authenticode-signed and publisher-verified.
2. Clean Windows 10 and Windows 11 x64 acceptance passes end-to-end.
3. The Go race detector has run clean on the supervisor and local API in CI or on a supported host.
4. Cross-machine reproducibility is demonstrated.
5. No unexpected network egress or secret leakage is observed.
6. Release-owner review is recorded.
