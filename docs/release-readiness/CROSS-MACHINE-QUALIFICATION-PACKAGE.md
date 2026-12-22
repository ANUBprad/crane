# CRANE RC14 cross-machine qualification package

- **Status:** NOT RUN (no second clean Windows 10/11 x64 machine/VM available on this host)
- **Candidate:** `0.1.3-rc14`
- **Approved source commit for RC14 artifacts:** `ffdf5c93a57a86de9b20a3bde87df072868f82c7`
- **Current local branch head at evidence time:** `3aec78e` (local, not pushed) — RC14 artifacts themselves were built from `ffdf5c9`; do not rebuild over `build/release/0.1.3-rc14`.

This package is for an independent tester on a clean Windows 10/11 x64 machine. It does **not** mark cross-machine reproducibility or clean-machine acceptance as PASS.

## Prerequisites

- Windows 10 or Windows 11 x64 (record exact edition/build).
- PowerShell 5.1 and/or PowerShell 7 (`pwsh`).
- Go version matching `go.mod` (currently `go1.26.5`).
- Python 3.12.x available for build tooling (the packaged runtime is embedded; no system Python is required for installed CRANE).
- Git.
- No pre-existing CRANE install, no Python/Go/Node on PATH for the minimal acceptance pass (or run minimal-environment mode as documented).
- Network access only as needed to fetch source and the pinned Python embeddable runtime.

## Frozen RC14 artifacts (must not be modified)

| Artifact | SHA-256 | Size |
|---|---|---:|
| `crane-windows-x64-0.1.3-rc14.zip` | `a42e52e4c93c961bcf5d7f0952a16de480b1356858b77b1b25a04e4a64757576` | 35270072 |
| `install.ps1` | `76f0cdf47a32941c64b77655608ca568e9db5057e0a9960caae97449bad9e040` | 34028 |
| `uninstall.ps1` | `76c83c4ddf7fa44ee0d8e265cfb313544e79c0b5fdfba70cbc329bfb6f79d68c` | 9320 |
| `python-requirements.lock.txt` | `72efb5624110ba4fcb0c26988d914b260aab81af785e56ede296057d08a8640c` | 6140 |
| `sbom.cdx.json` | `5c3963659eb3c7a981222a8bb1d87d26bf17cebe2d68017e9c19bfd684251580` | 45343 |
| `release-manifest.json` | `85f64234a06ac736b77c13f74595298f36242ebdb0ea67143a99c9d6ea7599b0` | 1387 |
| `SHA256SUMS.txt` | `0504a9e911f90e5cbf336dab866770fcffbb8f345bc73a896eb63e13d4eed436` | 432 |

## 1) Verify frozen artifact hashes

```powershell
$dir = 'C:\path\to\build\release\0.1.3-rc14'
Get-ChildItem -LiteralPath $dir -File | Sort-Object Name | ForEach-Object {
  $h = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
  [pscustomobject]@{ SHA256=$h; Size=$_.Length; Name=$_.Name }
} | Format-Table -AutoSize

# Verify manifest-covered artifacts against SHA256SUMS.txt
Push-Location $dir
Get-Content .\SHA256SUMS.txt | ForEach-Object {
  $sha,$name = $_ -split '\s+',2
  $actual = (Get-FileHash -LiteralPath $name -Algorithm SHA256).Hash.ToLowerInvariant()
  if ($actual -eq $sha) { "OK  $name" } else { "MISMATCH  $name expected=$sha actual=$actual" }
}
Pop-Location
```

Expected: every file matches the table above; every `SHA256SUMS.txt` entry reports `OK`.

## 2) Cross-machine rebuild (separate output only)

Build from the exact RC14 source commit into a **new** temp output directory. Do not use or overwrite `build/release/0.1.3-rc14`.

