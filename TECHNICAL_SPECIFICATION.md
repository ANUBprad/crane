# CRANE — Technical Specification

## Technology choices

| Area | Technology | Responsibility |
|---|---|---|
| CLI/supervisor | Go | Executable, lifecycle, process control, API |
| Agent runtime | Python | Agent execution |
| Model/tool abstraction | LangChain | Providers, tool interfaces, structured outputs |
| Workflow orchestration | LangGraph | Stateful graph execution, routing, retries, checkpoints |
| Tool protocol | MCP | Dynamic local/remote tool integration |
| Persistence | SQLite | Local durable state |
| Local model runtime | Ollama initially | Optional local inference |
| Distribution | Go executable + packaged Python runtime/dependencies | Standalone Windows CLI |

Use maintained SDKs/adapters where practical, including the Python MCP SDK and LangChain MCP adapters. Pin and audit dependencies. Do not implement MCP protocol behavior from scratch unless a documented gap requires it.

## Runtime process model

- `crane.cmd` is the stable user-facing launcher; `agent.cmd` and `agent.exe` remain compatibility entry points.
- The Go supervisor owns background execution and the fixed loopback API. CLI commands use that API or the SQLite store instead of creating a second management path.
- Python is packaged as an application runtime; system Python is not a user prerequisite. The private Python directory is prepended to child `PATH`.
- Runtime ownership, health checks, graceful shutdown and stale-process handling are explicit. `crane start` refuses duplicate supervisors; `crane stop` uses authenticated `POST /v1/shutdown`.
- Installation is per-user and does not require administrator privileges.

Implemented packaged behavior: `crane` commands and `agent`/`agent serve` start the supervisor and the fixed `127.0.0.1:8787` API. Health uses a bounded Python probe, with `CRANE_PYTHON` and `CRANE_PYTHON_HOME` overrides for development. The private runtime is delivered in versioned release payloads.

## MCP behavior

Initial transports:
- **stdio:** start and supervise a configured local MCP server process.
- **Streamable HTTP:** connect to a configured HTTP endpoint.

Requirements:
- Dynamic add/update/remove/enable/disable.
- Connection and request timeouts.
- Tool discovery and schema validation.
- Namespacing to prevent tool-name collisions.
- Per-server health and failure isolation.
- Bounded reconnection and safe shutdown.
- Secret references rather than secrets in logs/config exports.
- Explicit trust level and tool permissions.
- No trust escalation based on tool descriptions or server metadata.

## Agent workflow

LangGraph is the workflow engine; LangChain provides model and tool abstractions.

Keep the initial graph focused:
1. Accept and normalize task.
2. Load policy and authorized tools.
3. Plan/select the next bounded action.
4. Request approval when policy requires it.
5. Execute an authorized tool or produce a response.
6. Evaluate and continue/finish under explicit limits.
7. Persist final result and execution summary.

Required controls: maximum graph steps, maximum wall-clock execution time, per-tool timeout, bounded retry count/backoff, maximum concurrent tasks, cancellation propagation, context/token budgets where supported, checkpoint boundaries and handling for ambiguous or failed tool results.

Do not promise deterministic outcomes from LLM planning. Deterministic guarantees belong in policy enforcement, lifecycle, budgets, persistence and protocol validation.

## Provider and data-egress policy

- Local providers are preferred for offline/private workflows.
- Hosted providers are optional and must be explicitly configured.
- Never silently fall back from local inference to a hosted provider.
- Enforce configured data-egress policy before sending user content to hosted providers.
- Source credentials from secure local storage or environment variables.
- Report provider unavailability clearly.

## Persistence

SQLite is the default. Use transactions for lifecycle transitions and versioned migrations.

Minimum logical records: tasks, task events, checkpoint references, MCP server configuration, approvals, artifacts and schema migrations.

Store large artifacts in CRANE-managed files when appropriate. Validate managed paths against traversal and unintended external locations.

## Desktop client boundary

