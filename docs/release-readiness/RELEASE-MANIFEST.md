# CRANE release manifest — 0.1.3-rc14

- **Status:** candidate, unsigned, not published
- **Release directory:** `build/release/0.1.3-rc14` (gitignored)
- **Commit:** `ffdf5c93a57a86de9b20a3bde87df072868f82c7`
- **Build date:** `2026-12-05T21:28:31+05:30`
- **Go:** `go1.26.5` windows/amd64
- **Python runtime:** CPython `3.12.7` embeddable (win_amd64)
- **OS/arch:** windows/x64
- **Signature:** `scheme=none`, `status=unverified` (no production certificate)

Built from a clean detached worktree at `ffdf5c9`, using the existing verified embed archive at `build/release/staging/python-3.12.7-embed-amd64.zip`. The uncommitted `crane/python_runtime/workflow_engine.py` change and all untracked scratch files were excluded.

## Artifacts

| Artifact | Kind | Size (bytes) | SHA-256 |
|---|---|---:|---|
| `crane-windows-x64-0.1.3-rc14.zip` | payload | 35,270,072 | `a42e52e4c93c961bcf5d7f0952a16de480b1356858b77b1b25a04e4a64757576` |
| `install.ps1` | installer | 34,028 | `76f0cdf47a32941c64b77655608ca568e9db5057e0a9960caae97449bad9e040` |
| `uninstall.ps1` | uninstaller | 9,320 | `76c83c4ddf7fa44ee0d8e265cfb313544e79c0b5fdfba70cbc329bfb6f79d68c` |
| `python-requirements.lock.txt` | dependency lock | 6,140 | `72efb5624110ba4fcb0c26988d914b260aab81af785e56ede296057d08a8640c` |
| `sbom.cdx.json` | SBOM | 45,343 | `5c3963659eb3c7a981222a8bb1d87d26bf17cebe2d68017e9c19bfd684251580` |
| `release-manifest.json` | manifest | 1,387 | `85f64234a06ac736b77c13f74595298f36242ebdb0ea67143a99c9d6ea7599b0` |
| `SHA256SUMS.txt` | checksums | 432 | `0504a9e911f90e5cbf336dab866770fcffbb8f345bc73a896eb63e13d4eed436` |

`SHA256SUMS.txt` covers the first five artifacts; all entries were verified against the manifest and the files on disk.

## Reproducibility

A second independent build of `0.1.3-rc14` into a separate temporary output root produced **byte-identical** content for all seven files:

```
MATCH crane-windows-x64-0.1.3-rc14.zip a42e52e4c93c961bcf5d7f0952a16de480b1356858b77b1b25a04e4a64757576
MATCH install.ps1                      76f0cdf47a32941c64b77655608ca568e9db5057e0a9960caae97449bad9e040
MATCH python-requirements.lock.txt     72efb5624110ba4fcb0c26988d914b260aab81af785e56ede296057d08a8640c
MATCH release-manifest.json            85f64234a06ac736b77c13f74595298f36242ebdb0ea67143a99c9d6ea7599b0
MATCH sbom.cdx.json                    5c3963659eb3c7a981222a8bb1d87d26bf17cebe2d68017e9c19bfd684251580
MATCH SHA256SUMS.txt                   0504a9e911f90e5cbf336dab866770fcffbb8f345bc73a896eb63e13d4eed436
MATCH uninstall.ps1                    76c83c4ddf7fa44ee0d8e265cfb313544e79c0b5fdfba70cbc329bfb6f79d68c
```

This is same-host reproducibility only; cross-machine reproducibility is `NOT RUN`.

## Install verification

Performed into a throwaway install root with a throwaway `LOCALAPPDATA`:

- Installer exit 0; active version pointer `0.1.3-rc14`.
- `crane --version`:
  `CRANE version: 0.1.3-rc14 (commit ffdf5c93a57a86de9b20a3bde87df072868f82c7, built 2026-12-05T21:28:31+05:30, go1.26.5)`
- `crane doctor --output json`: `packaged=true`, `runtime.python_version=3.12.7`, all required modules `true`, SQLite available; only `mcp_supervisor_unavailable` before the supervisor was started.
- `crane status --output json` with the supervisor running:
  `{"version":"1","supervisor":true,"runtime":{"available":true,"detail":"Python 3.12.7"},"persistence":true,"ready":true}`
- Local-provider task: `status=succeeded`, `execution_mode=deterministic_local`.
- `crane stop`: graceful exit; no listener on `127.0.0.1:8787`.
- Uninstaller: removed binaries/runtime/pointers; preserved `%LOCALAPPDATA%\CRANE\data\crane.db`.

## Non-claims

- Not signed; not publisher-verified.
- Not validated on a clean physical machine.
- Not published, tagged, or pushed.
- Not verified offline or egress-free.
