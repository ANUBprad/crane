# CRANE quick start

This guide assumes CRANE is installed on Windows x64 and `crane` is on your `PATH`. If not, see [installation.md](installation.md).

## 1. Initialize and check the installation

```powershell
crane init
crane doctor
```

`crane init` creates `%LOCALAPPDATA%\CRANE\config\config.json` from a secret-free template, or safely migrates a legacy config. It reports platform, runtime availability, Ollama state, and data paths. `crane doctor` performs the same health checks without changing configuration.

A healthy basic installation shows the active release, Python runtime, SQLite, and MCP modules as available. Ollama may be unavailable if you only use the deterministic local provider.

## 2. Start the supervisor

```powershell
crane start
crane status
```

`crane start` launches a detached supervisor and waits for the authenticated loopback API at `127.0.0.1:8787` to become healthy. It refuses to start a duplicate supervisor if the port is already held. `crane status` reports supervisor, runtime, persistence, and readiness state.

## 3. Choose a workspace and submit a task

```powershell
cd 'C:\path\to\your\project'
crane workspace
crane run "Inspect this project and report what changed"
```

The command prints the resolved workspace and a durable task ID. The task keeps running after the terminal exits. `crane run` uses the current directory by default; pass `--workspace <dir>` to target another existing project directory. Paths are canonicalized before admission, and the result is stored on the task for later inspection and recovery.

```powershell
crane tasks list
crane status <task-id>
crane result <task-id>
```

Use `crane tasks show <task-id>` as an alias for persisted task status. `crane result` prints the stored terminal result, not a regenerated answer.

## 4. Optional: local models and tools

```powershell
crane models
```

This reports the configured provider, Ollama endpoint, configured model, reachability, and locally installed model names. It does not download models.

To use Ollama, install and start Ollama locally, pull a model, then set the provider in `%LOCALAPPDATA%\CRANE\config\config.json`:

```json
{
  "schema_version": 1,
  "provider": "ollama",
  "model": "llama3.2:3b",
  "ollama_host": "http://127.0.0.1:11434"
}
```

Restart the supervisor after changing configuration:

```powershell
crane stop
crane start
```

The default `local` provider returns deterministic workflow facts and does not invoke tools autonomously. If MCP tools are enabled, CRANE requires `CRANE_MODEL_PROVIDER=ollama` with a tool-capable local model; it will not silently use a hosted model. See [configuration.md](configuration.md) and [mcp-setup.md](mcp-setup.md).

## 5. Stop the supervisor

```powershell
crane stop
```

`crane stop` requests graceful shutdown through the authenticated local API and waits for the supervisor to exit. It does not kill unrelated processes.

## Common variants

```powershell
crane version
crane doctor --output json
crane workspace --output json
crane start --timeout 60
crane stop --timeout 30
crane run "task text" --output json
crane mcp list
crane tasks list --output json
crane update -source <release-directory-or-url> -version <version>
crane uninstall
```

The compatibility command name `agent` accepts the same commands. For example, `agent run "task"` and `crane run "task"` are equivalent.
