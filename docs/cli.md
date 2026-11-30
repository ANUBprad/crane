# CRANE CLI reference

`crane.cmd` is the stable installed launcher. It forwards to the active version's `agent.exe`. `agent.cmd` remains as a compatibility alias, so all examples also work with `agent`.

Run `crane --help` for the built-in summary. Commands return exit code `0` on success and `1` with a `CRANE: ...` message on stderr when they fail.

## Command overview

| Command | Purpose | Needs supervisor |
|---|---|---|
| `crane version` | Print version, commit, build date, and Go version. | No |
| `crane doctor [--output json]` | Report runtime, SQLite, MCP, Ollama, installation, and workspace health. | No |
| `crane workspace [path] [--output json]` | Show the current directory or validate an explicit workspace path. | No |
| `crane init [--output json]` | Create or migrate per-user config and run first-run checks. | No |
| `crane start [--timeout <seconds>]` | Start and wait for the supervisor; default timeout `30`. | Starts one |
| `crane stop [--timeout <seconds>]` | Gracefully shut down the supervisor; default timeout `15`. | Yes, if running |
| `crane status [--output json]` | Report supervisor, runtime, persistence, and readiness. | Yes |
| `crane models [--output json]` | List Ollama reachability and locally installed model names. | No |
| `crane mcp list [--output json]` | List registered MCP servers and tool counts. | Yes |
| `crane mcp add ...` | Register a stdio or Streamable HTTP MCP server. | Yes |
| `crane mcp remove <server-id>` | Remove one MCP server registration. | Yes |
| `crane tasks list [--output json]` | List persisted tasks. | Yes |
| `crane tasks show <task-id>` | Show persisted task status and detail. | Reads SQLite |
| `crane run "<task>" [--workspace <dir>] [--output json]` | Submit a task and follow progress; defaults to the current directory. | Starts one if needed |
| `crane create "<objective>" [--workspace <dir>]` | Generate a project in an authorized workspace; defaults to the current directory. | Starts one if needed |
| `crane chat [--workspace <dir>] [--list] [--resume <id>] [--history <id>] [--limit <n>]` | Start or resume a persistent conversation with an authorized workspace. | Starts one if needed |
| `crane status <task-id> [--output json]` | Report persisted task status. | Reads SQLite |
| `crane result <task-id> [--output json]` | Print a completed task result. | Reads SQLite |
| `crane cancel <task-id>` | Request task cancellation. | Yes |
| `crane auth <login\|status\|logout>` | Manage optional GitHub authentication. | Varies |
| `crane update -source <source> [-version <version>]` | Verify and install a newer release. | No |
| `crane uninstall [--remove-data --confirm REMOVE-CRANE-DATA]` | Remove binaries and PATH entry; optionally data. | No |

Commands supporting `--output json` emit one JSON object on stdout. Text output is the default.

## Supervisor lifecycle

```powershell
crane start
crane status
crane stop
```

`crane start` checks that `127.0.0.1:8787` is free before launching a detached supervisor, then waits for health. It reports `CRANE supervisor is already running.` if a healthy supervisor already owns the port; it does not start a duplicate. `crane stop` uses the authenticated `POST /v1/shutdown` route and waits for graceful exit. If the supervisor is already stopped, `crane stop` reports that fact and succeeds. `crane status` exits non-zero when no supervisor is running.

## Tasks

```powershell
crane run "Inspect the local workspace and report what changed"
crane tasks list
crane tasks show <task-id>
crane result <task-id>
crane cancel <task-id>
```

Task IDs are durable. `crane run` submits through the supervisor and follows events; `crane tasks show`, `crane result`, and `crane status <task-id>` read persisted SQLite state and can be used after the supervisor restarts.

## Workspace selection

`crane run`, `crane create`, `crane chat`, and `crane task create` bind each task to one authorized project directory. The default is the current directory; `--workspace <dir>` overrides it with an absolute or relative path. Relative paths are resolved from the caller's current directory. The path must exist, be a directory, and not be a filesystem root; symlinks and junctions are resolved to a canonical path before admission.

```powershell
cd 'C:\projects\My Project'
crane workspace
crane workspace 'D:\another project' --output json
crane run 'Inspect this project and report what changed'
crane run 'Inspect another project' --workspace 'D:\another project'
```

The resolved workspace is printed on submission, stored on the SQLite task record, shown by `crane status <task-id>` and `crane tasks list`, and reported by `crane doctor`. It survives supervisor restart and queued-task recovery. MCP approvals for consequential task actions are bound to this workspace, and stdio MCP servers start with this workspace as their working directory. The Python child process itself still starts under the private CRANE runtime directory; only generation, validation, and MCP subprocesses receive the workspace.

## MCP servers

```powershell
crane mcp list
crane mcp add --id demo --name Demo --transport stdio --command python --arg .\server.py
crane mcp remove demo
```

See [mcp-setup.md](mcp-setup.md) for HTTP servers, environment references, approval behavior, and enabling the built-in tools.

## Models and configuration

```powershell
crane init
crane models
crane doctor --output json
```

Configuration lives in `%LOCALAPPDATA%\CRANE\config\config.json`. See [configuration.md](configuration.md).

## Trusted local commands

```powershell
crane api-token
crane api-token --rotate
crane api-token --revoke
```

`api-token` is a trusted local integration boundary. Treat its stdout as a credential: do not log it, paste it into diagnostics, or pass it as a URL query parameter. CRANE never prints the token during normal CLI use.

## Update and uninstall

```powershell
crane update -source <release-directory-or-url> [-version <version>]
crane uninstall
crane uninstall --remove-data --confirm REMOVE-CRANE-DATA
```

These commands invoke the signed-by-hash PowerShell lifecycle scripts from the active installation. They require a packaged install. See [upgrade-and-backup.md](upgrade-and-backup.md).
