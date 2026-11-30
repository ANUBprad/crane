# CRANE configuration

CRANE uses a small, non-secret JSON configuration file. Credentials are never stored in this file.

## Paths

```text
%LOCALAPPDATA%\CRANE\config\config.json
%LOCALAPPDATA%\CRANE\config\config.template.json
%LOCALAPPDATA%\CRANE\config\config.json.bak
```

`crane init` creates the template and active config if missing. It never overwrites an existing current-version config. A legacy unversioned config is migrated to `schema_version: 1` and backed up to `config.json.bak` before the change. A config with a newer schema version is rejected rather than downgraded.

## File format

```json
{
  "schema_version": 1,
  "provider": "local",
  "model": "",
  "ollama_host": "http://127.0.0.1:11434"
}
```

| Field | Allowed values | Meaning |
|---|---|---|
| `schema_version` | `1` | On-disk configuration version. |
| `provider` | `local`, `ollama` | `local` is deterministic and offline; `ollama` uses a local Ollama endpoint. |
| `model` | string, may be empty | Ollama model name. Empty leaves the runtime default (`llama3.2:3b`) in effect. |
| `ollama_host` | `http(s)` origin | Ollama endpoint. No credentials, path, query, or fragment. Default `http://127.0.0.1:11434`. |

Secret-like keys are rejected recursively. Keys containing `token`, `secret`, `password`, `credential`, `api_key`, `apikey`, or similar terms are not allowed in `config.json`.

## Environment precedence

CRANE applies config values as **defaults only**:

- If an environment variable is already set, CRANE does not replace it.
- If it is unset or empty, the value from `config.json` is applied to child processes.

| Environment variable | Config source |
|---|---|
| `CRANE_MODEL_PROVIDER` | `provider` |
| `CRANE_MODEL` | `model`, when non-empty |
| `OLLAMA_HOST` | `ollama_host` |

Restart the supervisor after editing config:

```powershell
crane stop
crane start
```

## Ollama settings beyond the config file

These environment variables are not copied into `config.json` because they control runtime behavior or egress authorization:

| Variable | Purpose |
|---|---|
| `CRANE_OLLAMA_CONNECT_TIMEOUT_SECONDS` | Connectivity/model-list timeout; default `5`, maximum `30`. |
| `CRANE_OLLAMA_INVOKE_TIMEOUT_SECONDS` | Chat invocation timeout; default `180`, maximum `300`. |
| `CRANE_OLLAMA_NUM_CTX` | Context size passed as `num_ctx`; default `4096`, maximum `131072`. |
| `CRANE_ALLOW_REMOTE_OLLAMA` | Must be `1` to allow a non-loopback `OLLAMA_HOST`. Without it, remote endpoints fail explicitly. |

There is no silent hosted fallback. An unsupported provider, unreachable Ollama, or missing model fails with an actionable error.

## MCP and runtime variables

| Variable | Purpose |
|---|---|
| `CRANE_MCP_ALLOWED_COMMANDS` | Comma-separated stdio executable allowlist; default `python,pythonw,node`. |
| `CRANE_PYTHON` | Development override for the Python executable. Packaged installs prefer the private runtime automatically. |
| `CRANE_PYTHON_HOME` | Development override for the Python child working directory. |
| `CRANE_INSTALL_ROOT` | Overrides the discovered install root. Mainly used by lifecycle scripts and tests. |
| `CRANE_RELEASE_SOURCE` | Default release source for `crane update`. |
| `CRANE_ALLOW_REMOTE_RELEASE_SOURCE` | Must be `1` before an `http(s)` release source is accepted. |
| `CRANE_SKIP_PATH_UPDATE` | Test-only installer switch; do not set for normal installs. |

MCP server registration is stored in SQLite, not in `config.json`. stdio `--env-from` copies environment values into that record, so use it for non-secret configuration only; HTTP `--auth-token-env` stores only the variable name. See [mcp-setup.md](mcp-setup.md).

## Checking the result

```powershell
crane doctor --output json
crane models --output json
```

These commands report provider, configured model, Ollama reachability, and available model names without exposing credentials.
