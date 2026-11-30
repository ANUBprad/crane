# Installing CRANE on Windows

CRANE installs per user. It does not require administrator privileges, Docker, Redis, Go, Python, Node.js, or a source checkout. The executable is Go; the agent runtime is a private Python 3.12.7 embeddable runtime installed beside the active CRANE version.

## Supported target

- Windows 10 or Windows 11, x64
- Windows PowerShell 5.1 or PowerShell 7.x
- A user profile with a writable `%LOCALAPPDATA%`
- Optional: [Ollama](https://ollama.com/) for local model inference. CRANE does not bundle model weights or silently use a hosted provider.

## Release artifacts

A release directory contains:

```text
crane-windows-x64-<version>.zip
release-manifest.json
SHA256SUMS.txt
install.ps1
uninstall.ps1
python-requirements.lock.txt
sbom.cdx.json
```

Verify that the metadata is Windows x64 and that the hashes match before installing:

```powershell
$release = '.\build\release\0.1.2'
Get-Content -LiteralPath (Join-Path $release 'release-manifest.json')
Get-Content -LiteralPath (Join-Path $release 'SHA256SUMS.txt')
Get-FileHash -LiteralPath (Join-Path $release 'crane-windows-x64-0.1.2.zip') -Algorithm SHA256
```

Current manifests record `signature.scheme=none` and `signature.status=unverified`. SHA-256 checks detect corruption or tampering relative to the manifest; they do not prove publisher authenticity. Do not install from an untrusted source.

Remote `http(s)` release sources require an explicit opt-in:

```powershell
$env:CRANE_ALLOW_REMOTE_RELEASE_SOURCE = '1'
```

Without that variable, remote sources are rejected before download. A local directory such as `.\build\release\0.1.2` does not need the opt-in.

## Install

From the release directory:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 `
  -Action Install -ReleaseSource <release-directory-or-url>
```

The installer:

1. Validates platform, manifest, artifact hashes, and the SBOM.
2. Extracts the payload with path-traversal and reparse-point checks.
3. Verifies packaged Python health and required imports.
4. Stages the version under `%LOCALAPPDATA%\Programs\CRANE\versions\<version>`.
5. Adds `%LOCALAPPDATA%\Programs\CRANE\bin` to the user `PATH` unless path updates are explicitly skipped.

Open a new terminal after installation so the updated `PATH` is visible.

## Verify

```powershell
crane version
crane doctor
crane init
crane status
```

`crane version` reports the active installed version. `crane doctor` reports the active release, private Python runtime, SQLite, MCP modules, Ollama state, and any actionable issues. `crane init` creates or migrates the secret-free configuration template without overwriting an existing current-version config.

The compatibility launchers `agent.cmd` and `crane.cmd` both forward to the active `agent.exe`. New documentation uses `crane`.

## Installed layout

```text
%LOCALAPPDATA%\Programs\CRANE\
  bin\
    crane.cmd                       # stable user-facing launcher
    agent.cmd                       # compatibility launcher
    install.ps1
    uninstall.ps1
  versions\
    <version>\
      agent.exe
      install.json
      runtime\python\               # private CPython 3.12.7
      runtime\app\                  # CRANE Python application and dependencies
  current.txt                       # active version
  previous.txt                      # rollback target
  staging\                          # transient update work

%LOCALAPPDATA%\CRANE\
  config\config.json
  config\config.template.json
  data\crane.db
  auth\token.json                   # DPAPI-protected local API credential
  logs\
  mcp\
  tmp\
  cache\
```

Executables and data are deliberately separated. Updates and uninstall operate on the installation root; user data is preserved by default.

## Uninstall

```powershell
crane uninstall
```

This removes binaries, version pointers, and the CRANE `PATH` entry, while preserving `%LOCALAPPDATA%\CRANE`. Removing data requires an explicit, exact confirmation:

```powershell
crane uninstall --remove-data --confirm REMOVE-CRANE-DATA
```

See [upgrade-and-backup.md](upgrade-and-backup.md) before choosing data removal.

## Current limitations

- Clean physical Windows 10/11 x64 acceptance has not been completed. Isolated, minimal-`PATH` Windows acceptance has passed, but it is not a substitute for a clean physical machine.
- Artifacts are unsigned; no Authenticode publisher authenticity is claimed.
- No verified controlled official download host is claimed. Supply a release source you control.