The optional desktop application is located at `apps/desktop` and uses Electron + React/TypeScript. Electron main-process privileges are isolated from the renderer. Context isolation, sandboxing and web security are enabled; Node integration is disabled. The preload bridge exposes only `getAppInfo`, `getHealth`, `getTasks`, `getTask`, `submitTask`, `cancelTask` and `subscribeTaskEvents`. The renderer cannot read SQLite, access arbitrary filesystem paths, launch shell commands, receive the installation token, or issue arbitrary HTTP requests. Event subscriptions are stream-ID bound and unsubscribed when their channel is destroyed.

The main process reads the protected token through the trusted `agent api-token` command, caches it in memory, retries once with a fresh token after `401`, and calls only the fixed loopback API. The desktop client reports real health, persisted tasks, task details, submission/cancellation outcomes, replayable live events, and explicit disconnected/recovering/error states; it never invents runtime status. The backend API exposes MCP management and approval routes, but the desktop renderer does not yet provide MCP management screens. Do not add a cloud relay or telemetry path.

## Local API and IPC

Implemented v1 behavior:

- The API binds only to `127.0.0.1:8787`. Host configuration and all-interface binding are rejected.
- Requests require an `Authorization: Bearer <token>` header. The 256-bit token is stored on Windows with DPAPI and verified in constant time.
- Protected token state is reloaded on every request, so CLI rotation or revocation affects a running server immediately.
- Methods, query strings, bodies, transfer encodings, IDs, and paths are validated per endpoint. Bodies over 1 MiB and task inputs over 64 KiB are rejected.
- Task admission accepts a strict JSON object `{"id":"...","input":"..."}` with a safe 1–200 character ID and a non-empty input up to 64 KiB. Duplicate IDs are rejected before any task record is created.
- Cancellation accepts no query string or body and returns the supervisor-confirmed terminal task record.
- Normal responses are JSON with `Content-Type: application/json` and `X-Content-Type-Options: nosniff`. Success uses `{"data":...}`; errors use `{"error":{"code":"...","message":"..."}}`.
- Errors use stable codes such as `unauthorized`, `bad_request`, `method_not_allowed`, `not_found`, `request_too_large`, `persistence_unavailable`, `task_already_exists`, `task_control_unavailable`, `task_admission_unavailable`, `task_cancel_unavailable`, `event_stream_unavailable` and `streaming_unavailable`.
- `POST /v1/shutdown` is authenticated and single-use per server instance; it calls the supervisor-owned graceful shutdown path. HTTP liveness alone never reports readiness.

Implemented endpoint groups:

| Method | Path | Result |
|---|---|---|
| `GET` | `/v1/health` | API version, supervisor state, separate Python runtime probe, persistence health and overall readiness |
| `GET` | `/v1/tasks` | Real persisted task records and count |
| `GET` | `/v1/tasks/{id}` | One real persisted task record |
| `POST` | `/v1/tasks` | Durable admission; `201` with the queued task, or `409` on duplicate ID |
| `POST` | `/v1/tasks/{id}/cancel` | Supervisor-confirmed cancellation result |
| `GET` | `/v1/tasks/{id}/events?cursor=<id>` | Authenticated SSE snapshot followed by persisted/live events; also accepts `Last-Event-ID` |
| `POST` | `/v1/shutdown` | Single-use graceful supervisor shutdown |
| `GET`, `POST`, `PATCH`, `DELETE` | `/v1/mcp/status`, `/v1/mcp/servers`, `/v1/mcp/servers/{id}[/connect\|/disconnect\|/discover\|/tools]`, `/v1/mcp/invoke`, `/v1/mcp/invocations`, `/v1/mcp/approvals`, `/v1/mcp/approvals/{id}` | MCP status, registration, enable/disable, connect/discover, tools, invocation, durable records, and exact-action approval decisions |

Disconnecting an event stream never cancels a task. Replaying with a cursor returns only event IDs greater than the cursor. Raw task input is deliberately omitted from task responses. MCP responses expose environment key names only, never values. Do not treat CORS as access control.

## CLI contract (implemented)

