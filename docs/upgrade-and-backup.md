# Upgrade, rollback, and backup

CRANE separates installed binaries from user data so upgrades do not overwrite configuration, SQLite state, credentials, or logs.

## Paths that matter

```text
Binaries: %LOCALAPPDATA%\Programs\CRANE\
  versions\<version>\
  current.txt
  previous.txt

User data: %LOCALAPPDATA%\CRANE\
  config\
  data\crane.db
  auth\token.json
  logs\
  mcp\
  tmp\
  cache\
```

`current.txt` selects the active version; `previous.txt` is the rollback target. `crane.cmd` follows `current.txt`, so the `crane` command always invokes the active release.

## Verify the new release

Before updating, verify the source release directory:

```powershell
$release = '.\build\release\0.1.2'
Get-Content -LiteralPath (Join-Path $release 'release-manifest.json')
Get-Content -LiteralPath (Join-Path $release 'SHA256SUMS.txt')
Get-FileHash -LiteralPath (Join-Path $release 'crane-windows-x64-0.1.2.zip') -Algorithm SHA256
```

Current releases are unsigned (`signature.scheme=none`, `signature.status=unverified`). Hashes verify integrity relative to the manifest, not publisher authenticity.

Remote `http(s)` sources require explicit opt-in:

```powershell
$env:CRANE_RELEASE_SOURCE = '<controlled-release-url>'
$env:CRANE_ALLOW_REMOTE_RELEASE_SOURCE = '1'
```

## Back up before upgrading

A simple, consistent backup is to stop the supervisor and copy the user data root:

```powershell
crane stop
$backup = Join-Path $env:USERPROFILE ("crane-backup-" + (Get-Date -Format yyyyMMdd-HHmmss))
Copy-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'CRANE') -Destination $backup -Recurse
```

Include `config\config.json`, `data\crane.db`, `auth\token.json`, and any MCP or log data you need. `token.json` is DPAPI-protected for the current Windows user and machine; copying it to another user or machine will not make it usable.

If a database is in use, stop the supervisor first. Do not copy only `crane.db` while tasks are actively writing.

## Upgrade

```powershell
crane update -source <release-directory-or-url> [-version <version>]
```

The CLI invokes the installed PowerShell updater. It:

1. Revalidates manifest, hashes, platform metadata, and SBOM.
2. Stages the new version.
3. Switches `current.txt` and records the old version in `previous.txt`.
4. Runs packaged health checks and `crane doctor`.
5. Restores the previous pointer and clears the temporary rollback pointer if activation fails.

User data under `%LOCALAPPDATA%\CRANE` is not replaced. Task history, approvals, MCP registrations, and the protected API token remain in place. Downgrades are rejected.

After upgrade, verify:

```powershell
crane version
crane doctor
crane status
crane tasks list
```

## Rollback

From an installed CRANE:

```powershell
& "$env:LOCALAPPDATA\Programs\CRANE\bin\install.ps1" -Action Rollback
```

Rollback restores the previous binaries without changing user data and keeps the newer version available for forward recovery. Verify with `crane version`, `crane doctor`, and `crane tasks list`.

## Configuration migration

`crane init` migrates an unversioned `config.json` to `schema_version: 1`. Before rewriting the file, it saves the original as:

```text
%LOCALAPPDATA%\CRANE\config\config.json.bak
```

Existing current-version configs are preserved. Unknown future schema versions are rejected; restore the backup or upgrade CRANE rather than editing the version blindly.

## Restoring a backup

1. Stop CRANE: `crane stop`.
2. Move aside the current data root if you want to preserve it:

   ```powershell
   $data = Join-Path $env:LOCALAPPDATA 'CRANE'
   Rename-Item -LiteralPath $data -NewName 'CRANE.pre-restore'
   ```

3. Copy the backup directory back to `$data`.
4. Run `crane doctor` and `crane tasks list`.

Do not restore an `auth\token.json` from a different Windows user or machine; DPAPI binding will prevent decryption. Use `crane api-token --rotate` from a trusted local session if token state is unusable.

## Uninstall and data removal

Default uninstall preserves user data:

```powershell
crane uninstall
```

It removes binaries, version pointers, and the CRANE user PATH entry. Data removal requires exact confirmation:

```powershell
crane uninstall --remove-data --confirm REMOVE-CRANE-DATA
```

That removes the CRANE-managed `config`, `data`, `auth`, `logs`, `mcp`, `tmp`, and `cache` directories under `%LOCALAPPDATA%\CRANE`. There is no undo; back up first.

## Known limits

- Update/rollback acceptance is isolated Windows evidence, not clean physical Windows 10/11 evidence.
- Config migration is covered by tests; packaged upgrade from historical releases with older database schemas is not proven.
- Artifacts are unsigned, so integrity verification is not publisher authenticity.
