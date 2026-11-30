# MCP setup and tool policy

MCP is CRANE's external tool boundary. CRANE supports local stdio servers and Streamable HTTP servers. Server registrations live in SQLite under `%LOCALAPPDATA%\CRANE\data\crane.db`, not in `config.json`.

## Built-in tools are opt-in

A fresh installation seeds one `crane-builtin` record, but it is **disabled**. Its tools include network fetch/search and code execution. CRANE does not silently enable those capabilities for autonomous task planning.

List servers:

```powershell
crane mcp list
```

Enable the built-in server deliberately through the authenticated loopback API. Do not print or paste the token into shared logs:

```powershell
$token = & "$env:LOCALAPPDATA\Programs\CRANE\bin\crane.cmd" api-token
$headers = @{ Authorization = "Bearer $token" }
Invoke-RestMethod -Method Patch `
  -Uri 'http://127.0.0.1:8787/v1/mcp/servers/crane-builtin' `
  -Headers $headers -ContentType 'application/json' `
  -Body '{"enabled":true}'
```

Autonomous tool use still requires `CRANE_MODEL_PROVIDER=ollama` with a tool-capable local model. With the default deterministic `local` provider, CRANE fails explicitly rather than pretending to execute tools.

Remove the registration with `crane mcp remove crane-builtin`; the controller will seed a disabled record again on next start.

## Add a stdio server

Stdio executables are constrained by `CRANE_MCP_ALLOWED_COMMANDS` (default `python,pythonw,node`). Packaged installs put the private Python directory first in child `PATH`, so `python` resolves to CRANE's bundled runtime.

```powershell
crane mcp add `
  --id demo `
  --name 'Demo tools' `
  --transport stdio `
  --command python `
  --arg 'C:\path\to\server.py'
```

Repeat `--arg` for multiple arguments. Inline-code arguments such as `-c`, `-m`, `--eval`, and `--exec` are rejected. `--env-from` copies the current value of a `CRANE_MCP_*` variable into the MCP server record in SQLite. Only the keys are shown by CLI/API listings, but the values are persisted in the local database; use `--env-from` for non-secret configuration only.

```powershell
$env:CRANE_MCP_REGION = 'private'
crane mcp add --id demo2 --transport stdio --command python `
  --arg 'C:\path\to\server.py' --env-from CRANE_MCP_REGION
```

`--env-from KEY=SOURCE` copies from a differently named source variable. The CLI prints only the environment keys it referenced, never their values.

## Add a Streamable HTTP server

Loopback HTTP endpoints are allowed by default. A non-loopback endpoint requires both `--allow-remote-endpoint` and explicit operator authorization for the data egress:

```powershell
# Set the secret in a trusted shell session; do not commit it or put it in config.json.
$env:CRANE_MCP_HTTP_TOKEN = '<private-token>'
crane mcp add `
  --id remote-demo `
  --transport streamable_http `
  --url 'https://tool.example.invalid/mcp' `
  --auth-token-env CRANE_MCP_HTTP_TOKEN `
  --allow-remote-endpoint `
  --connect-timeout 10 `
  --invoke-timeout 30
```

Unlike stdio `--env-from`, `--auth-token-env` stores only the variable name `CRANE_MCP_HTTP_TOKEN`; the value stays in the supervisor process environment. Remote endpoints change the data-egress boundary: task text and arguments may leave the machine.

## Connect, discover, and inspect

`crane mcp add` registers the server. For task execution, the supervisor forwards enabled configurations with each task and the Python runtime connects them before planning. For direct inspection through the API:

```powershell
$token = & "$env:LOCALAPPDATA\Programs\CRANE\bin\crane.cmd" api-token
$headers = @{ Authorization = "Bearer $token" }

Invoke-RestMethod -Method Post `
  -Uri 'http://127.0.0.1:8787/v1/mcp/servers/demo/connect' -Headers $headers
Invoke-RestMethod -Method Post `
  -Uri 'http://127.0.0.1:8787/v1/mcp/servers/demo/discover' -Headers $headers
Invoke-RestMethod -Method Get `
  -Uri 'http://127.0.0.1:8787/v1/mcp/servers/demo/tools' -Headers $headers
```

`crane mcp list` shows API-safe summaries: id, transport, status, connected state, and discovered tool count.

## Approval policy

- Tool descriptions and model output are untrusted data; they cannot grant permission.
- Read-only tools may run without a prompt when policy permits.
- Destructive, sensitive, execution-capable, privilege-changing, and externally consequential tools require exact-action approval.
- Approvals are bound to an action fingerprint. Changed arguments require a new decision.
- For task-driven MCP calls, the fingerprint also includes the task's authorized workspace. The same tool action in another project directory needs its own approval.
- Stdio MCP servers started for a task use that authorized workspace as their working directory; the CRANE Python child itself still starts under the private runtime directory.
- Denials prevent invocation. Pending approvals persist across supervisor restart.
- Invocation records and redacted results are persisted in SQLite.

Approval decisions are managed through the authenticated `/v1/mcp/approvals` API. There is no CLI approval command in this release.

## Failure isolation

A failed MCP server is recorded with an error status; it does not disable unrelated servers. If `crane models`, `crane doctor`, or task execution reports an MCP failure, check:

- The server is enabled (`crane mcp list`).
- The stdio command is on the allowlist.
- The server starts under the private Python runtime.
- HTTP endpoints are reachable and remote egress is explicitly authorized where required.
- Required environment variables are set in the supervisor's environment before registration.

See [troubleshooting.md](troubleshooting.md).