```powershell
git fetch origin
git checkout --detach ffdf5c93a57a86de9b20a3bde87df072868f82c7
git status --short --branch

$embed = 'C:\path\to\python-3.12.7-embed-amd64.zip'   # verify SHA-256 before use
$out = Join-Path $env:TEMP 'crane-cross-machine-repro'
New-Item -ItemType Directory -Path $out -Force | Out-Null

pwsh -NoProfile -File .\scripts\build-release.ps1 -Version 0.1.3-rc14-crosscheck -OutputRoot $out -PythonEmbedZip $embed
```

Record the produced artifact hashes:

```powershell
Get-ChildItem -LiteralPath (Join-Path $out '0.1.3-rc14-crosscheck') -File | Sort-Object Name |
  ForEach-Object { [pscustomobject]@{ SHA256=(Get-FileHash $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant(); Size=$_.Length; Name=$_.Name } } |
  Format-Table -AutoSize
```

Compare against the frozen RC14 hashes. **Note:** if the version string is embedded in filenames/manifests, compare content-normalized equivalents only where appropriate; prefer rebuilding with the same version into a separate output root outside the frozen dir only after owner approval. If you cannot reproduce byte-identically, record all differing hashes and environment details.

## 3) Clean-machine acceptance

Run the existing harness in isolated temp roots. This uses its own temp LOCALAPPDATA/install roots.

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\acceptance-windows.ps1 -ReleaseRoot C:\path\to\build\release
# For a minimal no-toolchain PATH check:
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\acceptance-windows.ps1 -ReleaseRoot C:\path\to\build\release -MinimalEnvironment
```

Expected: `ACCEPTANCE RESULT: ALL ISOLATED CHECKS PASSED` and exit code `0`.

Also run a manual packaged smoke against RC14 in a fresh temp install root (never over an existing install):

```powershell
$root = Join-Path $env:TEMP ('crane-rc14-smoke-' + [guid]::NewGuid().ToString('N'))
$env:LOCALAPPDATA = Join-Path $root 'localappdata'
$env:CRANE_SKIP_PATH_UPDATE = '1'
$installRoot = Join-Path $root 'install'
New-Item -ItemType Directory -Path $env:LOCALAPPDATA -Force | Out-Null
pwsh -NoProfile -File .\build\release\0.1.3-rc14\install.ps1 -Action Install -ReleaseSource .\build\release\0.1.3-rc14 -InstallRoot $installRoot
& "$installRoot\bin\crane.cmd" --version
& "$installRoot\bin\crane.cmd" doctor --output json
& "$installRoot\bin\crane.cmd" start --timeout 60
& "$installRoot\bin\crane.cmd" status --output json
& "$installRoot\bin\crane.cmd" run "Reply with one short sentence." --output json
& "$installRoot\bin\crane.cmd" stop --timeout 30
& "$installRoot\bin\crane.cmd" uninstall
```

## 4) Result report template

Copy and fill this in your report:

```
Machine: Windows [10/11] [Edition] [Build] x64
Date:
Tester:
Source commit:
Go version:
Python version:
PowerShell versions:
Pre-existing CRANE/Python/Go/Node/Ollama on PATH: [yes/no]

Frozen RC14 hash verification: [PASS/FAIL]
Cross-machine rebuild performed: [YES/NO]
Cross-machine hash comparison: [PASS/FAIL/NOT RUN]
Acceptance harness (default): [PASS/FAIL/NOT RUN] exit code= log=
Acceptance harness (-MinimalEnvironment): [PASS/FAIL/NOT RUN] exit code= log=
RC14 packaged smoke: [PASS/FAIL/NOT RUN]
Restart/persistence observed: [PASS/FAIL/NOT RUN]
Uninstall preserved data by default: [PASS/FAIL/NOT RUN]

Unexpected network egress observed: [YES/NO/NOT VERIFIED]
Defender/SmartScreen observations:

Logs/artifacts attached:
Blockers:
```

## Constraints

- Do not overwrite `build/release/0.1.3-rc14`.
- Do not publish, tag, or sign artifacts.
- Do not treat checksum match as Authenticode publisher verification.
- Report actual command output; do not mark PASS without evidence.
