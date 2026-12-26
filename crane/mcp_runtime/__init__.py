"""CRANE MCP runtime.

Real MCP client lifecycle, tool discovery, schema validation and invocation.
The Python MCP SDK owns the protocol; LangChain MCP Adapters convert discovered
tools into LangChain tools for the LangGraph workflow.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import httpx
import jsonschema
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.exceptions import McpError as SDKMcpError
from mcp.types import CallToolResult, TextContent, Tool as MCPTool

from crane.python_runtime import protocol

__version__ = "0.2.0"

logger = logging.getLogger("crane.mcp")

TRANSPORT_STDIO = "stdio"
TRANSPORT_STREAMABLE_HTTP = "streamable_http"
SUPPORTED_TRANSPORTS = {TRANSPORT_STDIO, TRANSPORT_STREAMABLE_HTTP}

DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_INVOCATION_TIMEOUT_SECONDS = 30.0
MIN_TIMEOUT_SECONDS = 0.1
MAX_CONNECT_TIMEOUT_SECONDS = 30.0
MAX_INVOCATION_TIMEOUT_SECONDS = 300.0

# The MCP stdio_client gives a server 2.0s to exit before terminating its
# process tree. Let the SDK/AnyIO exit stack complete that shutdown without
# injecting a cancellation, but keep the wait explicitly bounded.
_WORKER_CLEANUP_TIMEOUT_SECONDS = 4.0
_WORKER_CANCEL_TIMEOUT_SECONDS = 0.5

POLICY_ALLOWED = "allowed"
POLICY_APPROVAL_REQUIRED = "approval_required"
POLICY_BLOCKED = "blocked"

SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
ENV_KEY_RE = re.compile(r"^CRANE_MCP_[A-Z0-9_]{1,127}$")
SENSITIVE_ENV_RE = re.compile(r"(TOKEN|SECRET|PASSWORD|CREDENTIAL|API_?KEY|PRIVATE)", re.I)
DANGEROUS_ARGS_RE = re.compile(r"^(-c|-m|--eval|--exec|-e|--command)$", re.I)

_STDIO_ENV_BASE_ALLOWLIST = {
    "APPDATA",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LOCALAPPDATA",
    "PATH",
    "PATHEXT",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONUTF8",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "WINDIR",
}


def _base_stdio_env() -> Dict[str, str]:
    """Return a minimal environment for stdio MCP servers.

    Full parent environment inheritance can leak unrelated secrets to untrusted
    servers. Only common OS/runtime essentials and explicitly configured
    CRANE_MCP_* values are passed.
    """
    env: Dict[str, str] = {}
    for key, value in os.environ.items():
        if key.upper() in _STDIO_ENV_BASE_ALLOWLIST:
            env[key] = value
    return env

_SAFE_IDENTIFIERS = re.compile(r"^[A-Za-z0-9_.-]{1,200}$")
_READ_ONLY_VERBS = (
    "get_", "list_", "read_", "search_", "find_", "status_", "inspect_",
    "describe_", "fetch_", "echo_", "query_", "check_",
)
_CONSEQUENTIAL_WORDS = (
    "delete", "remove", "destroy", "drop", "write", "update", "create",
    "send", "post", "publish", "execute", "run_", "command", "shell",
    "grant", "revoke", "admin", "permission", "payment", "purchase",
    "secret", "token", "credential", "password", "modify", "set_",
)

_REDACTION_PATTERNS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)\b(token|secret|password|api[_-]?key|credential)\s*[:=]\s*(\"[^\"]*\"|'[^']*'|[^\s,;&}\)]+)"),
)


class MCPError(RuntimeError):
    """Safe, actionable MCP configuration or execution error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def redact(value: Any) -> Any:
    """Redact likely secrets from data that may reach logs, events or models."""
    if isinstance(value, dict):
        result: Dict[str, Any] = {}
        for key, item in value.items():
            text_key = str(key).lower()
            if any(word in text_key for word in ("token", "secret", "password", "credential", "api_key", "apikey", "authorization")):
                result[key] = "[redacted]"
            else:
                result[key] = redact(item)
        return result
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        text = value
        for pattern in _REDACTION_PATTERNS:
            text = pattern.sub("[redacted]", text)
        if len(text) > 8000:
            text = text[:8000] + "…[truncated]"
        return text
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact(str(value))