```text
crane version
crane doctor [--output text|json]
crane init [--output text|json]
crane start [--timeout <seconds>]
crane stop [--timeout <seconds>]
crane status [--output text|json]
crane models [--output text|json]
crane mcp list [--output text|json]
crane mcp add --id <id> --transport stdio|streamable_http ...
crane mcp remove <server-id>
crane tasks list [--output text|json]
crane tasks show <task-id>
crane run <task> [--output text|json]
crane create <objective> --workspace <dir>
crane chat [--list|--resume <id>|--history <id>] [--limit <n>]
crane status <task-id> [--output text|json]
crane result <task-id> [--output text|json]
crane cancel <task-id>
crane auth <login|status|logout>
crane api-token [--rotate|--revoke]
crane task create --id <id> --input <text>
crane update -source <dir-or-url> [-version <version>]
crane uninstall [--remove-data --confirm REMOVE-CRANE-DATA]
```

`agent` accepts the same command set for compatibility. Commands exit `0` on success and `1` with a `CRANE: ...` stderr message on failure. `crane status` without a task ID exits non-zero when no supervisor is running. See [docs/cli.md](docs/cli.md).

## Configuration layout

Installed binaries and user data are separate:

```text
%LOCALAPPDATA%\\Programs\\CRANE\\
  bin\\crane.cmd, bin\\agent.cmd
  versions\\<version>\\agent.exe, install.json, runtime\\
  current.txt, previous.txt, staging\\

%LOCALAPPDATA%\\CRANE\\
  config\\config.json             # non-secret schema_version/provider/model/ollama_host
  config\\config.template.json
  config\\config.json.bak         # written only when migrating a legacy config
  data\\crane.db                  # SQLite task, MCP, approval and checkpoint state
  auth\\token.json                # DPAPI-protected token blob and revoked token hashes
  logs\\
  mcp\\
  tmp\\
  cache\\
```

`crane init` creates the template and active config, never overwrites a current-version config, and rejects future schema versions. Secret-like config keys are rejected recursively. Explicit environment variables override config defaults. The installation token uses Windows DPAPI; never store raw secrets in ordinary config files. See [docs/configuration.md](docs/configuration.md).

Python runtime environment:

| Variable | Purpose |
|---|---|
| `CRANE_PYTHON_HOME` | Repository/runtime root used when spawning Python children |
| `CRANE_PYTHON` | Explicit Python executable override |
| `CRANE_MODEL_PROVIDER` | `local` (default, deterministic offline facts) or `ollama` |
| `CRANE_MODEL` | Ollama model name when the provider is `ollama`; defaults to `llama3.2:3b` when unset, while an explicitly empty value is an error |
| `OLLAMA_HOST` | Optional explicit Ollama base URL; defaults to `http://127.0.0.1:11434`; no implicit hosted endpoint |
| `CRANE_OLLAMA_CONNECT_TIMEOUT_SECONDS` | Ollama connectivity/model-list timeout; default `5`, maximum `30` |
| `CRANE_OLLAMA_INVOKE_TIMEOUT_SECONDS` | Ollama chat invocation timeout; default `180`, maximum `300` |
| `CRANE_OLLAMA_NUM_CTX` | Context size passed to `ChatOllama` as `num_ctx`; default `4096`, maximum `131072` |
| `CRANE_ALLOW_REMOTE_OLLAMA` | Must be truthy to authorize a non-loopback `OLLAMA_HOST`; task text is never sent to a remote endpoint implicitly |
| `CRANE_MCP_ALLOWED_COMMANDS` | Comma-separated stdio executable allowlist; default `python,pythonw,node` |
| `CRANE_INSTALL_ROOT` | Install root override used by lifecycle scripts and tests |
| `CRANE_RELEASE_SOURCE` | Default release source for `crane update` |
| `CRANE_ALLOW_REMOTE_RELEASE_SOURCE` | Must be `1` before an `http(s)` release source is accepted |

## Error model

Errors should carry a stable code, component, safe task/server/tool context, retryability, concise user-facing message and diagnostic reference. Do not expose secrets or unsanitized stack traces in normal output.
