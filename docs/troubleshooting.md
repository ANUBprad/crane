# CRANE troubleshooting

Start with health output before changing configuration:

```powershell
crane doctor
crane doctor --output json
crane status
```

`doctor` works without a running supervisor and reports the active release, Python runtime, SQLite, MCP modules, workspace, Ollama state, and actionable issues. `status` requires a running supervisor.

## Supervisor will not start

Symptom: `local API port 8787 is unavailable` or `CRANE supervisor is not running`.

- Run `crane status` and `crane stop` before starting again.
- Check for an existing CRANE process before terminating anything:

  ```powershell
  Get-NetTCPConnection -LocalPort 8787 -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress,LocalPort,OwningProcess
  Get-Process -Name agent -ErrorAction SilentlyContinue |
    Select-Object Id,Path,StartTime
  ```

- Only stop a process whose path is under `%LOCALAPPDATA%\Programs\CRANE`. CRANE does not terminate unrelated processes.
- If `crane stop` times out, report it rather than killing arbitrary `agent.exe` processes.

`crane start` refuses to create a second supervisor on the fixed loopback port.

## Runtime or SQLite unavailable

Symptom: `doctor` reports Python runtime, SQLite, or MCP modules as unavailable.

- Reinstall from the same verified release directory.
- Confirm `%LOCALAPPDATA%\Programs\CRANE\versions\<version>\runtime\python\python.exe` exists.
- Confirm user data directories are writable:

  ```text
  %LOCALAPPDATA%\CRANE\config
  %LOCALAPPDATA%\CRANE\data
  %LOCALAPPDATA%\CRANE\auth
  ```

- Do not replace the private runtime with a system Python. Packaged installs prepend the private Python directory to child `PATH`.

## Configuration errors

Symptom: unsupported schema version, invalid provider, invalid `ollama_host`, or secret-like key rejected.

- Open `%LOCALAPPDATA%\CRANE\config\config.json`.
- Use `schema_version: 1`, `provider` of `local` or `ollama`, and an `http(s)` origin for `ollama_host`.
- Remove keys containing token, secret, password, credential, or API key terms; CRANE never stores credentials there.
- If a migration backup exists, inspect `%LOCALAPPDATA%\CRANE\config\config.json.bak`.
- After editing, restart: `crane stop` then `crane start`.

## Workspace rejected or wrong project targeted

Symptom: `invalid_workspace`, `workspace path must be absolute`, `workspace path is inaccessible`, or a task targets a different directory than expected.

- Run `crane workspace` from the intended project directory and compare the canonical path it prints.
- `crane run`, `crane create`, `crane chat`, and `crane task create` default to the caller's current directory. Pass `--workspace <dir>` when invoking from elsewhere.
- The local API requires an absolute workspace path because it has no caller working directory. The CLI resolves relative paths before submission.
- The path must exist, be a directory, and not be a filesystem root. Symlinks and junctions are resolved to their canonical target.
- Check `crane status <task-id>` or `crane tasks list --output json` for the workspace actually stored on the task.
- A queued task interrupted before its first checkpoint recovers its workspace from the durable task record. There is no global workspace setting; each task carries its own authorized directory.

## Ollama not reachable or no models

Symptom: `crane models` says Ollama is not reachable or lists no models.

- Install and start Ollama locally.
- Confirm `http://127.0.0.1:11434` responds.
- Pull a model explicitly, for example `ollama pull llama3.2:3b`. CRANE does not download weights.
- Check `OLLAMA_HOST` and `config.json`; explicit environment variables override config.
- A non-loopback `OLLAMA_HOST` requires `CRANE_ALLOW_REMOTE_OLLAMA=1`. Without it, CRANE fails closed.
- Check `CRANE_OLLAMA_CONNECT_TIMEOUT_SECONDS` and `CRANE_OLLAMA_INVOKE_TIMEOUT_SECONDS` if the endpoint is slow.

There is no hosted fallback. If Ollama is unavailable, use the deterministic `local` provider and avoid tasks that require autonomous tool use.

## MCP tools cannot be used autonomously

Symptom: `MCP tools are configured but the deterministic local provider cannot execute them autonomously`.

- This is expected when an MCP server is enabled while `CRANE_MODEL_PROVIDER=local`.
- Configure `provider: "ollama"` with a tool-capable local model, then restart the supervisor.
- Alternatively disable or remove the MCP server if you do not need autonomous tool use.

The built-in server is disabled on a fresh install because it includes network and code-execution tools.

## MCP server connect or discovery failure

Symptom: `crane mcp list` shows `status=error`, or a task reports a tool failure.

- Confirm the server is enabled.
- Check that the stdio command is allowed by `CRANE_MCP_ALLOWED_COMMANDS`.
- Check that arguments do not use forbidden inline-code flags.
- For HTTP servers, confirm the referenced auth-token variable exists in the supervisor environment; CRANE stores the variable name, not the value.
- For stdio servers, remember that `--env-from` copies values into the SQLite server record; use non-secret values only.
- For remote HTTP servers, confirm `--allow-remote-endpoint` and the egress decision.
- One failed server does not disable unrelated servers. Remove and re-add the failing registration after correcting configuration.

## Approval blocked

Symptom: a task waits for approval or reports an approval scope mismatch.

- Approvals are exact-action grants. A changed tool name, target, argument, or authorized workspace requires a new decision.
- Pending approvals persist across restart; they are not implicitly granted.
- Workflow tool calls inherit the task's durable workspace. Approval from a different workspace cannot authorize the same tool action there.
- Use the authenticated `/v1/mcp/approvals` API to list and decide requests.
- Do not approve based on tool descriptions or model output; those are untrusted data.

## Update or rollback failed

Symptom: update reports failure or the active version unexpectedly changes.

- The installer restores `current.txt` and clears the temporary rollback pointer when a post-switch health check fails.
- Check `previous.txt` under `%LOCALAPPDATA%\Programs\CRANE`.
- Retry with a verified release source; remote sources require `CRANE_ALLOW_REMOTE_RELEASE_SOURCE=1`.
- Check manifest hashes and `SHA256SUMS.txt`.
- See [upgrade-and-backup.md](upgrade-and-backup.md).

## PATH launcher not found

Symptom: `crane` is not recognized in a new terminal.

- Open a new terminal after install; PATH changes are per-user and not applied to existing sessions.
- Check the user PATH contains `%LOCALAPPDATA%\Programs\CRANE\bin`.
- The full path also works:

  ```powershell
  & "$env:LOCALAPPDATA\Programs\CRANE\bin\crane.cmd" version
  ```

## Uninstall cannot remove files

Symptom: uninstall warns that a CRANE process still holds an installed executable.

- Close the terminal that launched uninstall and retry.
- Ensure no CRANE supervisor is running: `crane stop`.
- Uninstall runs from a detached temporary copy so it can remove its own binaries.
- Data is preserved unless `--remove-data --confirm REMOVE-CRANE-DATA` is supplied.

## Security note

Never paste `crane api-token` output, MCP token values, or private task text into a bug report. Redact them first. CRANE rejects secret-like configuration keys and redacts secrets from logs and API responses, but shell history and copied output remain under your control.