def canonical_json(value: Any) -> str:
    """Deterministic JSON used for exact-action approval fingerprints."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def action_fingerprint(
    task_id: Optional[str],
    server_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
    workspace: Optional[str] = None,
) -> str:
    context = str(task_id or "").strip() or "mcp-daemon"
    payload = {
        "task_id": context,
        "server_id": server_id,
        "tool_name": tool_name,
        "arguments": arguments,
    }
    normalized_workspace = str(workspace or "").strip()
    if normalized_workspace:
        payload["workspace"] = normalized_workspace
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _model_tool_prefix(server_id: str, server_ids: Sequence[str]) -> str:
    """Return a stable, collision-safe prefix for model-visible MCP tools."""
    sanitized = re.sub(r"[^A-Za-z0-9_]", "_", server_id) or "server"
    duplicate = sum(
        1 for item in server_ids
        if (re.sub(r"[^A-Za-z0-9_]", "_", item) or "server") == sanitized
    ) > 1
    nested = any(
        item != server_id
        and re.sub(r"[^A-Za-z0-9_]", "_", item).startswith(f"{sanitized}_")
        for item in server_ids
    )
    if duplicate or nested:
        digest = hashlib.sha256(server_id.encode("utf-8")).hexdigest()[:8]
        return f"{sanitized}_{digest}"
    return sanitized


def model_tool_name(server_id: str, tool_name: str, server_tools: Sequence[Tuple[str, str]]) -> str:
    """Return the exact LangChain tool name for one discovered MCP tool.

    ``server_tools`` contains every ``(server_id, raw_tool_name)`` pair visible
    to the current task. The suffix keeps tools from distinct servers distinct
    even when server IDs sanitize to the same prefix or one prefix contains
    another.
    """
    server_ids = sorted({str(item[0]) for item in server_tools if str(item[0])})
    prefix = _model_tool_prefix(str(server_id), server_ids)
    return f"{prefix}_{tool_name}"


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    # Avoid an ipaddress dependency in the hot path; only loopback literals are
    # accepted without explicit remote authorization.
    return host in {"127.0.0.1", "::1"} or host.startswith("127.")


def _parse_timeout(raw: Any, default: float, maximum: float, name: str) -> float:
    if raw in (None, ""):
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise MCPError("mcp_invalid_configuration", f"{name} must be a number of seconds.") from exc
    if value < MIN_TIMEOUT_SECONDS or value > maximum:
        raise MCPError(
            "mcp_invalid_configuration",
            f"{name} must be between {MIN_TIMEOUT_SECONDS:g} and {maximum:g} seconds.",
        )
    return value


def _canonical_stdio_path(path: str | os.PathLike[str]) -> str:
    """Return a normalized, symlink/junction-resolved executable identity."""
    try:
        return os.path.normcase(str(Path(path).resolve()))
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.abspath(str(path)))


def _stdio_allowlist() -> tuple[Set[str], Set[str]]:
    """Return (literal entries, canonical executable identities) from policy."""
    raw = os.environ.get("CRANE_MCP_ALLOWED_COMMANDS", "python,pythonw,node")
    literal: Set[str] = set()
    canonical: Set[str] = set()
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        literal.add(os.path.normcase(entry))
        if os.path.dirname(entry):
            candidate = Path(entry)
            if candidate.exists():
                canonical.add(_canonical_stdio_path(candidate))
        else:
            found = shutil.which(entry)
            if found:
                canonical.add(_canonical_stdio_path(found))
    return literal, canonical


def _validate_stdio_command(command: str, cwd: Optional[str] = None) -> None:
    """Enforce explicit executable identity for stdio MCP commands.

    Bare allowlist entries remain PATH-resolved for compatibility. Path-like
    commands must resolve to an explicitly allowlisted executable identity;
    basename matching alone would permit substitution from untrusted
    directories (for example ``C:\\untrusted\\python.exe``).
    """
    if not command:
        raise MCPError("mcp_executable_not_allowed", "MCP stdio executable is not configured")
    literal, canonical = _stdio_allowlist()
    has_path = bool(os.path.dirname(command))
    if not has_path and os.path.normcase(command) in literal:
        return
    if has_path:
        candidate = Path(command)
        if not candidate.is_absolute() and cwd:
            candidate = Path(cwd) / candidate
        resolved = _canonical_stdio_path(candidate)
    else:
        found = shutil.which(command)
        if found is None:
            raise MCPError("mcp_executable_not_allowed", "MCP stdio executable is not on the explicit allowlist")
        resolved = _canonical_stdio_path(found)
    if resolved not in canonical:
        raise MCPError(
            "mcp_executable_not_allowed",
            "MCP stdio executable is not on the explicit allowlist",
        )


@dataclass(frozen=True)
class MCPServerConfig:
    """Validated, non-secret-safe MCP server configuration."""

    server_id: str
    name: str
    transport: str
    command: str = ""
    args: Tuple[str, ...] = ()
    env: Dict[str, str] = field(default_factory=dict)
    url: str = ""
    auth_token_env: str = ""
    enabled: bool = True
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    invocation_timeout_seconds: float = DEFAULT_INVOCATION_TIMEOUT_SECONDS
    allow_remote_endpoint: bool = False

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "MCPServerConfig":
        if not isinstance(raw, dict):
            raise MCPError("mcp_invalid_configuration", "MCP server configuration must be an object")
        server_id = str(raw.get("server_id") or raw.get("id") or "").strip()
        name = str(raw.get("name") or "").strip()
        transport = str(raw.get("transport") or "").strip().lower()
        if not SERVER_ID_RE.fullmatch(server_id):
            raise MCPError("mcp_invalid_configuration", "MCP server id is invalid")
        if not name or len(name) > 128 or "\n" in name or "\r" in name:
            raise MCPError("mcp_invalid_configuration", "MCP server name is invalid")
        if transport not in SUPPORTED_TRANSPORTS:
            raise MCPError("mcp_invalid_configuration", "MCP transport is not supported")

        command = str(raw.get("command") or "").strip()
        args_raw = raw.get("args") or []
        env_raw = raw.get("env") or {}
        url = str(raw.get("url") or "").strip()
        auth_token_env = str(raw.get("auth_token_env") or "").strip()
        allow_remote = raw.get("allow_remote_endpoint") is True

        if transport == TRANSPORT_STDIO:
            _validate_stdio_command(command)
            if not isinstance(args_raw, (list, tuple)) or len(args_raw) > 32:
                raise MCPError("mcp_invalid_configuration", "MCP stdio arguments are invalid")
            args: List[str] = []
            for item in args_raw:
                if not isinstance(item, str) or not item or len(item) > 1024 or any(ch in item for ch in "\x00\r\n"):
                    raise MCPError("mcp_invalid_configuration", "MCP stdio arguments are invalid")
                if DANGEROUS_ARGS_RE.match(item):
                    raise MCPError(
                        "mcp_executable_not_allowed",
                        "MCP stdio arguments may not request inline code execution",
                    )
                args.append(item)
            if not isinstance(env_raw, dict):
                raise MCPError("mcp_invalid_configuration", "MCP environment configuration is invalid")
            env: Dict[str, str] = {}
            for key, value in env_raw.items():
                if not isinstance(key, str) or not ENV_KEY_RE.fullmatch(key) or SENSITIVE_ENV_RE.search(key):
                    raise MCPError("mcp_invalid_configuration", "MCP environment variable name is not allowed")
                if not isinstance(value, str) or len(value) > 1024:
                    raise MCPError("mcp_invalid_configuration", "MCP environment variable value is invalid")
                env[key] = value
            if auth_token_env:
                raise MCPError(
                    "mcp_invalid_configuration",
                    "MCP stdio server must not define HTTP authentication",
                )
        else:
            if auth_token_env and not ENV_KEY_RE.fullmatch(auth_token_env):
                raise MCPError(
                    "mcp_invalid_configuration",
                    "MCP HTTP token environment variable name is not allowed",
                )
            if not url:
                raise MCPError("mcp_invalid_configuration", "MCP HTTP endpoint is required")
            try:
                parsed = urllib.parse.urlsplit(url)
                port = parsed.port
            except ValueError as exc:
                raise MCPError("mcp_invalid_configuration", "MCP HTTP endpoint is invalid") from exc
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                raise MCPError("mcp_invalid_configuration", "MCP HTTP endpoint must be http or https")
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise MCPError("mcp_invalid_configuration", "MCP HTTP endpoint must not contain credentials, query or fragment")
            if parsed.path not in {"", "/", "/mcp"}:
                raise MCPError("mcp_invalid_configuration", "MCP HTTP endpoint path is not allowed")
            if not allow_remote and not _is_loopback_host(parsed.hostname):
                raise MCPError(
                    "mcp_remote_endpoint_not_authorized",
                    "MCP endpoint is not local; explicit remote endpoint authorization is required",
                )
            host = parsed.hostname
            netloc = f"[{host}]" if ":" in host else host
            if port is not None:
                netloc += f":{port}"
            url = f"{parsed.scheme.lower()}://{netloc}{parsed.path or '/mcp'}"
            args, env = (), {}

        return cls(
            server_id=server_id,
            name=name,
            transport=transport,
            command=command,
            args=tuple(args),
            env=env,
            url=url,
            auth_token_env=auth_token_env,
            enabled=raw.get("enabled") is not False,
            connect_timeout_seconds=_parse_timeout(
                raw.get("connect_timeout_seconds"),
                DEFAULT_CONNECT_TIMEOUT_SECONDS,
                MAX_CONNECT_TIMEOUT_SECONDS,
                "connect_timeout_seconds",
            ),
            invocation_timeout_seconds=_parse_timeout(
                raw.get("invocation_timeout_seconds"),
                DEFAULT_INVOCATION_TIMEOUT_SECONDS,
                MAX_INVOCATION_TIMEOUT_SECONDS,
                "invocation_timeout_seconds",
            ),
            allow_remote_endpoint=allow_remote,
        )

    def to_dict(self) -> Dict[str, Any]:
        """Serialize for the Go/Python protocol boundary, including env values."""
        return {
            "server_id": self.server_id,
            "name": self.name,
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env),
            "url": self.url,
            "auth_token_env": self.auth_token_env,
            "enabled": self.enabled,
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "invocation_timeout_seconds": self.invocation_timeout_seconds,
            "allow_remote_endpoint": self.allow_remote_endpoint,
        }

    def public_dict(self) -> Dict[str, Any]:
        """Serialize without environment values for logs, events and APIs."""
        data = self.to_dict()
        data["env"] = {}
        data["environment_keys"] = sorted(self.env)
        return data


def _http_auth_headers(config: MCPServerConfig) -> Optional[Dict[str, str]]:
    """Resolve a bearer token from a private environment variable reference."""
    if not config.auth_token_env:
        return None
    token = os.environ.get(config.auth_token_env, "")
    if not token or any(ch in token for ch in "\x00\r\n"):
        raise MCPError(
            "mcp_authentication_missing",
            "MCP bearer token environment variable is missing or invalid",
        )
    return {"Authorization": f"Bearer {token}"}


async def _preflight_http_auth(
    config: MCPServerConfig, headers: Optional[Dict[str, str]]
) -> None:
    """Detect HTTP auth rejection before an MCP session is initialized.

    The MCP SDK wraps transport failures in anyio cancel scopes, which can hide
    a 401/403 from the session lifecycle. A bounded unauthenticated-safe probe
    keeps auth failures explicit without exposing response details.
    """
    timeout = httpx.Timeout(max(1.0, min(30.0, config.connect_timeout_seconds)))
    try:
        async with create_mcp_http_client(headers=headers, timeout=timeout) as client:
            response = await client.get(config.url)
    except Exception:  # transport failures are normalized by the session path
        return
    if response.status_code in {401, 403}:
        raise MCPError(
            "mcp_authentication_failed",
            "MCP endpoint rejected the configured credentials",
        )


@dataclass
class MCPToolRecord:
    server_id: str
    tool: MCPTool
    policy_class: str

    @property
    def name(self) -> str:
        return self.tool.name

    def to_dict(self) -> Dict[str, Any]:
        annotations = self.tool.annotations.model_dump() if self.tool.annotations else {}
        return {
            "server_id": self.server_id,
            "name": self.tool.name,
            "description": self.tool.description or "",
            "input_schema": self.tool.inputSchema,
            "annotations": annotations,
            "policy_class": self.policy_class,
        }


@dataclass
class MCPInvocationRecord:
    invocation_id: str
    server_id: str
    server_name: str
    tool_name: str
    arguments: Dict[str, Any]
    status: str
    started_at: float
    completed_at: float = 0.0
    result_text: str = ""
    structured_result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    policy_decision: str = POLICY_ALLOWED
    task_id: Optional[str] = None
    workspace: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return redact({
            "invocation_id": self.invocation_id,
            "task_id": self.task_id,
            "workspace": self.workspace,
            "server_id": self.server_id,
            "server_name": self.server_name,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "status": self.status,
            "result": {"text": self.result_text, "structured": self.structured_result},
            "error": self.error,
            "policy_decision": self.policy_decision,
            "duration_ms": max(0, int((self.completed_at - self.started_at) * 1000)),
        })


class _ManagedServer:
    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self.session: Optional[ClientSession] = None
        self.stack: Optional[contextlib.AsyncExitStack] = None
        self.tools: Dict[str, MCPToolRecord] = {}
        self.connected = False
        self.last_error: Optional[str] = None
        # ClientSession owns an anyio task group. Entering and exiting it in a
        # shared task can cancel unrelated sessions, so each server owns a
        # dedicated lifecycle task.
        self.worker_task: Optional[asyncio.Task[None]] = None
        self.stop_event: Optional[asyncio.Event] = None
        self.ready_event: Optional[asyncio.Event] = None
        self.startup_error: Optional[BaseException] = None
        self.cleaning_up: bool = False
        # Retained until cleanup completion is established, so repeated
        # close_all() calls cannot report success after a failed shutdown.
        self.cleanup_error: Optional[MCPError] = None

    def clear(self) -> None:
        self.session = None
        self.stack = None
        self.connected = False
        self.worker_task = None
        self.stop_event = None
        self.ready_event = None
        self.startup_error = None
        self.cleaning_up = False
        self.cleanup_error = None


def classify_tool(tool: MCPTool) -> str:
    """Classify from static tool metadata only; descriptions never grant access."""
    annotations = tool.annotations
    name = tool.name.lower()
    if annotations is not None and getattr(annotations, "destructiveHint", False) is True:
        return POLICY_APPROVAL_REQUIRED
    if annotations is not None and getattr(annotations, "openWorldHint", False) is True:
        return POLICY_APPROVAL_REQUIRED
    if any(word in name for word in _CONSEQUENTIAL_WORDS):
        return POLICY_APPROVAL_REQUIRED
    if annotations is not None and annotations.readOnlyHint is True:
        if not any(word in name for word in ("write", "delete", "send", "update", "exec", "run", "command", "shell")):
            return POLICY_ALLOWED
    if name.startswith(_READ_ONLY_VERBS) and not any(word in name for word in ("write", "delete", "send", "update", "exec", "run", "command", "shell")):
        return POLICY_ALLOWED
    return POLICY_APPROVAL_REQUIRED


def _parse_call_result(result: Any) -> Tuple[str, Optional[Dict[str, Any]], bool]:
    if not isinstance(result, CallToolResult) or not isinstance(result.content, list):
        raise MCPError("mcp_malformed_result", "MCP server returned a malformed tool result")
    parts: List[str] = []
    for item in result.content:
        if isinstance(item, TextContent):
            parts.append(item.text)
        elif hasattr(item, "model_dump"):
            # Keep non-text evidence bounded and inspectable without dumping
            # arbitrary binary data into task history.
            parts.append(f"[{getattr(item, 'type', 'content')} content omitted]")
        else:
            raise MCPError("mcp_malformed_result", "MCP server returned an unsupported content block")
    structured = result.structuredContent
    if structured is not None and not isinstance(structured, dict):
        raise MCPError("mcp_malformed_result", "MCP server returned malformed structured content")
    if structured is not None:
        parts.append(json.dumps(structured, ensure_ascii=False, sort_keys=True))
    return "\n".join(parts), structured, bool(result.isError)


def _tool_result_error(text: str, structured: Optional[Dict[str, Any]]) -> str:
    """Detect failures embedded in an otherwise non-error MCP payload.

    MCP ``isError`` describes transport/tool errors, but a tool can complete
    normally while reporting an internal failure such as a Python timeout.
    Such a result must never be normalized to a successful invocation.
    """
    payloads: List[Dict[str, Any]] = []
    if isinstance(structured, dict):
        payloads.append(structured)
    candidates = [text.strip()] + [line.strip() for line in text.splitlines()]
    for candidate in candidates:
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            payloads.append(parsed)

    for payload in payloads:
        error = payload.get("error")
        if payload.get("timed_out") is True:
            return str(error or "tool execution timed out")
        if payload.get("status") == "failed":
            return str(error or "tool reported a failed result")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return ""


class _PolicyInterceptor:
    """Adapter interceptor that routes every model tool call through CRANE policy."""

    def __init__(self, manager: "MCPManager", server: _ManagedServer) -> None:
        self._manager = manager
        self._server = server

    async def __call__(self, request: Any, handler: Any) -> CallToolResult:
        del handler  # CRANE owns the actual MCP call so it can persist and gate it.
        record = await self._manager.invoke(
            self._server.config.server_id,
            request.name,
            request.args or {},
        )
        if record.status == "succeeded":
            return CallToolResult(
                content=[TextContent(type="text", text=record.result_text or "Tool completed")],
                structuredContent=record.structured_result,
                isError=False,
            )
        detail = record.error or "MCP tool did not complete"
        return CallToolResult(
            content=[TextContent(type="text", text=f"MCP tool failed: {detail}")],
            isError=True,
        )


class MCPManager:
    """Owns MCP sessions, discovery, policy checks and invocation records."""

    def __init__(
        self,
        task_id: Optional[str] = None,
        granted_fingerprints: Optional[Set[str]] = None,
        workspace: Optional[str] = None,
    ) -> None:
        self.task_id = task_id
        self.workspace = str(workspace or "").strip() or None
        self.granted_fingerprints: Set[str] = set(granted_fingerprints or ())
        self._servers: Dict[str, _ManagedServer] = {}
        self._lock = asyncio.Lock()
        self._invocations: List[MCPInvocationRecord] = []

    def _emit(self, event_type: str, payload: Dict[str, Any]) -> None:
        protocol.write_stdout(protocol.task_event(
            self.task_id or "mcp-daemon", event_type, redact(payload)
        ))

    def _emit_tool_result(self, record: MCPInvocationRecord) -> None:
        """Emit the exact invocation outcome for durable Go-side persistence."""
        payload = record.to_dict()
        protocol.write_stdout(protocol.tool_result({
            "task_id": self.task_id,
            "invocation_id": record.invocation_id,
            "server_id": record.server_id,
            "server_name": record.server_name,
            "tool_name": record.tool_name,
            "arguments": record.arguments,
            "result": payload["result"],
            "error": record.error,
            "policy_decision": record.policy_decision,
            "duration_ms": payload["duration_ms"],
            "status": record.status,
        }))

    def set_context(
        self,
        task_id: Optional[str] = None,
        granted_fingerprints: Optional[Sequence[str]] = None,
        workspace: Optional[str] = None,
    ) -> None:
        """Bind the manager to one task, workspace and exact approval grants."""
        self.task_id = task_id
        self.workspace = str(workspace or "").strip() or None
        self.granted_fingerprints = set(granted_fingerprints or ())

    def add_config(self, config: MCPServerConfig) -> None:
        self._servers[config.server_id] = _ManagedServer(config)

    def configs(self) -> List[MCPServerConfig]:
        return [server.config for server in self._servers.values() if server.config.enabled]

    def tools(self) -> List[MCPToolRecord]:
        return [tool for server in self._servers.values() for tool in server.tools.values()]

    def server_tools(self, server_id: str) -> Dict[str, MCPToolRecord]:
        server = self._servers.get(server_id)
        return dict(server.tools) if server is not None else {}

    def server_states(self) -> List[Dict[str, Any]]:
        """Return API-safe server state without environment values."""
        return [{
            "config": server.config.public_dict(),
            "connected": server.connected,
            "tool_count": len(server.tools),
            "last_error": redact(server.last_error),
        } for server in self._servers.values()]

    def invocations(self) -> List[Dict[str, Any]]:
        return [record.to_dict() for record in self._invocations]

    def clear_invocations(self) -> None:
        self._invocations.clear()

    async def connect(self, config: MCPServerConfig) -> List[MCPToolRecord]:
        async with self._lock:
            managed = self._servers.get(config.server_id)
            if managed is None:
                managed = _ManagedServer(config)
                self._servers[config.server_id] = managed
            else:
                managed.config = config
            await self._start_connection_locked(managed)
            try:
                managed.tools = await self._discover_locked(managed)
            except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - normalized at the boundary
                await self._disconnect_locked(managed)
                managed.last_error = redact(str(exc))
                raise self._normalize_error(exc, "mcp_connect_failed") from exc
            self._emit("mcp_server_discovery", {
                "server_id": config.server_id,
                "transport": config.transport,
                "tool_count": len(managed.tools),
            })
            return list(managed.tools.values())

    async def disconnect(self, server_id: str) -> None:
        async with self._lock:
            managed = self._servers.get(server_id)
            if managed is not None:
                await self._disconnect_locked(managed)

    async def _start_connection_locked(self, managed: _ManagedServer) -> None:
        """Start a transport/session lifecycle task and wait until it is ready."""
        await self._disconnect_locked(managed)
        config = managed.config
        managed.stop_event = asyncio.Event()
        managed.ready_event = asyncio.Event()
        managed.startup_error = None
        managed.last_error = None
        managed.worker_task = asyncio.create_task(
            self._session_worker(managed),
            name=f"crane-mcp-{config.server_id}",
        )
        assert managed.ready_event is not None
        try:
            await asyncio.wait_for(
                managed.ready_event.wait(),
                timeout=config.connect_timeout_seconds,
            )
        except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - normalized at the boundary
            # A cancelled task group can surface as CancelledError before the
            # worker's real startup exception. Prefer the stored root cause so
            # auth and transport failures keep their safe classification.
            startup_error = managed.startup_error
            effective = startup_error if startup_error is not None else exc
            await self._disconnect_locked(managed)
            managed.last_error = redact(str(effective))
            raise self._normalize_error(effective, "mcp_connect_failed") from exc
        if managed.startup_error is not None:
            exc = managed.startup_error
            await self._disconnect_locked(managed)
            managed.last_error = redact(str(exc))
            raise self._normalize_error(exc, "mcp_connect_failed") from exc

    async def _session_worker(self, managed: _ManagedServer) -> None:
        """Own one server's transport and ClientSession cancel scope."""
        config = managed.config
        stop_event = managed.stop_event
        ready_event = managed.ready_event
        if stop_event is None or ready_event is None:
            return
        stack = contextlib.AsyncExitStack()
        try:
            try:
                if config.transport == TRANSPORT_STDIO:
                    # Re-check at launch: relative commands resolve against the
                    # server workspace, so validate against that exact cwd.
                    _validate_stdio_command(config.command, cwd=self.workspace)
                    params = StdioServerParameters(
                        command=config.command,
                        args=list(config.args),
                        env={**_base_stdio_env(), **config.env},
                        cwd=self.workspace,
                    )
                    read, write = await stack.enter_async_context(stdio_client(params))
                else:
                    http_client = None
                    headers = _http_auth_headers(config)
                    await _preflight_http_auth(config, headers)
                    if headers is not None:
                        http_client = create_mcp_http_client(headers=headers)
                        await stack.enter_async_context(http_client)
                    read, write, _ = await stack.enter_async_context(
                        streamable_http_client(config.url, http_client=http_client)
                    )
                session = await stack.enter_async_context(ClientSession(
                    read,
                    write,
                    read_timeout_seconds=timedelta(seconds=config.connect_timeout_seconds),
                ))
                await session.initialize()
                managed.session = session
                managed.stack = stack
                managed.connected = True
                managed.startup_error = None
                managed.last_error = None
            except BaseException as exc:  # normalized by _start_connection_locked
                managed.startup_error = exc
                managed.connected = False
            finally:
                ready_event.set()

            if managed.startup_error is None:
                try:
                    await stop_event.wait()
                except asyncio.CancelledError:
                    pass
        finally:
            managed.cleaning_up = True
            managed.connected = False
            managed.session = None
            managed.stack = None
            await stack.aclose()

    @staticmethod
    def _consume_task_result(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        with contextlib.suppress(BaseException):
            task.result()

    @staticmethod
    def _record_cleanup_error(managed: _ManagedServer, error: MCPError) -> MCPError:
        managed.cleanup_error = error
        return error

    def _check_worker_cleanup(self, managed: _ManagedServer, task: asyncio.Task[None]) -> None:
        # A cancelled worker never proved that its SDK/AnyIO context finished
        # closing the subprocess and pipes, even though task.done() is True.
        if task.cancelled():
            raise self._record_cleanup_error(
                managed,
                MCPError(
                    "mcp_cleanup_cancelled",
                    f"MCP worker for {managed.config.server_id} was cancelled before cleanup completed",
                ),
            )
        error = task.exception()
        if error is not None:
            if isinstance(error, MCPError):
                raise self._record_cleanup_error(managed, error)
            raise self._record_cleanup_error(
                managed,
                MCPError(
                    "mcp_cleanup_failed",
                    redact(f"MCP worker cleanup failed: {type(error).__name__}: {error}"),
                ),
            ) from error

    async def _stop_worker_locked(self, managed: _ManagedServer) -> None:
        if managed.cleanup_error is not None:
            raise managed.cleanup_error
        task = managed.worker_task
        stop_event = managed.stop_event
        if stop_event is not None:
            stop_event.set()
        if task is None:
            return
        if task is asyncio.current_task():
            raise self._record_cleanup_error(
                managed,
                MCPError(
                    "mcp_cleanup_incomplete",
                    f"Cannot await MCP worker for {managed.config.server_id} from within that worker",
                ),
            )
        if task.done():
            self._check_worker_cleanup(managed, task)
            return
        # Cancelling an anyio/MCP stdio transport while its SDK shutdown is in
        # progress interrupts process-tree termination and leaks pipes and
        # child processes. Give the worker a bounded window to finish its own
        # context-manager cleanup before any cancellation is injected.
        done, _ = await asyncio.wait({task}, timeout=_WORKER_CLEANUP_TIMEOUT_SECONDS)
        if task in done:
            self._check_worker_cleanup(managed, task)
            return
        task.cancel()
        await asyncio.wait({task}, timeout=_WORKER_CANCEL_TIMEOUT_SECONDS)
        if task.done():
            self._consume_task_result(task)
        else:
            task.add_done_callback(self._consume_task_result)
        # Cancellation during SDK shutdown cannot prove the subprocess and
        # pipes closed, so never report successful closure in this path.
        raise self._record_cleanup_error(
            managed,
            MCPError(
                "mcp_cleanup_timeout",
                f"MCP worker for {managed.config.server_id} did not finish cleanup within the bound",
            ),
        )

    async def _disconnect_locked(self, managed: _ManagedServer) -> None:
        managed.connected = False
        stack = managed.stack
        await self._stop_worker_locked(managed)
        if stack is not None and managed.worker_task is None:
            # Legacy path for injected/fake sessions without a lifecycle task.
            try:
                await stack.aclose()
            except asyncio.CancelledError as exc:
                raise self._record_cleanup_error(
                    managed,
                    MCPError(
                        "mcp_cleanup_cancelled",
                        f"MCP cleanup for {managed.config.server_id} was cancelled before completion",
                    ),
                ) from exc
            except Exception as exc:
                raise self._record_cleanup_error(
                    managed,
                    MCPError(
                        "mcp_cleanup_failed",
                        redact(f"MCP cleanup failed: {type(exc).__name__}: {exc}"),
                    ),
                ) from exc
        managed.clear()

    async def discover(self, server_id: str) -> List[MCPToolRecord]:
        async with self._lock:
            managed = self._servers.get(server_id)
            if managed is None:
                raise MCPError("mcp_server_not_found", "MCP server is not registered")
            if not managed.connected or managed.session is None:
                await self._connect_locked(managed)
            may_reconnect = managed.config.transport == TRANSPORT_STREAMABLE_HTTP
            for attempt in range(2 if may_reconnect else 1):
                try:
                    managed.tools = await self._discover_locked(managed)
                    break
                except Exception as exc:
                    normalized = self._normalize_error(exc, "mcp_discovery_failed")
                    if (
                        not may_reconnect
                        or attempt != 0
                        or normalized.code in {
                            "mcp_authentication_failed",
                            "mcp_authentication_missing",
                            "mcp_invalid_configuration",
                        }
                    ):
                        raise normalized from exc
                    # Discovery is read-only, so one reconnect cannot repeat a
                    # consequential action after a transport/session failure.
                    await self._start_connection_locked(managed)
            self._emit("mcp_server_discovery", {
                "server_id": server_id,
                "tool_count": len(managed.tools),
            })
            return list(managed.tools.values())

    async def _connect_locked(self, managed: _ManagedServer) -> None:
        await self._start_connection_locked(managed)

    async def _discover_locked(self, managed: _ManagedServer) -> Dict[str, MCPToolRecord]:
        if managed.session is None:
            raise MCPError("mcp_not_connected", "MCP server is not connected")
        tools: Dict[str, MCPToolRecord] = {}
        cursor: Optional[str] = None
        for _ in range(100):
            result = await managed.session.list_tools(cursor=cursor)
            if result.tools:
                for tool in result.tools:
                    if not _SAFE_IDENTIFIERS.fullmatch(tool.name):
                        logger.warning("Skipping MCP tool with an unsafe name")
                        continue
                    tools[tool.name] = MCPToolRecord(
                        server_id=managed.config.server_id,
                        tool=tool,
                        policy_class=classify_tool(tool),
                    )
            cursor = result.nextCursor or None
            if not cursor:
                break
        else:
            raise MCPError("mcp_malformed_result", "MCP tool listing did not terminate")
        return tools

    async def remove(self, server_id: str) -> None:
        async with self._lock:
            managed = self._servers.get(server_id)
            if managed is not None:
                await self._disconnect_locked(managed)
                self._servers.pop(server_id, None)

    async def close_all(self) -> None:
        failures: List[MCPError] = []
        async with self._lock:
            for managed in list(self._servers.values()):
                try:
                    await self._disconnect_locked(managed)
                except MCPError as exc:
                    failures.append(exc)
        if failures:
            raise failures[0]

    @staticmethod
    def _exception_chain(exc: BaseException) -> List[BaseException]:
        """Flatten SDK task groups without trusting their messages."""
        pending: List[BaseException] = [exc]
        seen: set[int] = set()
        found: List[BaseException] = []
        while pending:
            current = pending.pop(0)
            if id(current) in seen:
                continue
            seen.add(id(current))
            found.append(current)
            pending.extend(getattr(current, "exceptions", ()) or ())
        return found

    @staticmethod
    def _is_http_session_expired(exc: BaseException, transport: str) -> bool:
        """Recognize an expired Streamable HTTP session without trusting details."""
        if transport != TRANSPORT_STREAMABLE_HTTP:
            return False
        for candidate in MCPManager._exception_chain(exc):
            if isinstance(candidate, SDKMcpError) and "session terminated" in str(candidate).lower():
                return True
            response = getattr(candidate, "response", None)
            if getattr(response, "status_code", None) == 404 and "session" in str(candidate).lower():
                return True
        return False

    @staticmethod
    def _normalize_error(exc: Exception, default_code: str) -> MCPError:
        for candidate in MCPManager._exception_chain(exc):
            if isinstance(candidate, MCPError):
                return candidate
            if isinstance(candidate, asyncio.TimeoutError):
                return MCPError("mcp_invocation_timeout", "MCP tool invocation timed out")
            response = getattr(candidate, "response", None)
            if getattr(response, "status_code", None) in {401, 403}:
                return MCPError(
                    "mcp_authentication_failed",
                    "MCP endpoint rejected the configured credentials",
                )
            code = getattr(candidate, "code", None)
            if isinstance(code, str) and code:
                return MCPError(code, redact(str(candidate)))
        return MCPError(default_code, redact(f"MCP operation failed: {type(exc).__name__}"))

    async def _call_tool_locked(
        self,
        managed: _ManagedServer,
        tool_name: str,
        args: Dict[str, Any],
    ) -> Any:
        """Call one tool, with one bounded HTTP session recovery attempt.

        Automatic retry is limited to read-only tools. An approved action is
        single-use; replaying it after a transport failure could repeat a
        consequential side effect without a fresh grant.
        """
        tool = managed.tools[tool_name]
        may_reconnect = (
            managed.config.transport == TRANSPORT_STREAMABLE_HTTP
            and tool.policy_class == POLICY_ALLOWED
        )
        for attempt in range(2 if may_reconnect else 1):
            assert managed.session is not None
            try:
                return await asyncio.wait_for(
                    managed.session.call_tool(
                        tool_name,
                        args,
                        read_timeout_seconds=timedelta(
                            seconds=managed.config.invocation_timeout_seconds
                        ),
                    ),
                    timeout=managed.config.invocation_timeout_seconds,
                )
            except Exception as exc:
                if (
                    not may_reconnect
                    or attempt != 0
                    or not self._is_http_session_expired(exc, managed.config.transport)
                ):
                    raise
                await self._start_connection_locked(managed)
                managed.tools = await self._discover_locked(managed)
                if tool_name not in managed.tools:
                    raise MCPError(
                        "mcp_tool_not_found",
                        "MCP tool was not found after session recovery",
                    ) from exc
        raise MCPError("mcp_session_expired", "MCP HTTP session expired")

    async def invoke(
        self,
        server_id: str,
        tool_name: str,
        arguments: Optional[Dict[str, Any]] = None,
        invocation_id: Optional[str] = None,
    ) -> MCPInvocationRecord:
        args = redact(arguments or {})
        if not isinstance(args, dict):
            raise MCPError("mcp_invalid_arguments", "MCP tool arguments must be an object")
        async with self._lock:
            managed = self._servers.get(server_id)
            if managed is None:
                raise MCPError("mcp_server_not_found", "MCP server is not registered")
            record = MCPInvocationRecord(
                invocation_id=invocation_id or str(uuid.uuid4()),
                server_id=server_id,
                server_name=managed.config.name,
                tool_name=tool_name,
                arguments=args,
                status="running",
                started_at=time.time(),
                task_id=self.task_id,
                workspace=self.workspace,
            )
            try:
                if not managed.connected or managed.session is None:
                    await self._connect_locked(managed)
                    managed.tools = await self._discover_locked(managed)
                tool = managed.tools.get(tool_name)
                if tool is None:
                    raise MCPError("mcp_tool_not_found", "MCP tool was not found on this server")

                try:
                    jsonschema.validate(instance=args, schema=tool.tool.inputSchema)
                except jsonschema.ValidationError as exc:
                    raise MCPError("mcp_schema_validation_failed", redact(exc.message)) from exc

                fingerprint = action_fingerprint(self.task_id, server_id, tool_name, args, self.workspace)
                record.policy_decision = tool.policy_class
                if tool.policy_class != POLICY_ALLOWED and fingerprint not in self.granted_fingerprints:
                    record.status = "blocked"
                    record.policy_decision = POLICY_APPROVAL_REQUIRED
                    record.error = "This tool requires explicit approval for this exact action"
                    self._emit("mcp_tool_blocked", record.to_dict())
                    self._finish(record)
                    self._emit_tool_result(record)
                    return record
                if tool.policy_class != POLICY_ALLOWED:
                    # One grant authorizes exactly one attempt, successful or
                    # not. A timeout must not make a non-idempotent action
                    # eligible for silent replay.
                    self.granted_fingerprints.discard(fingerprint)

                assert managed.session is not None
                result = await self._call_tool_locked(managed, tool_name, args)
                text, structured, transport_error = _parse_call_result(result)
                embedded_error = _tool_result_error(text, structured)
                is_error = transport_error or bool(embedded_error)
                record.result_text = redact(text)
                record.structured_result = redact(structured) if structured is not None else None
                record.status = "failed" if is_error else "succeeded"
                if is_error:
                    record.error = redact(embedded_error or record.result_text) or "MCP tool reported an error"
            except Exception as exc:  # noqa: BLE001 - never leak transport internals
                normalized = self._normalize_error(exc, "mcp_invocation_failed")
                if self._is_http_session_expired(exc, managed.config.transport):
                    normalized = MCPError(
                        "mcp_session_expired",
                        "MCP HTTP session expired",
                    )
                record.status = "failed"
                record.error = f"{normalized.code}: {normalized.message}"
                managed.last_error = record.error
            self._finish(record)
            self._emit("mcp_tool_invocation", record.to_dict())
            self._emit_tool_result(record)
            return record

    def _finish(self, record: MCPInvocationRecord) -> MCPInvocationRecord:
        record.completed_at = time.time()
        self._invocations.append(record)
        return record

    def langchain_tools(self) -> List[Any]:
        """Convert discovered MCP tools to policy-aware LangChain tools."""
        from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool

        tools: List[Any] = []
        active = [
            server for server in self._servers.values()
            if server.connected and server.session is not None
        ]
        pairs = [
            (server.config.server_id, tool.name)
            for server in active for tool in server.tools.values()
        ]
        for server in active:
            assert server.session is not None
            for tool in server.tools.values():
                name = model_tool_name(server.config.server_id, tool.name, pairs)
                # The adapter builds f"{server_name}_{raw_name}"; derive the
                # server_name that yields the exact collision-safe model name.
                suffix = f"_{tool.name}"
                server_name = name[:-len(suffix)] if name.endswith(suffix) else name
                tools.append(convert_mcp_tool_to_langchain_tool(
                    server.session,
                    tool.tool,
                    server_name=server_name,
                    tool_name_prefix=True,
                    tool_interceptors=[_PolicyInterceptor(self, server)],
                    handle_tool_errors=False,
                ))
        return tools


# Global manager used by the one-task-per-process protocol runtime.
mcp_manager = MCPManager()


def configure_manager(
    task_id: Optional[str] = None,
    configs: Optional[Sequence[Dict[str, Any]]] = None,
    granted_fingerprints: Optional[Sequence[str]] = None,
    workspace: Optional[str] = None,
) -> MCPManager:
    """Reset the process-wide manager for one task submission."""
    global mcp_manager
    mcp_manager = MCPManager(task_id, set(granted_fingerprints or ()), workspace=workspace)
    for raw in configs or []:
        mcp_manager.add_config(MCPServerConfig.from_dict(raw))
    return mcp_manager


async def connect_all(manager: Optional[MCPManager] = None) -> Dict[str, bool]:
    target = manager or mcp_manager
    results: Dict[str, bool] = {}
    for config in target.configs():
        try:
            await target.connect(config)
            results[config.server_id] = True
        except MCPError as exc:
            logger.warning("MCP connect failed for %s (%s)", config.server_id, exc.code)
            results[config.server_id] = False
    return results


async def shutdown_all(manager: Optional[MCPManager] = None) -> None:
    target = manager or mcp_manager
    await target.close_all()


__all__ = [
    "MCPError", "MCPInvocationRecord", "MCPManager", "MCPServerConfig", "MCPToolRecord",
    "POLICY_ALLOWED", "POLICY_APPROVAL_REQUIRED", "POLICY_BLOCKED",
    "TRANSPORT_STDIO", "TRANSPORT_STREAMABLE_HTTP",
    "action_fingerprint", "canonical_json", "classify_tool", "configure_manager",
    "connect_all", "mcp_manager", "model_tool_name", "redact", "shutdown_all",
]
