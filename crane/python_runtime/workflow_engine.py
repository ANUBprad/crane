"""Bounded LangGraph workflow execution for CRANE tasks.

The graph is the real execution engine. It emits versioned checkpoint and event
messages to the Go supervisor through stdout; diagnostics remain on stderr.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from langgraph.graph import END, START, StateGraph

from crane.mcp_runtime import (
    MCPManager,
    action_fingerprint,
    canonical_json,
    classify_tool,
    configure_manager,
    connect_all,
    model_tool_name,
    POLICY_ALLOWED,
    redact,
    shutdown_all,
)
from crane.python_runtime import protocol
from crane.python_runtime.context import build_runtime_context
from crane.python_runtime import generation as gen
from crane.python_runtime.provider import (
    ProviderError,
    invoke as invoke_provider,
    invoke_with_tools,
    prepare_provider,
    provider_details,
    selected_provider,
    warm_provider,
)
from crane.python_runtime.provider import MAX_TOOL_ROUNDS
from crane.python_runtime.workflow_state import (
    DEFAULT_TOOL_TIMEOUT_MS,
    EvaluationOutcome,
    EvaluationResult,
    ExecutionStatus,
    MAX_CONTEXT_MESSAGES,
    MAX_EXECUTION_STEPS,
    MAX_GRAPH_STEPS,
    MAX_MODEL_CALLS_PER_TASK,
    MAX_MODEL_CONTEXT_CHARS,
    MAX_PLAN_REVISIONS,
    MAX_RETRIES_PER_STEP,
    MAX_TOOL_CALLS_PER_TASK,
    MAX_TOOL_ERROR_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_WALL_CLOCK_MS,
    PendingOperation,
    PlanStep,
    RecoveryRecord,
    TaskState,
    ToolCallRecord,
    Transition,
    WorkflowState,
    state_from_checkpoint,
    state_to_checkpoint,
)


class WorkflowCancelled(RuntimeError):
    """Raised when a cancellation request is observed at a graph boundary."""


logger = logging.getLogger("crane.workflow")

_WAITING_STATUSES = {
    ExecutionStatus.WAITING_FOR_APPROVAL.value,
    ExecutionStatus.WAITING_FOR_USER_INPUT.value,
}

_CANCELLATIONS: Dict[str, threading.Event] = {}
_CANCELLATIONS_LOCK = threading.Lock()
_MANAGERS: Dict[str, MCPManager] = {}
_MANAGERS_LOCK = threading.Lock()


def _set_manager(task_id: str, manager: Optional[MCPManager]) -> None:
    with _MANAGERS_LOCK:
        if manager is None:
            _MANAGERS.pop(task_id, None)
        else:
            _MANAGERS[task_id] = manager


def _get_manager(task_id: str) -> Optional[MCPManager]:
    with _MANAGERS_LOCK:
        return _MANAGERS.get(task_id)


def _pop_manager(task_id: str) -> Optional[MCPManager]:
    with _MANAGERS_LOCK:
        return _MANAGERS.pop(task_id, None)


def _register_cancellation(task_id: str, event: threading.Event) -> None:
    with _CANCELLATIONS_LOCK:
        _CANCELLATIONS[task_id] = event


def _unregister_cancellation(task_id: str) -> None:
    with _CANCELLATIONS_LOCK:
        _CANCELLATIONS.pop(task_id, None)


def request_cancellation(task_id: str) -> bool:
    with _CANCELLATIONS_LOCK:
        event = _CANCELLATIONS.get(task_id)
    if event is None:
        return False
    event.set()
    return True


def _cancellation_event(task_id: str) -> Optional[threading.Event]:
    with _CANCELLATIONS_LOCK:
        return _CANCELLATIONS.get(task_id)


async def _await_with_cancellation(awaitable: Any, task_id: str) -> Any:
    """Await model work while reacting to cancellation between blocking calls.

    Model clients invoke synchronous HTTP APIs in worker threads; cancelling the
    asyncio task cannot stop that thread, but it lets the workflow return a real
    cancelled terminal result immediately. The supervisor then stops the child
    process, which owns the worker thread.
    """
    event = _cancellation_event(task_id)
    task = asyncio.ensure_future(awaitable)
    try:
        while not task.done():
            if event is not None and event.is_set():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise WorkflowCancelled("task cancelled by supervisor")
            await asyncio.sleep(0.05)
        return task.result()
    finally:
        if not task.done():
            task.cancel()


def _check_cancelled(task_id: str) -> None:
    with _CANCELLATIONS_LOCK:
        event = _CANCELLATIONS.get(task_id)
    if event is not None and event.is_set():
        raise WorkflowCancelled("task cancelled by supervisor")


def _as_state(raw: Any) -> WorkflowState:
    if isinstance(raw, WorkflowState):
        return raw
    return state_from_checkpoint(raw)


def _value(raw: Any, key: str, default: Any = None) -> Any:
    if isinstance(raw, dict):
        return raw.get(key, default)
    return getattr(raw, key, default)


def _event(task_id: str, event_type: str, payload: Optional[Dict[str, Any]] = None) -> None:
    protocol.write_stdout(protocol.task_event(task_id, event_type, redact(payload or {})))


def _persist_task_state(state: WorkflowState) -> None:
    checkpoint = state_to_checkpoint(state)
    protocol.write_stdout({
        "type": protocol.TYPE_TASK_STATE,
        "task_id": state.task_id,
        "state": state.state.value if isinstance(state.state, TaskState) else str(state.state),
        "current_step": state.current_step,
        "graph_steps": state.graph_steps,
        "wall_clock_ms": state.wall_clock_ms,
        "approval_wait_ms": state.approval_wait_ms,
        "result_summary": state.result_summary,
        "failure_reason": state.failure_reason,
        "cancelled": state.cancelled,
        "checkpoint": checkpoint,
    })
    _event(state.task_id, "checkpoint", {
        "step": state.current_step,
        "graph_steps": state.graph_steps,
        "state": state.state.value if isinstance(state.state, TaskState) else str(state.state),
        "execution_status": state.execution_status,
    })


def _begin_pending_operation(
    state: WorkflowState,
    kind: str,
    step_id: str,
    *,
    action_digest: str = "",
    scope: str = "",
    invocation_id: str = "",
    server_id: str = "",
    tool_name: str = "",
    details: Optional[Dict[str, Any]] = None,
) -> PendingOperation:
    """Persist the exact operation intent before a possible side effect."""
    operation = PendingOperation(
        operation_id=str(uuid.uuid4()),
        kind=kind,
        step_id=step_id,
        started_at=time.time(),
        action_digest=action_digest,
        scope=scope,
        invocation_id=invocation_id,
        server_id=server_id,
        tool_name=tool_name,
        details=redact(details or {}),
    )
    state.pending_operation = operation
    _event(state.task_id, "operation_pending", operation.to_dict())
    # This checkpoint must reach durable storage before the side effect starts.
    _persist_task_state(state)
    return operation


def _finish_pending_operation(
    state: WorkflowState,
    status: str,
    **evidence: Any,
) -> None:
    """Record that an operation ended; never infer this from a restart."""
    operation = state.pending_operation
    if operation is None:
        return
    payload: Dict[str, Any] = {
        "operation_id": operation.operation_id,
        "kind": operation.kind,
        "step_id": operation.step_id,
        "action_digest": operation.action_digest,
        "status": status,
    }
    payload.update(redact(evidence))
    _event(state.task_id, "operation_completed", payload)
    state.pending_operation = None


def _elapsed_ms(state: WorkflowState) -> int:
    """Return active execution time, excluding completed approval waits."""
    active_until = state.paused_at if state.paused_at is not None else time.time()
    return max(0, int((active_until - state.submitted_at) * 1000 - state.approval_wait_ms))


def _close_wait_pause(state: WorkflowState) -> None:
    """Account for an approval wait once an exact grant resumes the workflow."""
    if state.paused_at is None:
        return
    state.approval_wait_ms += max(0, int((time.time() - state.paused_at) * 1000))
    state.paused_at = None
    state.wall_clock_ms = _elapsed_ms(state)


def _text(value: Any, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except Exception:
            text = str(value)
    text = text.strip()
    if len(text) > limit:
        return text[:limit] + "...[truncated]"
    return text


def _tool_output_text(output: Any) -> str:
    if isinstance(output, tuple):
        output = output[0] if output else ""
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        if isinstance(output.get("text"), str):
            return output["text"]
        return _text(output)
    if isinstance(output, list):
        parts = []
        for item in output:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(_text(item, 2000))
        return "\n".join(p for p in parts if p)
    return _text(output)


def _normalize_objective(text: str) -> str:
    normalized = re.sub(r"\s+", " ", (text or "")).strip()
    return normalized[:4000]


_PROHIBITION_RE = re.compile(r"\b(?:do not|don't|never|avoid)\b", re.IGNORECASE)
_PROHIBITION_BOUNDARY_RE = re.compile(r"[.;!?]\s|\n|\b(?:then|after that|instead)\b", re.IGNORECASE)


def _tool_identity(tool: Dict[str, Any], fallback_name: str = "") -> Tuple[str, str]:
    return (
        str(tool.get("server_id") or ""),
        str(tool.get("name") or fallback_name),
    )


def _apply_objective_tool_constraints(
    objective: str,
    tools_by_name: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Remove tools the objective explicitly prohibits for this task.

    This is a narrowing only. It never grants a tool or bypasses policy; an
    approval-required tool stays approval-required.
    """
    if not objective or not tools_by_name:
        return dict(tools_by_name)
    aliases: Dict[str, Tuple[str, str]] = {}
    for key, tool in tools_by_name.items():
        if not isinstance(tool, dict):
            continue
        identity = _tool_identity(tool, key)
        for alias in (key, tool.get("model_name"), tool.get("name")):
            if alias:
                aliases[str(alias).lower()] = identity
    if not aliases:
        return dict(tools_by_name)
    prohibited: set[Tuple[str, str]] = set()
    for match in _PROHIBITION_RE.finditer(objective):
        window = objective[match.end():match.end() + 300]
        window = _PROHIBITION_BOUNDARY_RE.split(window, maxsplit=1)[0]
        for token in re.findall(r"[A-Za-z0-9_.:-]+", window):
            identity = aliases.get(token.lower())
            if identity:
                prohibited.add(identity)
    if not prohibited:
        return dict(tools_by_name)
    return {
        key: tool for key, tool in tools_by_name.items()
        if not isinstance(tool, dict) or _tool_identity(tool, key) not in prohibited
    }


def _available_tools(manager: Optional[MCPManager]) -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = []
    if manager is None:
        return tools
    server_names: Dict[str, str] = {}
    try:
        configs = manager.configs()  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        configs = []
    for config in configs:
        if isinstance(config, dict):
            server_id = str(config.get("server_id") or "")
            server_names[server_id] = str(config.get("name") or "")
        else:
            server_id = str(getattr(config, "server_id", "") or "")
            server_names[server_id] = str(getattr(config, "name", "") or "")
    for record in manager.tools():
        try:
            entry = record.to_dict()
        except Exception:
            entry = {"name": getattr(record, "name", "unknown"), "server_id": getattr(record, "server_id", "")}
        entry["server_name"] = server_names.get(str(record.server_id or ""), "")
        tools.append(entry)
    return tools


def _tool_index(manager: Optional[MCPManager]) -> Dict[str, Dict[str, Any]]:
    """Index tools by collision-safe model name, with unambiguous raw aliases.

    Two MCP servers may expose the same raw tool name. A bare-name index would
    silently discard one server's tool and could route a step to the wrong
    server. Model-visible names always include the server identity; bare names
    are kept only when they identify exactly one discovered tool.
    """
    tools = _available_tools(manager)
    pairs = [
        (str(tool.get("server_id") or ""), str(tool.get("name") or ""))
        for tool in tools
        if str(tool.get("server_id") or "") and str(tool.get("name") or "")
    ]
    raw_counts: Dict[str, int] = {}
    for _, raw_name in pairs:
        raw_counts[raw_name] = raw_counts.get(raw_name, 0) + 1

    index: Dict[str, Dict[str, Any]] = {}
    for tool in tools:
        server_id = str(tool.get("server_id") or "")
        raw_name = str(tool.get("name") or "")
        if not server_id or not raw_name:
            continue
        model_name = model_tool_name(server_id, raw_name, pairs)
        entry = dict(tool)
        entry["model_name"] = model_name
        index[model_name] = entry
        if raw_counts.get(raw_name, 0) == 1:
            index.setdefault(raw_name, entry)
    return index


_CAPABILITY_VERBS: Dict[str, Tuple[str, ...]] = {
    "retrieve": (
        "retrieve", "get", "fetch", "read", "query", "search", "find",
        "lookup", "load", "inspect", "list",
    ),
    "transform": (
        "transform", "convert", "normalize", "format", "derive", "compute",
        "summarize", "translate",
    ),
    "submit": (
        "submit", "send", "post", "write", "store", "save", "create",
        "update", "publish", "transmit", "push", "put", "apply", "set",
    ),
}
_PLAN_STOPWORDS = {
    "a", "an", "and", "another", "from", "in", "into", "it", "of", "on",
    "one", "or", "other", "returned", "second", "service", "services",
    "that", "the", "then", "this", "to", "use", "using", "value", "values",
    "with", "connected", "available", "actual", "result", "results",
}
_OBJECTIVE_CLAUSE_RE = re.compile(
    r"\b(?:then|next|after that|afterwards|and then)\b\s*|[,;]\s*|\band\s+",
    re.IGNORECASE,
)


def _word_tokens(text: Any) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def _tool_descriptor(tool: Dict[str, Any]) -> str:
    """Build a bounded capability description from safe MCP tool metadata."""
    parts: List[str] = [
        str(tool.get("model_name") or ""),
        str(tool.get("name") or ""),
        str(tool.get("server_id") or ""),
        str(tool.get("server_name") or ""),
        str(tool.get("description") or ""),
    ]
    schema = tool.get("input_schema")
    if isinstance(schema, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for key, value in properties.items():
                parts.append(str(key))
                if isinstance(value, dict):
                    parts.append(str(value.get("description") or ""))
                    parts.append(str(value.get("type") or ""))
    annotations = tool.get("annotations")
    if isinstance(annotations, dict):
        for key in ("readOnlyHint", "destructiveHint", "openWorldHint", "title"):
            if key in annotations:
                parts.append(str(annotations.get(key)))
    parts.append(str(tool.get("policy_class") or ""))
    return " ".join(part for part in parts if part)[:6000]


def _intent_scores(text: Any) -> Dict[str, int]:
    tokens = _word_tokens(text)
    return {
        intent: sum(1 for verb in verbs if verb in tokens)
        for intent, verbs in _CAPABILITY_VERBS.items()
    }


def _intent_from_text(text: Any) -> str:
    scores = _intent_scores(text)
    best = max(scores, key=lambda key: scores[key])
    return best if scores[best] > 0 else ""


def _split_objective_clauses(objective: str) -> List[str]:
    normalized = re.sub(r"\s+", " ", str(objective or "")).strip()
    if not normalized:
        return []
    return [
        clause.strip(" .;,")
        for clause in _OBJECTIVE_CLAUSE_RE.split(normalized)
        if clause.strip(" .;,")
    ][:MAX_EXECUTION_STEPS]


def _best_tool_for_intent(
    text: Any,
    intent: str,
    tools_by_name: Dict[str, Dict[str, Any]],
    used_tools: set[str],
    used_servers: set[str],
    require_distinct_server: bool = False,
) -> Tuple[Optional[Dict[str, Any]], int]:
    objective_tokens = _word_tokens(text) - _PLAN_STOPWORDS
    best: Optional[Dict[str, Any]] = None
    best_score = 0
    for name, tool in tools_by_name.items():
        if name in used_tools:
            continue
        descriptor = _tool_descriptor(tool)
        if _intent_scores(descriptor).get(intent, 0) == 0:
            continue
        tool_tokens = _word_tokens(descriptor)
        score = 1 + len(objective_tokens & tool_tokens)
        server_id = str(tool.get("server_id") or "")
        if require_distinct_server and server_id and server_id in used_servers:
            score -= 100
        annotations = tool.get("annotations")
        read_only = isinstance(annotations, dict) and annotations.get("readOnlyHint") is True
        if intent == "submit" and read_only:
            score -= 10
        if score > best_score:
            best, best_score = tool, score
    return best, best_score


def _risk_for_selected_tool(name: str, tools_by_name: Dict[str, Dict[str, Any]]) -> Tuple[str, bool]:
    risk, _ = _risk_for_tools([name], tools_by_name)
    policy = str((tools_by_name.get(name) or {}).get("policy_class") or "approval_required")
    return risk, policy != POLICY_ALLOWED


def _plan_step_for_clause(
    step_id: str,
    clause: str,
    intent: str,
    tool_name: str,
    tools_by_name: Dict[str, Dict[str, Any]],
    dependencies: List[str],
    score: int,
) -> PlanStep:
    risk, approval = _risk_for_selected_tool(tool_name, tools_by_name)
    return PlanStep(
        step_id=step_id,
        description=f"Use an available connected-service capability to {clause}.",
        expected_outcome=f"The requested outcome is achieved: {clause}.",
        dependencies=list(dependencies),
        required_capabilities=[intent],
        required_tools=[tool_name],
        risk_classification=risk,
        approval_required=approval,
        completion_criteria=f"Actual tool evidence verifies that the objective was achieved: {clause}.",
        confidence=min(0.95, 0.65 + max(0, score) * 0.05),
    )


def _capability_plan(objective: str, tools_by_name: Dict[str, Dict[str, Any]]) -> List[PlanStep]:
    """Plan from MCP metadata and outcome clauses without hardcoded tool names."""
    if not tools_by_name:
        return []
    steps: List[PlanStep] = []
    used_tools: set[str] = set()
    used_servers: set[str] = set()
    for clause in _split_objective_clauses(objective):
        scores = _intent_scores(clause)
        if not any(scores.values()):
            continue
        intent = max(scores, key=lambda key: scores[key])
        require_distinct = (
            bool(re.search(r"\b(?:another|different|second|other)\b", clause, re.IGNORECASE))
            and bool(used_servers)
        )
        tool, score = _best_tool_for_intent(
            clause, intent, tools_by_name, used_tools, used_servers, require_distinct,
        )
        if tool is None:
            break
        name = str(tool.get("model_name") or tool.get("name") or "")
        if not name:
            break
        step = _plan_step_for_clause(
            f"capability_{len(steps) + 1}",
            clause,
            intent,
            name,
            tools_by_name,
            [steps[-1].step_id] if steps else [],
            score,
        )
        steps.append(step)
        used_tools.add(name)
        server_id = str(tool.get("server_id") or "")
        if server_id:
            used_servers.add(server_id)
        if len(steps) >= MAX_EXECUTION_STEPS - 1:
            break
    if not steps:
        return []
    steps.append(PlanStep(
        step_id="verify_and_summarize",
        description="Verify the actual tool evidence and summarize the outcome against the objective.",
        expected_outcome="A grounded summary based only on verified tool results.",
        dependencies=[steps[-1].step_id],
        required_capabilities=["verification"],
        required_tools=[],
        risk_classification="low",
        approval_required=False,
        completion_criteria="Summary distinguishes verified results, failures, and remaining gaps.",
    ))
    return _normalize_plan_risk(steps, tools_by_name)


def _normalize_plan_risk(
    plan: List[PlanStep], tools_by_name: Dict[str, Dict[str, Any]]
) -> List[PlanStep]:
    for step in plan:
        risk, approval = _risk_for_tools(step.required_tools, tools_by_name)
        if step.required_tools:
            approval = any(
                str((tools_by_name.get(name) or {}).get("policy_class") or "")
                != POLICY_ALLOWED
                for name in step.required_tools
            )
        step.risk_classification = risk
        step.approval_required = bool(approval)
    return plan


def _ground_plan_tools(
    plan: List[PlanStep],
    objective: str,
    tools_by_name: Dict[str, Dict[str, Any]],
) -> Tuple[List[PlanStep], bool]:
    """Bind model-authored steps to tools selected from metadata, not guesswork."""
    used_tools: set[str] = set()
    used_servers: set[str] = set()
    ambiguous = False
    for step in plan:
        if not step.required_tools and not step.required_capabilities:
            continue
        text = " ".join([
            objective,
            step.description,
            step.expected_outcome,
            " ".join(step.required_capabilities),
        ])
        require_distinct = bool(re.search(r"\b(?:another|different|second|other)\b", text, re.IGNORECASE))
        tool, score = _best_tool_for_intent(
            text, _intent_from_text(text), tools_by_name, used_tools, used_servers,
            require_distinct and bool(used_servers),
        )
        if tool is not None:
            name = str(tool.get("model_name") or tool.get("name") or "")
            step.required_tools = [name]
            step.required_capabilities = [_intent_from_text(text)]
            step.confidence = min(0.95, max(step.confidence, 0.65 + max(0, score) * 0.05))
            step.clarifying_question = ""
            used_tools.add(name)
            used_servers.add(str(tool.get("server_id") or ""))
            continue
        if step.required_tools and all(name in tools_by_name for name in step.required_tools):
            step.confidence = max(step.confidence, 0.7)
            continue
        step.required_tools = []
        step.confidence = 0.0
        step.clarifying_question = (
            f"Which connected service capability should be used to {step.description.rstrip('.')}?"
        )
        ambiguous = True
    return _normalize_plan_risk(plan, tools_by_name), ambiguous


def _plan_requires_clarification(plan: List[PlanStep]) -> Optional[str]:
    for step in plan:
        if step.clarifying_question:
            return step.clarifying_question
        if step.required_tools and step.confidence < 0.6:
            return (
                f"Which connected service capability should be used to {step.description.rstrip('.')}?"
            )
    return None


def _objective_intents(objective: str) -> List[str]:
    """Extract distinct outcome verbs from the user's own wording."""
    intents: List[str] = []
    for clause in _split_objective_clauses(objective):
        scores = _intent_scores(clause)
        if not any(scores.values()):
            continue
        intent = max(scores, key=lambda key: scores[key])
        if intent not in intents:
            intents.append(intent)
    return intents


def _plan_covers_objective(
    plan: List[PlanStep],
    objective: str,
    tools_by_name: Dict[str, Dict[str, Any]],
) -> bool:
    """A model plan is usable only when every requested outcome is represented."""
    required = _objective_intents(objective)
    if not required:
        return True
    covered = {
        intent
        for step in plan
        for intent in (step.required_capabilities or [])
        if intent in required and any(
            tool in tools_by_name for tool in (step.required_tools or [])
        )
    }
    return set(required).issubset(covered)


def _tool_evidence_error(
    state: WorkflowState,
    tools_by_name: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    """Refuse to call a task complete when a tool step has no real invocation."""
    missing: List[str] = []
    for step in state.plan:
        if step.status != "completed" or not step.required_tools:
            continue
        expected: set[str] = set()
        for name in step.required_tools:
            tool = tools_by_name.get(name) or {}
            expected.add(name)
            expected.add(str(tool.get("model_name") or name))
            raw_name = str(tool.get("name") or name)
            expected.add(raw_name)
            server_id = str(tool.get("server_id") or "")
            if server_id:
                expected.add(f"{server_id}.{raw_name}")
        verified = any(
            str(item.get("status") or "").lower() == "succeeded"
            and str(item.get("tool_name") or "") in expected
            for item in state.tool_outputs
        )
        if not verified:
            missing.append(step.step_id)
    if not missing:
        return None
    return "Completed tool steps lack successful invocation evidence: " + ", ".join(missing)


def _find_tool(manager: Optional[MCPManager], name: str) -> Optional[Dict[str, Any]]:
    if not name:
        return None
    return _tool_index(manager).get(name)


def _record_result_text(value: Any) -> str:
    if isinstance(value, str):
        # Checkpoints can persist tool results as JSON strings. Unwrap the
        # common {"text": ..., "structured": ...} envelope so dependent steps
        # see the actual tool output instead of the envelope itself.
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                decoded = json.loads(stripped)
            except (TypeError, ValueError):
                decoded = None
            if isinstance(decoded, dict):
                value = decoded
    if isinstance(value, dict):
        text = value.get("text")
        if isinstance(text, str):
            return _text(text, MAX_TOOL_OUTPUT_CHARS).strip()
        structured = value.get("structured")
        if structured is not None:
            return _text(structured, MAX_TOOL_OUTPUT_CHARS).strip()
    return _text(value, MAX_TOOL_OUTPUT_CHARS).strip()


def _tool_call_matches_invocation(call: Dict[str, Any], invocation: Dict[str, Any]) -> bool:
    call_name = str(call.get("name") or call.get("tool_name") or "")
    invocation_name = str(invocation.get("tool_name") or "")
    if not call_name or not invocation_name:
        return False
    if call_name != invocation_name and not call_name.endswith(f"_{invocation_name}"):
        return False
    call_args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    invocation_args = invocation.get("arguments") if isinstance(invocation.get("arguments"), dict) else {}
    try:
        if canonical_json(redact(call_args)) != canonical_json(redact(invocation_args)):
            return False
    except (TypeError, ValueError):
        return False
    call_result = _record_result_text(call.get("result"))
    invocation_result = _record_result_text(invocation.get("result"))
    if not call_result or not invocation_result or call_result == invocation_result:
        return True
    # Provider observations wrap tool output as {"value": ...} while durable
    # MCP records use {"text": ..., "structured": ...}. Compare literal scalars
    # so an observed call is not duplicated with a synthetic invocation ID.
    call_values = {value for _, value in _exact_scalar_values(call.get("result"))}
    invocation_values = {value for _, value in _exact_scalar_values(invocation.get("result"))}
    return bool(call_values and invocation_values and call_values & invocation_values)


def _normalize_tool_status(value: Any, result_text: str = "", error: Any = None) -> Tuple[str, Optional[str]]:
    status = str(value or "succeeded").lower()
    if status == "error":
        status = "failed"
    if status in {"failed", "blocked"} and not error:
        error = result_text[:MAX_TOOL_ERROR_CHARS] or "MCP tool call did not complete"
    return status, str(error) if error else None


def _merge_tool_call_records(
    state: WorkflowState,
    step_id: str,
    output: Any,
    manager: Optional[MCPManager],
) -> None:
    """Merge authoritative MCP invocation records with provider observations.

    Invariants:
    - state.tool_calls contains only actual dispatch records (with server_id).
    - Synthetic provider observations are stored in state.tool_outputs only,
      never in state.tool_calls, so invocation counts remain accurate.
    """
    invocations = manager.invocations() if manager is not None else []
    provider_calls = output.get("tool_calls") if isinstance(output, dict) else None
    if not isinstance(provider_calls, list):
        provider_calls = []
    seen = {tc.invocation_id for tc in state.tool_calls if tc.invocation_id}

    for invocation in invocations:
        invocation_id = str(invocation.get("invocation_id") or "")
        if not invocation_id or invocation_id in seen:
            continue
        result_text = _record_result_text(invocation.get("result"))
        status, error = _normalize_tool_status(invocation.get("status"), result_text, invocation.get("error"))
        arguments = invocation.get("arguments") if isinstance(invocation.get("arguments"), dict) else {}
        raw_result = invocation.get("result")
        record = ToolCallRecord(
            invocation_id=invocation_id,
            step_id=step_id,
            server_id=str(invocation.get("server_id") or ""),
            tool_name=str(invocation.get("tool_name") or ""),
            arguments=arguments,
            result=raw_result if isinstance(raw_result, dict) else ({"value": raw_result} if raw_result is not None else None),
            error=error,
            status=status,
            duration_ms=int(invocation.get("duration_ms") or 0),
        )
        state.tool_calls.append(record)
        state.tool_outputs.append({
            "step_id": step_id,
            "server_id": record.server_id,
            "tool_name": record.tool_name,
            "arguments": record.arguments,
            "status": record.status,
            "result": _text(record.result, MAX_TOOL_OUTPUT_CHARS),
            "error": record.error,
            "duration_ms": record.duration_ms,
        })
        seen.add(invocation_id)

    for call in provider_calls:
        if not isinstance(call, dict):
            continue
        if any(_tool_call_matches_invocation(call, invocation) for invocation in invocations):
            continue
        # Synthetic provider observation: record in tool_outputs only,
        # do NOT append to state.tool_calls to preserve authoritative invocation count.
        invocation_id = str(call.get("invocation_id") or "")
        if not invocation_id:
            invocation_id = f"{step_id}-observed-{len(state.tool_outputs) + 1}"
        result_text = _record_result_text(call.get("result"))
        status, error = _normalize_tool_status(call.get("status"), result_text, call.get("error"))
        arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
        raw_result = call.get("result")
        # Create a lightweight observation record without an invocation_id
        # so it does not inflate authoritative dispatch counts.
        obs_record = ToolCallRecord(
            invocation_id="",
            step_id=step_id,
            server_id="",
            tool_name=str(call.get("name") or call.get("tool_name") or ""),
            arguments=arguments,
            result=raw_result if isinstance(raw_result, dict) else ({"value": raw_result} if raw_result is not None else None),
            error=error,
            status=status,
            duration_ms=int(call.get("duration_ms") or 0),
        )
        # Append only to tool_outputs for observability; NOT to tool_calls.
        state.tool_outputs.append({
            "step_id": step_id,
            "server_id": "",
            "tool_name": obs_record.tool_name,
            "arguments": obs_record.arguments,
            "status": obs_record.status,
            "result": _text(obs_record.result, MAX_TOOL_OUTPUT_CHARS),
            "error": obs_record.error,
            "duration_ms": obs_record.duration_ms,
        })


def _mcp_invocation_scope(state: WorkflowState, invocation: Dict[str, Any]) -> str:
    server_id = str(invocation.get("server_id") or "")
    tool_name = str(invocation.get("tool_name") or "")
    arguments = invocation.get("arguments") if isinstance(invocation.get("arguments"), dict) else {}
    if not server_id or not tool_name:
        return ""
    return action_fingerprint(state.task_id, server_id, tool_name, arguments, state.workspace)


def _record_pending_mcp_approval(
    state: WorkflowState,
    step: PlanStep,
    manager: Optional[MCPManager],
) -> None:
    """Persist the exact MCP action that policy blocked for explicit approval.

    A blocked invocation is ignored when the same exact scope has already been
    granted or when a later non-blocked attempt for that scope exists. This
    prevents a historical blocked record from re-opening an approval loop after
    the approved action has already been executed.
    """
    invocations = manager.invocations() if manager is not None else []
    granted = set(state.granted_approvals or [])
    for idx in range(len(invocations) - 1, -1, -1):
        invocation = invocations[idx]
        if str(invocation.get("status") or "").lower() != "blocked":
            continue
        policy = str(invocation.get("policy_decision") or "")
        error = str(invocation.get("error") or "").lower()
        if policy != "approval_required" and "approval" not in error:
            continue
        scope = _mcp_invocation_scope(state, invocation)
        if not scope:
            continue
        later_nonblocked = any(
            _mcp_invocation_scope(state, later) == scope
            and str(later.get("status") or "").lower() != "blocked"
            for later in invocations[idx + 1:]
        )
        if later_nonblocked:
            if scope in granted:
                state.granted_approvals = [g for g in (state.granted_approvals or []) if g != scope]
                granted.discard(scope)
            continue
        if scope in granted:
            # A grant is outstanding but not yet executed; do not re-open approval.
            continue
        server_id = str(invocation.get("server_id") or "")
        tool_name = str(invocation.get("tool_name") or "")
        arguments = invocation.get("arguments") if isinstance(invocation.get("arguments"), dict) else {}
        _set_pending_approval(
            state,
            scope,
            scope,
            "mcp_tool",
            reason=f"Approve exact MCP action {server_id}.{tool_name}",
            step_id=step.step_id,
            server_id=server_id,
            tool_name=tool_name,
            arguments=redact(arguments),
            invocation_id=str(invocation.get("invocation_id") or ""),
        )
        _event(state.task_id, "approval_required", {
            "step_id": step.step_id,
            "scope": scope,
            "server_id": server_id,
            "tool_name": tool_name,
        })
        return


def _risk_for_tools(tool_names: List[str], tools_by_name: Dict[str, Dict[str, Any]]) -> Tuple[str, bool]:
    risk = "low"
    approval = False
    for name in tool_names:
        tool = tools_by_name.get(name) or {}
        policy = str(tool.get("policy_class") or "approval_required")
        lowered = name.lower()
        if policy != "allowed" or any(w in lowered for w in ["write", "delete", "exec", "run", "install", "send", "post", "publish"]):
            approval = approval or policy != "allowed"
            risk = "high" if approval else risk
        if any(w in lowered for w in ["fetch", "search", "web", "http"]):
            risk = "medium" if risk == "low" else risk
    return risk, approval


def _validate_plan(state: WorkflowState, plan: List[PlanStep], tools_by_name: Dict[str, Dict[str, Any]]) -> Tuple[bool, str]:
    if not plan:
        return False, "Plan must contain at least one step"
    if len(plan) > MAX_EXECUTION_STEPS:
        return False, f"Plan exceeds maximum execution steps ({MAX_EXECUTION_STEPS})"
    seen: set[str] = set()
    for step in plan:
        if not step.step_id or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", step.step_id):
            return False, f"Invalid step ID: {step.step_id!r}"
        if step.step_id in seen:
            return False, f"Duplicate step ID: {step.step_id}"
        seen.add(step.step_id)
        if not step.description.strip() or not step.expected_outcome.strip() or not step.completion_criteria.strip():
            return False, f"Step {step.step_id} is missing required fields"
        if step.risk_classification not in {"low", "medium", "high"}:
            return False, f"Step {step.step_id} has invalid risk classification"
        for dep in step.dependencies:
            if dep not in {s.step_id for s in plan}:
                return False, f"Step {step.step_id} has unknown dependency {dep}"
        for tool in step.required_tools:
            if tool not in tools_by_name:
                return False, f"Step {step.step_id} references unknown tool {tool}"
    # cycle detection
    deps = {s.step_id: list(s.dependencies) for s in plan}
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> bool:
        if node in visited:
            return False
        if node in visiting:
            return True
        visiting.add(node)
        for dep in deps.get(node, []):
            if visit(dep):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    for s in plan:
        if visit(s.step_id):
            return False, "Plan contains cyclic dependencies"
    # dependency ordering sanity: no forward-only impossible order beyond cycle; DFS is enough
    return True, ""


GENERATION_INTENT_RE = re.compile(
    r"\b(create|build|generate|scaffold|bootstrap|implement|make|develop|write)\b.{0,80}\b(app|application|project|service|api|cli|website|web app|backend|frontend|full[- ]?stack|script|tool|library|repo|repository|codebase)\b",
    re.IGNORECASE | re.DOTALL,
)


def _has_generation_intent(state: WorkflowState) -> bool:
    obj = state.objective or state.user_input or ""
    return bool(GENERATION_INTENT_RE.search(obj)) or state.runtime_context.get("task_kind") == "create"


def _is_generation_task(state: WorkflowState) -> bool:
    return bool(state.generation.get("enabled") or _has_generation_intent(state))


def _require_generation_workspace(state: WorkflowState) -> bool:
    if not _is_generation_task(state) or state.workspace:
        return True
    failure = (
        "This objective requires file creation or repair, but no authorized workspace was supplied. "
        "Re-run with `agent run --workspace <dir>` or `agent create --workspace <dir>`. No files were created."
    )
    _mark_terminal(state, ExecutionStatus.FAILED, "Authorized workspace required", failure)
    state.current_step = "workspace_required"
    _event(state.task_id, "task_failed", {"error": failure})
    _persist_task_state(state)
    return False


def _generation_evidence_error(state: WorkflowState) -> Optional[str]:
    """Return why a generation task cannot be reported as fully completed."""
    if state.generation.get("plan_only"):
        return None

    applied = state.generation.get("applied")
    if not isinstance(applied, list) or not applied:
        return "No generated files were applied to the authorized workspace."

    try:
        workspace = gen.canonicalize_workspace(state.workspace)
    except Exception as exc:  # noqa: BLE001
        return f"The authorized workspace is no longer valid: {exc}"

    saw_applied_file = False
    for record in applied:
        if not isinstance(record, dict):
            continue
        path = record.get("path")
        operation = record.get("operation")
        status = record.get("status")
        if not isinstance(path, str):
            continue
        try:
            target = gen.validate_relative_path(workspace, path)
        except Exception:  # noqa: BLE001
            continue
        if operation == "write" and status == "written" and target.is_file():
            saw_applied_file = True
        elif operation == "delete" and status in {"deleted", "missing"} and not target.exists():
            saw_applied_file = True
    if not saw_applied_file:
        return "No applied file could be verified in the authorized workspace."

    validations = state.generation.get("validation_results")
    if not isinstance(validations, list):
        return "No validation command output was recorded."
    for record in validations:
        if isinstance(record, dict) and record.get("status") == "succeeded" and "exit_code" in record:
            return None
    return "No successful allowlisted validation command output was recorded."


def _default_generation_plan(state: WorkflowState) -> List[PlanStep]:
    return [
        PlanStep(
            step_id="analyze_requirements",
            description="Analyze the software requirement and produce a structured project specification.",
            expected_outcome="A validated project specification with objective, stack, structure, and validation requirements.",
            dependencies=[],
            required_capabilities=["reasoning"],
            required_tools=[],
            risk_classification="low",
            approval_required=False,
            completion_criteria="Project specification is complete enough to plan file generation.",
        ),
        PlanStep(
            step_id="plan_project",
            description="Create a validated project plan and file manifest for the authorized workspace.",
            expected_outcome="A concrete file manifest and validation plan with no unsafe paths.",
            dependencies=["analyze_requirements"],
            required_capabilities=["planning"],
            required_tools=[],
            risk_classification="low",
            approval_required=False,
            completion_criteria="Plan includes file manifest, validations, and risk classification.",
        ),
        PlanStep(
            step_id="generate_files",
            description="Generate project source files as structured file operations and stage them in the authorized workspace.",
            expected_outcome="All planned files are generated, validated, and staged for review/apply.",
            dependencies=["plan_project"],
            required_capabilities=["filesystem_write"],
            required_tools=[],
            risk_classification="high",
            approval_required=True,
            completion_criteria="Staged files exist and pass manifest/path validation.",
        ),
        PlanStep(
            step_id="validate_project",
            description="Run applicable validation checks against the generated project in the authorized workspace.",
            expected_outcome="Validation commands execute and produce captured results.",
            dependencies=["generate_files"],
            required_capabilities=["controlled_execution"],
            required_tools=[],
            risk_classification="medium",
            approval_required=True,
            completion_criteria="Validation results are captured with actual command outputs.",
        ),
        PlanStep(
            step_id="repair_project",
            description="Diagnose validation failures and apply bounded focused repairs if needed.",
            expected_outcome="Failures are repaired within limits or reported truthfully.",
            dependencies=["validate_project"],
            required_capabilities=["filesystem_write", "controlled_execution"],
            required_tools=[],
            risk_classification="high",
            approval_required=True,
            completion_criteria="Project is revalidated or repair limit/failure is recorded.",
        ),
        PlanStep(
            step_id="final_report",
            description="Produce a verified final project report based on actual files and validation results.",
            expected_outcome="Final report includes location, files, checks, and limitations.",
            dependencies=["repair_project"],
            required_capabilities=["verification"],
            required_tools=[],
            risk_classification="low",
            approval_required=False,
            completion_criteria="Report reflects actual task state and verification outcomes.",
        ),
    ]


def _default_plan(objective: str, tools_by_name: Dict[str, Dict[str, Any]]) -> List[PlanStep]:
    text = objective.lower()
    steps: List[PlanStep] = []
    has_web_search = "web_search" in tools_by_name
    has_fetch = "fetch_url" in tools_by_name
    has_python = "run_python" in tools_by_name

    if has_web_search and any(k in text for k in ["search", "find", "look up", "documentation", "docs", "official"]):
        steps.append(PlanStep(
            step_id="search",
            description="Search for relevant authoritative sources for the objective.",
            expected_outcome="Search results identifying relevant official or authoritative URLs.",
            dependencies=[],
            required_capabilities=["web_search"],
            required_tools=["web_search"],
            risk_classification="medium",
            approval_required=False,
            completion_criteria="At least one relevant source URL or result is returned.",
        ))
    if has_fetch and any(k in text for k in ["fetch", "retrieve", "read", "documentation", "docs", "page", "url", "http", "extract"]):
        deps = ["search"] if any(s.step_id == "search" for s in steps) else []
        steps.append(PlanStep(
            step_id="retrieve",
            description="Retrieve the most relevant page/content needed to satisfy the objective.",
            expected_outcome="Relevant page content or extracted information is retrieved.",
            dependencies=deps,
            required_capabilities=["url_retrieval"],
            required_tools=["fetch_url"],
            risk_classification="medium",
            approval_required=False,
            completion_criteria="Retrieved content contains information relevant to the objective.",
        ))
    if has_python and any(k in text for k in ["python", "calculate", "compute", "run code", "execute", "fibonacci", "program"]):
        dep_list = [steps[-1].step_id] if steps else []
        steps.append(PlanStep(
            step_id="execute_code",
            description="Execute required Python code to produce verifiable output.",
            expected_outcome="Code executes successfully and produces the requested output.",
            dependencies=dep_list,
            required_capabilities=["controlled_code_execution"],
            required_tools=["run_python"],
            risk_classification="medium",
            approval_required=False,
            completion_criteria="Program output is captured and matches the requested computation.",
        ))

    if not steps:
        # informational/default single step
        steps.append(PlanStep(
            step_id="respond",
            description="Analyze the objective using available runtime context and produce a factual response.",
            expected_outcome="A factual response that addresses the objective or clearly states limitations.",
            dependencies=[],
            required_capabilities=["reasoning"],
            required_tools=[],
            risk_classification="low",
            approval_required=False,
            completion_criteria="Response addresses the objective without fabricating unavailable results.",
        ))
    else:
        deps = [steps[-1].step_id]
        steps.append(PlanStep(
            step_id="verify_and_summarize",
            description="Verify collected evidence and summarize what was accomplished against the objective.",
            expected_outcome="A verified final summary with evidence and any remaining gaps.",
            dependencies=deps,
            required_capabilities=["verification"],
            required_tools=[],
            risk_classification="low",
            approval_required=False,
            completion_criteria="Final response distinguishes completed, verified, failed, and remaining work.",
        ))

    # Normalize risk/approval based on tools.
    for step in steps:
        risk, approval = _risk_for_tools(step.required_tools, tools_by_name)
        step.risk_classification = risk
        if step.required_tools:
            # trust explicit policy from tool metadata
            approval = any(str((tools_by_name.get(t) or {}).get("policy_class") or "") != "allowed" for t in step.required_tools)
        step.approval_required = bool(approval)
    return steps[:MAX_EXECUTION_STEPS]


def _replan_remaining_plan(
    state: WorkflowState,
    tools_by_name: Dict[str, Dict[str, Any]],
) -> List[PlanStep]:
    """Rebuild only the remaining work without discarding explicit tool intent.

    A recovery replan must not broaden the task. If the objective explicitly
    named tools, those names remain binding; otherwise fall back to the default
    planner over the already-constrained tool index.
    """
    explicit = _plan_from_explicit_tools(state.objective, tools_by_name)
    if explicit:
        return explicit
    if _is_generation_task(state):
        return _default_generation_plan(state)
    return _default_plan(state.objective, tools_by_name)


def _set_plan(state: WorkflowState, plan: List[PlanStep]) -> None:
    state.plan = plan
    state.pending_steps = [s.step_id for s in plan if s.status == "pending"]
    state.completed_steps = [s.step_id for s in plan if s.status == "completed"]
    state.failed_steps = [s.step_id for s in plan if s.status in {"failed", "skipped"}]
    state.current_step_index = -1
    state.current_step_id = None


def _plan_status_sync(state: WorkflowState) -> None:
    pending, completed, failed = [], [], []
    for s in state.plan:
        if s.status == "completed":
            completed.append(s.step_id)
        elif s.status in {"failed", "skipped"}:
            failed.append(s.step_id)
        elif s.status == "pending":
            pending.append(s.step_id)
        else:
            # running/waiting states remain pending for scheduling purposes
            pending.append(s.step_id)
    state.pending_steps = pending
    state.completed_steps = completed
    state.failed_steps = failed


def _next_runnable_step(state: WorkflowState) -> Optional[PlanStep]:
    completed = set(state.completed_steps)
    failed = set(state.failed_steps)
    for idx, step in enumerate(state.plan):
        if step.status != "pending":
            continue
        ready = True
        for dep in step.dependencies:
            if dep in completed:
                continue
            if step.step_id == "repair_project" and dep == "validate_project" and dep in failed:
                continue
            ready = False
            break
        if ready:
            state.current_step_index = idx
            state.current_step_id = step.step_id
            return step
    return None


def _record_transition(state: WorkflowState, from_node: str, to_node: str, reason: str = "") -> None:
    state.transitions.append(Transition(from_node=from_node, to_node=to_node, reason=reason))
    if len(state.transitions) > 200:
        state.transitions = state.transitions[-200:]


def _mark_terminal(state: WorkflowState, execution_status: ExecutionStatus, summary: str, failure_reason: Optional[str] = None) -> None:
    state.execution_status = execution_status.value
    state.result_summary = summary
    state.failure_reason = failure_reason
    state.completed_at = state.completed_at or time.time()
    if execution_status.value in _WAITING_STATUSES and state.paused_at is None:
        state.paused_at = time.time()
    state.wall_clock_ms = _elapsed_ms(state)
    if execution_status != ExecutionStatus.WAITING_FOR_APPROVAL:
        # A terminal state must not retain an approval checkpoint that would
        # make a failed or completed task look resumable through a stale scope.
        state.generation.pop("pending_approval", None)
    if execution_status == ExecutionStatus.FULLY_COMPLETED:
        state.state = TaskState.SUCCEEDED
    elif execution_status == ExecutionStatus.CANCELLED:
        state.state = TaskState.CANCELLED
        state.cancelled = True
    elif execution_status == ExecutionStatus.WAITING_FOR_APPROVAL:
        # Protocol terminal statuses are limited; represent as failed with rich execution_status.
        state.state = TaskState.FAILED
        state.failure_reason = failure_reason or "Approval required before continuing"
    else:
        state.state = TaskState.FAILED
        if not state.failure_reason and execution_status in {ExecutionStatus.FAILED, ExecutionStatus.TIMED_OUT, ExecutionStatus.PARTIALLY_COMPLETED, ExecutionStatus.WAITING_FOR_USER_INPUT}:
            state.failure_reason = failure_reason or summary


def _model_output_contradicts_evidence(text: Any) -> bool:
    lowered = str(text or "").lower()
    return any(
        phrase in lowered
        for phrase in (
            "requires explicit approval",
            "no approval was provided",
            "without explicit approval",
            "was blocked",
            "cannot be achieved",
            "will not proceed",
            "not proceed with the submission",
        )
    )


def _final_response(state: WorkflowState) -> Dict[str, Any]:
    tools_used = []
    seen = set()
    for tc in state.tool_calls:
        key = (tc.server_id, tc.tool_name)
        if key in seen:
            continue
        seen.add(key)
        tools_used.append({"server_id": tc.server_id, "tool_name": tc.tool_name})
    completed = [s.to_dict() for s in state.plan if s.status == "completed"]
    failed = [s.to_dict() for s in state.plan if s.status in {"failed", "skipped"}]
    remaining = [s.to_dict() for s in state.plan if s.status not in {"completed", "failed", "skipped"}]
    verification = [e.to_dict() for e in state.evaluation_results[-10:]]
    evidence = state.tool_outputs[-10:]
    status_label = {
        ExecutionStatus.FULLY_COMPLETED.value: "Fully completed",
        ExecutionStatus.PARTIALLY_COMPLETED.value: "Partially completed",
        ExecutionStatus.FAILED.value: "Failed",
        ExecutionStatus.WAITING_FOR_APPROVAL.value: "Waiting for approval",
        ExecutionStatus.WAITING_FOR_USER_INPUT.value: "Waiting for user input",
        ExecutionStatus.CANCELLED.value: "Cancelled",
        ExecutionStatus.TIMED_OUT.value: "Timed out",
    }.get(state.execution_status, state.execution_status)

    lines = [
        f"Status: {status_label}",
        f"Objective: {state.objective or state.user_input}",
        f"Completed steps: {len(completed)}/{len(state.plan)}",
    ]
    if tools_used:
        lines.append("Tools used: " + ", ".join(f"{t['server_id']}.{t['tool_name']}" if t.get('server_id') else t['tool_name'] for t in tools_used))
    verified_values: List[str] = []
    sensitive_key = re.compile(r"(?i)(token|secret|password|credential|api[_-]?key|authorization)")
    for output in state.tool_outputs[-10:]:
        if str(output.get("status") or "").lower() != "succeeded":
            continue
        text = _record_result_text(output.get("result"))
        for label, value in re.findall(r'"([A-Za-z_][A-Za-z0-9_]*)"\s*:\s*"([^"\\]{1,160})"', text):
            if sensitive_key.search(label):
                continue
            entry = f"{label}={value[:120]}"
            if entry not in verified_values:
                verified_values.append(entry)
    if verified_values:
        lines.append("Verified values: " + ", ".join(verified_values[:8]))
    if state.failure_reason:
        lines.append(f"Issue: {state.failure_reason}")
    if remaining:
        lines.append("Remaining: " + "; ".join(s["description"] for s in remaining[:5]))
    model_output = "\n".join(lines)

    return {
        "execution_status": state.execution_status,
        "objective": state.objective or state.user_input,
        "intended": [s.to_dict() for s in state.plan],
        "completed_steps": completed,
        "failed_steps": failed,
        "remaining_steps": remaining,
        "tools_used": tools_used,
        "tool_calls": [tc.to_dict() for tc in state.tool_calls],
        "tool_outputs": evidence,
        "verification": verification,
        "recovery_history": [r.to_dict() for r in state.recovery_history],
        "wall_clock_ms": state.wall_clock_ms,
        "approval_wait_ms": state.approval_wait_ms,
        "summary": state.result_summary,
        "failure_reason": state.failure_reason,
        "model_output": model_output,
    }



# ---------------------------------------------------------------------------
# Graph nodes
# ---------------------------------------------------------------------------


async def node_normalize(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.state = TaskState.STARTING
    state.current_step = "understanding_objective"
    state.graph_steps += 1
    state.wall_clock_ms = _elapsed_ms(state)
    state.started_at = state.started_at or time.time()
    state.objective = _normalize_objective(state.user_input)
    details = provider_details()
    state.persistent_state["execution"] = details
    state.persistent_state.setdefault("limits", {
        "max_plan_revisions": MAX_PLAN_REVISIONS,
        "max_execution_steps": MAX_EXECUTION_STEPS,
        "max_retries_per_step": MAX_RETRIES_PER_STEP,
        "max_tool_calls_per_task": MAX_TOOL_CALLS_PER_TASK,
        "max_model_calls_per_task": MAX_MODEL_CALLS_PER_TASK,
        "max_wall_clock_ms": MAX_WALL_CLOCK_MS,
        "max_tool_output_chars": MAX_TOOL_OUTPUT_CHARS,
        "max_model_context_chars": MAX_MODEL_CONTEXT_CHARS,
    })

    if not _require_generation_workspace(state):
        return state_to_checkpoint(state)

    if state.workspace:
        try:
            ws = gen.canonicalize_workspace(state.workspace)
            state.workspace = str(ws)
            state.runtime_context.setdefault("workspace", {})
            state.runtime_context["workspace"] = {"path": state.workspace, "authorized": True}
        except Exception as exc:  # noqa: BLE001
            _mark_terminal(state, ExecutionStatus.FAILED, "Invalid or unauthorized workspace", str(exc))
            state.current_step = "workspace_invalid"
            _event(state.task_id, "task_failed", {"error": str(exc)})
            _persist_task_state(state)
            return state_to_checkpoint(state)

    if _is_generation_task(state):
        state.generation = dict(state.generation or {})
        plan_only = bool(state.generation.get("plan_only")) or "[PLAN ONLY]" in (state.user_input or "").upper()
        state.generation.update({
            "enabled": True,
            "plan_only": plan_only,
            "status": state.generation.get("status") or "planning",
            "workspace": state.workspace,
            "spec": state.generation.get("spec") or {},
            "manifest": state.generation.get("manifest") or [],
            "staged": state.generation.get("staged") or {},
            "applied": state.generation.get("applied") or [],
            "validation_results": state.generation.get("validation_results") or [],
            "repair_attempts": int(state.generation.get("repair_attempts") or 0),
            "max_repair_attempts": gen.MAX_REPAIR_ATTEMPTS,
            "approvals": state.generation.get("approvals") or {},
            "report": state.generation.get("report") or {},
        })
        if not state.generation.get("resumed"):
            _event(state.task_id, "generation.started", {"workspace": state.workspace, "plan_only": plan_only})

    # Resume: reset waiting approval/input steps if approvals/grants present.
    if state.granted_approvals or state.execution_status in _WAITING_STATUSES:
        _close_wait_pause(state)
        for s in state.plan:
            if s.status in {"waiting_approval", "waiting_input"}:
                s.status = "pending"
        if state.execution_status in _WAITING_STATUSES:
            state.failure_reason = None
        pending = state.generation.get("pending_approval")
        if isinstance(pending, dict) and pending.get("action") == "mcp_tool":
            scope = str(pending.get("scope") or "")
            if scope and scope in (state.granted_approvals or []):
                # The exact fingerprint grant is now durable on this resumed
                # execution. Do not keep advertising a pending approval.
                state.generation.pop("pending_approval", None)

    state.state = TaskState.RUNNING
    state.execution_status = ExecutionStatus.RUNNING.value
    _record_transition(state, "start", "normalize", "task accepted")
    _event(state.task_id, "workflow_started", {"provider": details.get("name"), "objective": state.objective, "generation": bool(state.generation.get("enabled"))})
    _persist_task_state(state)
    return state_to_checkpoint(state)


async def _build_plan_with_model(state: WorkflowState, tools: List[Dict[str, Any]]) -> Optional[List[PlanStep]]:
    if selected_provider() != "ollama":
        return None
    tool_desc = [{
        "name": t.get("model_name") or t.get("name"),
        "raw_name": t.get("name", ""),
        "server_id": t.get("server_id") or "",
        "server_name": t.get("server_name") or "",
        "description": t.get("description", ""),
        "input_schema": t.get("input_schema") or {},
        "annotations": t.get("annotations") or {},
        "policy_class": t.get("policy_class", ""),
    } for t in tools[:40]]
    prompt = (
        "Create a JSON execution plan for a user objective. Return ONLY JSON with key 'steps' as an array. "
        "Each step must have: step_id, description, expected_outcome, dependencies (array of step_id), "
        "required_capabilities (array of semantic capabilities), required_tools (array of exact available tool names), "
        "risk_classification (low|medium|high), approval_required (boolean), completion_criteria, confidence (0-1), "
        "clarifying_question (empty when confident). Select tools from their names, descriptions, input schemas, "
        "server identity and the objective's requested outcomes; do not require the user to name internal tools. "
        "Order dependent steps so earlier real results are available to later steps. Do not invent tools. "
        "Respect explicit prohibitions and allowlists in the objective: never include a tool the objective says "
        "not to use, and when it says to use exactly one tool, plan only that tool. "
        "Use empty required_tools only for reasoning/verification steps. If no available tool confidently matches "
        "an outcome, set confidence below 0.6 and ask one specific clarifying question.\n\n"
        f"Objective: {state.objective}\nAvailable tools: {json.dumps(tool_desc, ensure_ascii=False)}\n"
    )
    try:
        out = await _await_with_cancellation(
            asyncio.to_thread(
                invoke_provider, prompt, None,
                "You are a planning component. Output strict JSON only.", [],
                state.runtime_context,
            ),
            state.task_id,
        )
        state.model_calls += 1
        text = str((out or {}).get("model_output") or "")
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        data = json.loads(match.group(0))
        raw_steps = data.get("steps") if isinstance(data, dict) else None
        if not isinstance(raw_steps, list):
            return None
        plan: List[PlanStep] = []
        for i, raw in enumerate(raw_steps[:MAX_EXECUTION_STEPS]):
            if not isinstance(raw, dict):
                continue
            step_id = str(raw.get("step_id") or f"step_{i+1}")
            step_id = re.sub(r"[^A-Za-z0-9_.:-]", "_", step_id)[:64] or f"step_{i+1}"
            req_tools = [str(t) for t in (raw.get("required_tools") or []) if str(t).strip()]
            plan.append(PlanStep(
                step_id=step_id,
                description=str(raw.get("description") or "").strip()[:500],
                expected_outcome=str(raw.get("expected_outcome") or "").strip()[:500],
                dependencies=[str(d) for d in (raw.get("dependencies") or []) if str(d).strip()],
                required_capabilities=[str(c) for c in (raw.get("required_capabilities") or []) if str(c).strip()],
                required_tools=req_tools,
                risk_classification=str(raw.get("risk_classification") or "low").lower(),
                approval_required=bool(raw.get("approval_required", False)),
                completion_criteria=str(raw.get("completion_criteria") or "").strip()[:500],
                confidence=max(0.0, min(1.0, float(raw.get("confidence", 0.8) or 0.0))),
                clarifying_question=str(raw.get("clarifying_question") or "").strip()[:500],
            ))
        return plan or None
    except WorkflowCancelled:
        raise
    except Exception:
        return None


async def node_plan(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.graph_steps += 1
    state.current_step = "planning"
    state.wall_clock_ms = _elapsed_ms(state)

    if state.wall_clock_ms > MAX_WALL_CLOCK_MS:
        _mark_terminal(state, ExecutionStatus.TIMED_OUT, "Task timed out before planning completed", f"Exceeded maximum wall-clock time ({MAX_WALL_CLOCK_MS}ms)")
        _persist_task_state(state)
        return state_to_checkpoint(state)
    if state.graph_steps > MAX_GRAPH_STEPS:
        _mark_terminal(state, ExecutionStatus.FAILED, "Task exceeded graph step limit during planning", f"Exceeded maximum graph steps ({MAX_GRAPH_STEPS})")
        _persist_task_state(state)
        return state_to_checkpoint(state)
    if not _require_generation_workspace(state):
        return state_to_checkpoint(state)

    manager = _get_manager(state.task_id)
    tools_by_name = _apply_objective_tool_constraints(state.objective, _tool_index(manager))
    tools = list(tools_by_name.values())
    has_mcp = bool(manager is not None and manager.configs())

    # Resume: preserve existing plan/progress when possible.
    if state.plan and (state.plan_revisions > 0 or any(s.status != "pending" for s in state.plan) or state.generation.get("manifest")):
        _plan_status_sync(state)
        state.current_step = "planning_resumed"
        _event(state.task_id, "plan_resumed", {"steps": [s.step_id for s in state.plan]})
        _persist_task_state(state)
        return state_to_checkpoint(state)

    generation_task = _is_generation_task(state)
    if generation_task:
        state.generation["enabled"] = True
        state.generation["status"] = "planned"
        state.generation["workspace"] = state.workspace
        plan = _default_generation_plan(state)
    else:
        use_model_planning = selected_provider() == "ollama"
        # Pass the namespace-aware index so the planner sees exact model-visible
        # tool names, schemas, annotations and server identity.
        model_plan = await _build_plan_with_model(state, list(tools_by_name.values())) if use_model_planning else None
        plan: List[PlanStep] = []
        if model_plan:
            plan, ambiguous = _ground_plan_tools(model_plan, state.objective, tools_by_name)
            covers = _plan_covers_objective(plan, state.objective, tools_by_name)
            if ambiguous or not covers or not any(step.required_tools for step in plan):
                _event(state.task_id, "plan_model_rejected", {
                    "reason": "ambiguous" if ambiguous else "incomplete_outcome_coverage" if not covers else "no_tools",
                })
                plan = _capability_plan(state.objective, tools_by_name)
        else:
            plan = _capability_plan(state.objective, tools_by_name)
        if not plan:
            if tools_by_name and any(_intent_scores(state.objective).values()):
                plan = [PlanStep(
                    step_id="clarification_required",
                    description="Identify a connected service capability that can satisfy the objective.",
                    expected_outcome="The user identifies the missing capability or service.",
                    dependencies=[],
                    required_capabilities=[],
                    required_tools=[],
                    risk_classification="low",
                    approval_required=False,
                    completion_criteria="A specific connected-service capability is available.",
                    confidence=0.0,
                    clarifying_question=(
                        "No connected tool metadata matches this objective. Which connected service capability should be used?"
                    ),
                )]
            else:
                plan = _default_plan(state.objective, tools_by_name)
        explicit_plan = _plan_from_explicit_tools(state.objective, tools_by_name)
        if explicit_plan:
            plan = explicit_plan

    ok, err = _validate_plan(state, plan, tools_by_name)
    if not ok:
        repaired = _default_generation_plan(state) if generation_task else _default_plan(state.objective, tools_by_name)
        ok2, err2 = _validate_plan(state, repaired, tools_by_name)
        if not ok2:
            _mark_terminal(state, ExecutionStatus.FAILED, "Planner produced an invalid plan", err2 or err)
            state.current_step = "planning_failed"
            _event(state.task_id, "plan_rejected", {"error": err2 or err})
            _persist_task_state(state)
            return state_to_checkpoint(state)
        plan = repaired
        _event(state.task_id, "plan_repaired", {"reason": err})

    question = _plan_requires_clarification(plan)
    if question:
        _mark_terminal(
            state,
            ExecutionStatus.WAITING_FOR_USER_INPUT,
            "Clarification required",
            question,
        )
        state.current_step = "clarification_required"
        _event(state.task_id, "clarification_required", {"question": question})
        _persist_task_state(state)
        return state_to_checkpoint(state)

    _set_plan(state, plan)
    state.plan_revisions += 1
    _record_transition(state, "normalize", "plan", "plan created")
    _event(state.task_id, "plan_created", {
        "steps": [s.step_id for s in plan],
        "revision": state.plan_revisions,
    })
    _persist_task_state(state)
    return state_to_checkpoint(state)


def _plan_from_explicit_tools(
    objective: str,
    tools_by_name: Dict[str, Dict[str, Any]],
) -> Optional[List[PlanStep]]:
    """Bind explicitly named tools in the objective to an ordered plan.

    Local planners can omit one of several named tools or merge them into a
    single step. When the objective explicitly names discovered tools, those
    names are binding: each gets its own dependency-ordered step so the later
    step can reuse verified output from the earlier one.
    """
    if not tools_by_name or not objective:
        return None
    # Prohibitions such as "Do not use web_search" are not requested tools.
    positive = re.split(r"\b(?:do not|don't|never|avoid)\b", objective, maxsplit=1, flags=re.IGNORECASE)[0]
    by_lower = {name.lower(): name for name in tools_by_name}
    alternation = "|".join(
        re.escape(name) for name in sorted(tools_by_name, key=len, reverse=True)
    )
    if not alternation:
        return None
    pattern = re.compile(
        rf"(?<![A-Za-z0-9_])({alternation})(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )
    requested: List[str] = []
    seen: set[str] = set()
    for match in pattern.finditer(positive):
        name = by_lower.get(match.group(1).lower())
        if name and name not in seen:
            requested.append(name)
            seen.add(name)
    if not requested:
        return None

    steps: List[PlanStep] = []
    for index, name in enumerate(requested, start=1):
        entry = tools_by_name.get(name) or {}
        step_id = re.sub(r"[^A-Za-z0-9_.:-]", "_", name)[:64] or f"explicit_tool_{index}"
        base_id = step_id
        suffix = 2
        while any(step.step_id == step_id for step in steps):
            step_id = f"{base_id}_{suffix}"
            suffix += 1
        risk, approval = _risk_for_tools([name], tools_by_name)
        approval = str(entry.get("policy_class") or "") != POLICY_ALLOWED
        steps.append(PlanStep(
            step_id=step_id,
            description=f"Call the explicitly requested tool {name} and capture its exact result.",
            expected_outcome=f"{name} returns a real, inspectable tool result.",
            dependencies=[steps[-1].step_id] if steps else [],
            required_capabilities=[],
            required_tools=[name],
            risk_classification=risk,
            approval_required=bool(approval),
            completion_criteria=f"{name} produced a successful tool result that later steps can reuse.",
        ))
    return steps


def _step_needs_tool(step: PlanStep, tools_by_name: Dict[str, Dict[str, Any]]) -> bool:
    return any(t in tools_by_name for t in step.required_tools)


def _select_tool_for_step(state: WorkflowState, step: PlanStep, tools_by_name: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for name in step.required_tools:
        tool = tools_by_name.get(name)
        if tool:
            return tool
    text = (step.description + " " + state.objective).lower()
    if "search" in text and "web_search" in tools_by_name:
        return tools_by_name["web_search"]
    if any(k in text for k in ["fetch", "url", "page", "documentation", "docs"]) and "fetch_url" in tools_by_name:
        return tools_by_name["fetch_url"]
    if any(k in text for k in ["python", "code", "calculate", "compute", "execute"]) and "run_python" in tools_by_name:
        return tools_by_name["run_python"]
    return None


def _model_tools_for_step(
    step: PlanStep,
    model_tools: List[Any],
    tools_by_name: Dict[str, Dict[str, Any]],
    has_prior_evidence: bool,
) -> List[Any]:
    """Expose only the tools a step is authorized to call.

    Plan validation checks required_tools against the namespace-aware index, but
    a model tool loop still sees every discovered tool unless it is narrowed
    here. Without this boundary, a dependent step can silently repeat an
    earlier server's tool instead of calling the required tool on the next
    server. Steps with no required tools are reasoning steps: they may use the
    full tool set only on the first step, and never after prior tool evidence.
    """
    if not model_tools:
        return []
    if step.required_tools:
        allowed: set[str] = set()
        for name in step.required_tools:
            entry = tools_by_name.get(name)
            if entry:
                allowed.add(str(entry.get("model_name") or entry.get("name") or name))
        return [
            tool for tool in model_tools
            if getattr(tool, "name", "") in allowed
        ]
    if has_prior_evidence:
        return []
    allowed = {
        str(entry.get("model_name") or entry.get("name") or name)
        for name, entry in tools_by_name.items()
        if isinstance(entry, dict)
    }
    if allowed:
        return [tool for tool in model_tools if getattr(tool, "name", "") in allowed]
    return list(model_tools)


def _build_tool_arguments(step: PlanStep, tool: Dict[str, Any], state: WorkflowState) -> Dict[str, Any]:
    name = str(tool.get("name") or "")
    objective = state.objective
    prior_text = ""
    for out in state.tool_outputs[-3:]:
        prior_text += "\n" + _text(out.get("result"), 2000)
    if name == "web_search":
        query = objective
        m = re.search(r"(?:for|about)\s+(.+)", objective, re.IGNORECASE)
        if m:
            query = m.group(1)
        query = re.sub(r"\b(search|find|look up|official documentation|documentation|docs|retrieve|summarize|extract)\b", " ", query, flags=re.IGNORECASE)
        query = re.sub(r"\s+", " ", query).strip(" .?:") or objective
        return {"query": query[:200], "max_results": 5}
    if name == "fetch_url":
        url_match = re.search(r"https?://[^\s\"'<>]+", objective)
        if not url_match:
            url_match = re.search(r"https?://[^\s\"'<>]+", prior_text)
        if url_match:
            return {"url": url_match.group(0).rstrip(").,]")}
        return {}
    if name == "run_python":
        lower = objective.lower()
        if "fibonacci" in lower and "20" in lower:
            code = "fib=[0,1]\nfor _ in range(18):\n    fib.append(fib[-1]+fib[-2])\nprint(fib[:20])"
            return {"code": code}
        m = re.search(r"```python\s*(.*?)```", state.user_input, re.DOTALL | re.IGNORECASE)
        if m:
            return {"code": m.group(1).strip()[:20000]}
        return {}
    return {}


async def node_select_next(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.graph_steps += 1
    state.current_step = "selecting_next_step"
    state.wall_clock_ms = _elapsed_ms(state)
    if state.wall_clock_ms > MAX_WALL_CLOCK_MS:
        _mark_terminal(state, ExecutionStatus.TIMED_OUT, "Task timed out", f"Exceeded maximum wall-clock time ({MAX_WALL_CLOCK_MS}ms)")
        _persist_task_state(state)
        return state_to_checkpoint(state)

    _plan_status_sync(state)
    step = _next_runnable_step(state)
    if step is None:
        has_pending = any(s.status == "pending" for s in state.plan)
        if has_pending:
            _mark_terminal(state, ExecutionStatus.PARTIALLY_COMPLETED, "No runnable steps remain", "Dependencies or step states prevent further progress")
        state.current_step_id = None
        state.current_step = "verifying_completion" if not has_pending else "blocked"
        _persist_task_state(state)
        return state_to_checkpoint(state)

    step.status = "running"
    state.current_step = f"executing:{step.step_id}"
    _record_transition(state, "select_next", "execute_step", f"selected {step.step_id}")
    _event(state.task_id, "step_selected", {"step_id": step.step_id, "description": step.description})
    _persist_task_state(state)
    return state_to_checkpoint(state)


def _exact_scalar_values(value: Any, limit: int = 8) -> List[Tuple[str, str]]:
    """Extract literal scalar values from a bounded JSON tool result."""
    text = _record_result_text(value)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return []
    found: List[Tuple[str, str]] = []

    def add_scalar(label: str, item: str) -> None:
        stripped = item.strip()
        if stripped.startswith(("{", "[")):
            try:
                nested = json.loads(stripped)
            except (TypeError, ValueError):
                nested = None
            if isinstance(nested, (dict, list)):
                visit(nested, f"{label}.")
                return
        found.append((label, item))

    def visit(node: Any, prefix: str = "") -> None:
        if len(found) >= limit:
            return
        if isinstance(node, dict):
            for key, item in node.items():
                label = f"{prefix}{key}"
                if isinstance(item, str) and item:
                    add_scalar(label, item)
                elif isinstance(item, (dict, list)):
                    visit(item, f"{label}.")
        elif isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, str) and item:
                    add_scalar(f"{prefix}[{index}]", item)
                elif isinstance(item, (dict, list)):
                    visit(item, f"{prefix}[{index}].")

    visit(parsed)
    return found


def _prior_tool_evidence(state: WorkflowState, limit: int = 6000) -> str:
    """Bounded, server-attributed evidence carried into the next model step."""
    lines: List[str] = []
    for output in state.tool_outputs[-8:]:
        server_id = str(output.get("server_id") or "unknown")
        tool_name = str(output.get("tool_name") or "unknown")
        status = str(output.get("status") or "unknown")
        evidence = _record_result_text(output.get("result"))
        if not evidence:
            evidence = str(output.get("error") or "no result")
        lines.append(f"- [{status}] {server_id}.{tool_name}: {evidence[:2000]}")
        scalars = _exact_scalar_values(output.get("result"))
        if scalars:
            literal = ", ".join(f"{key}={value[:300]}" for key, value in scalars[:4])
            lines.append(f"  Exact values to reuse verbatim: {literal}")
    return "\n".join(lines)[:limit]


async def _invoke_model_for_step(state: WorkflowState, step: PlanStep, manager: Optional[MCPManager], tools: List[Any]) -> Dict[str, Any]:
    conversation_messages = state.persistent_state.get("conversation_messages") or []
    system_prompt = (state.runtime_context.get("system_prompt") or "")
    step_prompt = (
        f"Objective: {state.objective}\n"
        f"Current step: {step.description}\n"
        f"Expected outcome: {step.expected_outcome}\n"
        "Use only the tools allowed for this step. Return a factual result based on actual tool outputs."
    )
    allowed_names = [
        str(getattr(tool, "name", ""))
        for tool in tools
        if str(getattr(tool, "name", ""))
    ]
    if allowed_names:
        step_prompt += f"\nAllowed tools for this step: {', '.join(allowed_names)}"
    if any(name.endswith("run_python") for name in allowed_names):
        step_prompt += (
            "\nFor run_python, the code argument must be valid Python source with real newlines. "
            "Do not put markdown fences, language tags, or BEGIN/END markers inside the argument."
        )
    prior_evidence = _prior_tool_evidence(state)
    if prior_evidence:
        step_prompt += (
            "\nVerified tool results from earlier steps. Copy values from 'Exact values to reuse verbatim' "
            "literally when a dependent call needs them; never substitute JSON punctuation or invented results:\n"
            f"{prior_evidence}"
        )
        unique_values: List[str] = []
        for output in state.tool_outputs[-8:]:
            for _, value in _exact_scalar_values(output.get("result")):
                if value not in unique_values:
                    unique_values.append(value)
        if len(unique_values) == 1:
            step_prompt += f"\nUse this exact value verbatim for the current tool call: {unique_values[0]}"

    def _on_delta(text: str) -> None:
        if not text:
            return
        event = _cancellation_event(state.task_id)
        if event is not None and event.is_set():
            return
        _event(state.task_id, "assistant.delta", {"delta": text})

    if selected_provider() == "ollama":
        prepare_provider()
        warm_provider()
        state.model_calls += 1
        if state.model_calls > MAX_MODEL_CALLS_PER_TASK:
            raise ProviderError("model_call_limit", f"Exceeded maximum model calls per task ({MAX_MODEL_CALLS_PER_TASK})")
        if tools:
            limits = state.persistent_state.get("limits") if isinstance(state.persistent_state.get("limits"), dict) else {}
            remaining_model_calls = MAX_MODEL_CALLS_PER_TASK - state.model_calls + 1
            max_tool_rounds = max(1, min(MAX_TOOL_ROUNDS, remaining_model_calls))
            used_tool_calls = max(len(state.tool_calls), len(manager.invocations()) if manager is not None else 0)
            remaining_tool_calls = MAX_TOOL_CALLS_PER_TASK - used_tool_calls
            if remaining_tool_calls < 1:
                raise ProviderError("tool_call_limit", f"Exceeded maximum tool calls per task ({MAX_TOOL_CALLS_PER_TASK})")
            out = await _await_with_cancellation(
                invoke_with_tools(
                    step_prompt,
                    tools,
                    system_prompt=system_prompt,
                    messages=conversation_messages,
                    max_tool_rounds=max_tool_rounds,
                    max_tool_calls=remaining_tool_calls,
                    max_tool_output_chars=int(limits.get("max_tool_output_chars") or MAX_TOOL_OUTPUT_CHARS),
                ),
                state.task_id,
            )
            model_output = str((out or {}).get("model_output") or "")
            if model_output:
                _on_delta(model_output)
            return out
        out = await _await_with_cancellation(
            asyncio.to_thread(
                invoke_provider,
                step_prompt,
                None,
                system_prompt,
                conversation_messages,
                state.runtime_context,
                _on_delta,
            ),
            state.task_id,
        )
        return out
    # local/deterministic path
    out = await _await_with_cancellation(
        asyncio.to_thread(
            invoke_provider,
            state.objective,
            None,
            system_prompt,
            conversation_messages,
            state.runtime_context,
            _on_delta,
        ),
        state.task_id,
    )
    return out


async def _execute_tool_direct(state: WorkflowState, step: PlanStep, manager: MCPManager, tool: Dict[str, Any]) -> Dict[str, Any]:
    name = str(tool.get("name") or "")
    server_id = str(tool.get("server_id") or "")
    args = _build_tool_arguments(step, tool, state)
    if not args and name in {"fetch_url", "run_python"}:
        return {"status": "failed", "error": f"Could not determine safe arguments for tool {name}", "tool_name": name, "server_id": server_id, "arguments": args}
    policy = str(tool.get("policy_class") or "approval_required")
    _check_cancelled(state.task_id)
    state.selected_tool = {"server_id": server_id, "tool_name": name, "arguments": redact(args)}
    _event(state.task_id, "tool_selected", {"step_id": step.step_id, "tool_name": name, "server_id": server_id})

    # approval gate
    if policy != "allowed":
        step.approval_required = True
        return {"status": "blocked", "error": "approval_required", "tool_name": name, "server_id": server_id, "arguments": args, "policy": policy}

    if len(state.tool_calls) >= MAX_TOOL_CALLS_PER_TASK:
        return {"status": "failed", "error": f"Exceeded maximum tool calls per task ({MAX_TOOL_CALLS_PER_TASK})", "tool_name": name, "server_id": server_id, "arguments": args}

    operation = _begin_pending_operation(
        state,
        "mcp_tool",
        step.step_id,
        action_digest=action_fingerprint(state.task_id, server_id, name, args, state.workspace),
        invocation_id=str(uuid.uuid4()),
        server_id=server_id,
        tool_name=name,
    )
    start = time.time()
    try:
        record = await asyncio.wait_for(
            manager.invoke(server_id, name, args, invocation_id=operation.invocation_id),
            timeout=DEFAULT_TOOL_TIMEOUT_MS / 1000,
        )
        duration = int((time.time() - start) * 1000)
        tc = ToolCallRecord(
            invocation_id=getattr(record, "invocation_id", ""),
            step_id=step.step_id,
            server_id=server_id,
            tool_name=name,
            arguments=redact(args),
            result=redact({"text": getattr(record, "result_text", ""), "structured": getattr(record, "structured_result", None)}),
            error=getattr(record, "error", None),
            status=getattr(record, "status", "failed"),
            duration_ms=duration,
            timestamp=start,
        )
        state.tool_calls.append(tc)
        output = {
            "step_id": step.step_id,
            "server_id": server_id,
            "tool_name": name,
            "arguments": redact(args),
            "status": tc.status,
            "result": _text(tc.result, MAX_TOOL_OUTPUT_CHARS),
            "error": tc.error,
            "duration_ms": duration,
        }
        state.tool_outputs.append(output)
        _event(state.task_id, "tool_observed", {"step_id": step.step_id, "tool_name": name, "status": tc.status})
        _finish_pending_operation(
            state,
            "succeeded" if tc.status == "succeeded" else "failed",
            invocation_id=tc.invocation_id,
            invocation_status=tc.status,
            error=tc.error,
            tool_call=tc.to_dict(),
            tool_output=output,
            last_action_output=output,
        )
        return output
    except asyncio.TimeoutError:
        duration = int((time.time() - start) * 1000)
        err = f"Tool {name} timed out after {DEFAULT_TOOL_TIMEOUT_MS}ms"
        tc = ToolCallRecord(step_id=step.step_id, server_id=server_id, tool_name=name, arguments=redact(args), error=err, status="failed", duration_ms=duration, timestamp=start)
        state.tool_calls.append(tc)
        state.tool_outputs.append({"step_id": step.step_id, "server_id": server_id, "tool_name": name, "arguments": redact(args), "status": "failed", "error": err, "duration_ms": duration})
        _finish_pending_operation(state, "uncertain", invocation_id=operation.invocation_id, invocation_status="timeout", error=err)
        return {"status": "failed", "error": err, "tool_name": name, "server_id": server_id, "arguments": args}
    except Exception as exc:  # noqa: BLE001
        duration = int((time.time() - start) * 1000)
        err = f"{type(exc).__name__}: {exc}"
        tc = ToolCallRecord(step_id=step.step_id, server_id=server_id, tool_name=name, arguments=redact(args), error=err, status="failed", duration_ms=duration, timestamp=start)
        state.tool_calls.append(tc)
        state.tool_outputs.append({"step_id": step.step_id, "server_id": server_id, "tool_name": name, "arguments": redact(args), "status": "failed", "error": err, "duration_ms": duration})
        _finish_pending_operation(state, "uncertain", invocation_id=operation.invocation_id, invocation_status="exception", error=err)
        return {"status": "failed", "error": err, "tool_name": name, "server_id": server_id, "arguments": args}
    finally:
        state.selected_tool = None


def _validation_event_details(result: Any, limit: int = 2000) -> Dict[str, Any]:
    """Bound the real validation output carried by a durable event."""
    if not isinstance(result, dict):
        return {}
    details: Dict[str, Any] = {}
    for key in ("name", "status", "exit_code", "error"):
        if result.get(key) is not None:
            details[key] = result[key]
    for key in ("stdout", "stderr"):
        text = str(result.get(key) or "")
        if text:
            details[key] = text[-limit:]
    return details


def _generation_digest(state: WorkflowState, action: str, payload: Any) -> str:
    workspace = os.path.normcase(str(state.workspace)).lower() if os.name == "nt" else str(state.workspace)
    bound = {"task_id": state.task_id, "workspace": workspace, "action": action, "payload": payload}
    return hashlib.sha256(canonical_json(bound).encode("utf-8")).hexdigest()[:16]


def _gen_scope(state: WorkflowState, name: str, digest: str = "") -> str:
    base = f"generation:{name}:{state.task_id}"
    return f"{base}:{digest}" if digest else base


def _has_grant(state: WorkflowState, scope: str) -> bool:
    return scope in (state.granted_approvals or []) or scope in (state.generation.get("approvals_granted") or [])


def _set_pending_approval(state: WorkflowState, scope: str, digest: str, action: str, **details: Any) -> None:
    state.generation["pending_approval"] = {
        "scope": scope, "digest": digest, "action": action, **details,
    }


def _pending_scope_matches(state: WorkflowState, scope: str, digest: str) -> bool:
    pending = state.generation.get("pending_approval")
    return isinstance(pending, dict) and pending.get("scope") == scope and pending.get("digest") == digest


def _consume_grant(state: WorkflowState, scope: str) -> bool:
    if not _has_grant(state, scope):
        return False
    state.granted_approvals = [g for g in (state.granted_approvals or []) if g != scope]
    existing = [g for g in (state.generation.get("approvals_granted") or []) if g != scope]
    state.generation["approvals_granted"] = existing
    consumed = state.generation.setdefault("consumed_approvals", [])
    if scope not in consumed:
        consumed.append(scope)
    return True


def _balanced_json_objects(text: str):
    """Yield balanced brace-delimited substrings from model output."""
    for start, char in enumerate(text):
        if char != "{":
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            current = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == '"':
                    in_string = False
                continue
            if current == '"':
                in_string = True
            elif current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    yield text[start:index + 1]
                    break


def _escape_internal_json_quotes(candidate: str) -> str:
    """Escape unescaped quotes inside JSON string values.

    Small local models sometimes emit Python triple-quoted strings directly
    inside a JSON content value. A real closing quote is followed by a JSON
    value separator, so other unescaped quotes are source content.
    """
    out: List[str] = []
    in_string = False
    escaped = False
    for index, char in enumerate(candidate):
        if escaped:
            out.append(char)
            escaped = False
            continue
        if char == "\\":
            out.append(char)
            if in_string:
                escaped = True
            continue
        if char == '"':
            if in_string:
                lookahead = index + 1
                while lookahead < len(candidate) and candidate[lookahead].isspace():
                    lookahead += 1
                if lookahead < len(candidate) and candidate[lookahead] in ":,}]":
                    in_string = False
                else:
                    out.append('\\"')
                    continue
            else:
                in_string = True
        out.append(char)
    return "".join(out)


def _parse_model_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract the first balanced JSON object from a model response.

    Models often wrap the requested object in Markdown fences and continue with
    prose containing more braces. A greedy ``{.*}`` match spans those trailing
    examples and discards an otherwise valid repair manifest. A bounded second
    pass recovers strings whose source quotes were not escaped by the model.
    """
    if not isinstance(text, str):
        return None
    for candidate in _balanced_json_objects(text):
        try:
            obj = json.loads(candidate)
        except Exception:
            continue
        return obj if isinstance(obj, dict) else None
    for candidate in _balanced_json_objects(_escape_internal_json_quotes(text)):
        try:
            obj = json.loads(candidate)
        except Exception:
            continue
        return obj if isinstance(obj, dict) else None
    return None


def _normalize_repair_manifest(manifest: Any) -> List[Any]:
    """Collapse repeated paths to their final operation.

    Small models sometimes emit the same path more than once. Applying the
    final operation in order is deterministic and keeps the exact manifest
    that receives approval identical to the manifest that is applied.
    """
    if not isinstance(manifest, list):
        return []
    normalized: List[Any] = []
    by_path: Dict[str, int] = {}
    for item in manifest:
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            normalized.append(item)
            continue
        key = os.path.normcase(path.replace("\\", "/"))
        index = by_path.get(key)
        if index is None:
            by_path[key] = len(normalized)
            normalized.append(item)
        else:
            normalized[index] = item
    return normalized


def _normalize_generated_file_content(manifest: Any) -> List[Any]:
    """Convert escaped newlines when a model wrote literal backslash-n text."""
    if not isinstance(manifest, list):
        return []
    normalized: List[Any] = []
    for item in manifest:
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        content = item.get("content")
        path = str(item.get("path") or "")
        operation = str(item.get("operation") or "write").strip().lower()
        if (operation == "write" and path.lower().endswith(".py")
                and isinstance(content, str) and "\n" not in content and "\\n" in content):
            item = dict(item)
            item["content"] = content.replace("\\n", "\n")
        normalized.append(item)
    return normalized


def _normalize_validation_plan(raw: Any) -> List[gen.ValidationCommand]:
    """Resolve safe commands while rejecting pytest selectors from model plans."""
    if not isinstance(raw, list):
        return []
    commands: List[gen.ValidationCommand] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        argv = gen._resolved_validation_argv(item.get("argv"))
        if argv is None:
            continue
        if argv[1:3] == ["-m", "pytest"] and len(argv) != 4:
            continue
        commands.append(gen.ValidationCommand(
            name=str(item.get("name") or "pytest"),
            argv=argv,
            cwd=str(item.get("cwd") or "."),
            timeout_seconds=int(item.get("timeout_seconds") or gen.DEFAULT_COMMAND_TIMEOUT_SECONDS),
            required=bool(item.get("required", True)),
        ))
    return commands


async def _model_json(state: WorkflowState, prompt: str, system: str, json_mode: bool = False) -> Optional[Dict[str, Any]]:
    if selected_provider() != "ollama":
        return None
    try:
        prepare_provider()
        warm_provider()
        state.model_calls += 1
        if state.model_calls > MAX_MODEL_CALLS_PER_TASK:
            return None
        out = await _await_with_cancellation(
            asyncio.to_thread(
                invoke_provider, prompt, None, system,
                state.persistent_state.get("conversation_messages") or [],
                state.runtime_context,
                json_mode=json_mode,
            ),
            state.task_id,
        )
        return _parse_model_json(str((out or {}).get("model_output") or ""))
    except WorkflowCancelled:
        raise
    except Exception:
        return None


def _default_generation_spec(state: WorkflowState) -> Dict[str, Any]:
    obj = state.objective
    lower = obj.lower()
    stack = "python"
    project_type = "python_app"
    if "fastapi" in lower:
        stack = "python-fastapi"
        project_type = "api_service"
    elif "react" in lower or "next.js" in lower or "nextjs" in lower or "typescript" in lower:
        stack = "node-react-typescript" if "react" in lower else "node-typescript"
        project_type = "web_app"
    elif "go" in lower and "cli" in lower:
        stack = "go"
        project_type = "cli_tool"
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", obj.lower()).strip("-")[:40] or "generated-project"
    return {
        "project_name": name,
        "project_type": project_type,
        "objective": obj,
        "features": [],
        "stack": stack,
        "runtime_requirements": [],
        "structure": [],
        "dependencies": [],
        "validation_requirements": [],
        "security_considerations": ["no secrets", "authorized workspace only"],
        "assumptions": ["Generated minimal verifiable scaffold based on request; user should review and extend."],
    }


def _default_generation_manifest(state: WorkflowState, spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    stack = str(spec.get("stack") or "").lower()
    name = str(spec.get("project_name") or "generated-project")
    obj = str(spec.get("objective") or state.objective)
    if "fastapi" in stack or ("python" in stack and "api" in str(spec.get("project_type") or "")):
        return [
            {"path": "README.md", "operation": "write", "description": "Project overview", "content": f"# {name}\n\n{obj}\n\n## Run\n\n```bash\npython -m venv .venv\n# install dependencies with approval\n# uvicorn app.main:app --reload\n```\n\n## Tests\n\n```bash\npython -m pytest -q\n```\n"},
            {"path": "requirements.txt", "operation": "write", "description": "Python dependencies", "content": "fastapi\nuvicorn\npytest\nhttpx\n"},
            {"path": "app/__init__.py", "operation": "write", "description": "App package", "content": ""},
            {"path": "app/main.py", "operation": "write", "description": "FastAPI app backed by SQLite", "content": '''import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

app = FastAPI(title="Task API")


def database_path() -> Path:
    return Path(os.environ.get("TASKS_DB_PATH", "tasks.db"))


def connect() -> sqlite3.Connection:
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


@contextmanager
def database():
    with closing(connect()) as connection:
        with connection:
            yield connection


def initialize_database() -> None:
    with database() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 200),
                completed INTEGER NOT NULL DEFAULT 0 CHECK(completed IN (0, 1))
            )
            """
        )


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    completed: bool = False


class Task(TaskIn):
    id: int


def row_to_task(row: sqlite3.Row) -> Task:
    return Task(id=row["id"], title=row["title"], completed=bool(row["completed"]))


initialize_database()


@app.get('/health')
def health():
    with database() as connection:
        connection.execute('SELECT 1').fetchone()
    return {'status': 'ok'}


@app.get('/tasks', response_model=list[Task])
def list_tasks():
    with database() as connection:
        rows = connection.execute('SELECT id, title, completed FROM tasks ORDER BY id').fetchall()
    return [row_to_task(row) for row in rows]


@app.post('/tasks', response_model=Task, status_code=201)
def create_task(payload: TaskIn):
    with database() as connection:
        cursor = connection.execute(
            'INSERT INTO tasks (title, completed) VALUES (?, ?)',
            (payload.title, int(payload.completed)),
        )
        row = connection.execute(
            'SELECT id, title, completed FROM tasks WHERE id = ?', (cursor.lastrowid,)
        ).fetchone()
    return row_to_task(row)


@app.get('/tasks/{task_id}', response_model=Task)
def get_task(task_id: int):
    with database() as connection:
        row = connection.execute(
            'SELECT id, title, completed FROM tasks WHERE id = ?', (task_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail='Task not found')
    return row_to_task(row)


@app.put('/tasks/{task_id}', response_model=Task)
def update_task(task_id: int, payload: TaskIn):
    with database() as connection:
        cursor = connection.execute(
            'UPDATE tasks SET title = ?, completed = ? WHERE id = ?',
            (payload.title, int(payload.completed), task_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail='Task not found')
        row = connection.execute(
            'SELECT id, title, completed FROM tasks WHERE id = ?', (task_id,)
        ).fetchone()
    return row_to_task(row)


@app.delete('/tasks/{task_id}', status_code=204)
def delete_task(task_id: int):
    with database() as connection:
        cursor = connection.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail='Task not found')
    return Response(status_code=204)
'''},
            {"path": "tests/test_app.py", "operation": "write", "description": "API and SQLite tests", "content": '''import os
import sqlite3
import tempfile
from pathlib import Path

test_root = tempfile.mkdtemp(prefix="crane-fastapi-test-")
os.environ["TASKS_DB_PATH"] = str(Path(test_root) / "tasks.db")

from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)


def test_health():
    response = client.get('/health')
    assert response.status_code == 200
    assert response.json() == {'status': 'ok'}


def test_crud_persists_to_sqlite():
    created = client.post('/tasks', json={'title': 'Write tests', 'completed': False})
    assert created.status_code == 201
    task_id = created.json()['id']

    listed = client.get('/tasks')
    assert listed.status_code == 200
    assert any(item['id'] == task_id for item in listed.json())

    fetched = client.get(f'/tasks/{task_id}')
    assert fetched.status_code == 200
    assert fetched.json()['title'] == 'Write tests'

    updated = client.put(f'/tasks/{task_id}', json={'title': 'Write tests', 'completed': True})
    assert updated.status_code == 200
    assert updated.json()['completed'] is True

    connection = sqlite3.connect(os.environ['TASKS_DB_PATH'])
    try:
        stored = connection.execute(
            'SELECT title, completed FROM tasks WHERE id = ?', (task_id,)
        ).fetchone()
    finally:
        connection.close()
    assert stored == ('Write tests', 1)

    deleted = client.delete(f'/tasks/{task_id}')
    assert deleted.status_code == 204
    assert client.get(f'/tasks/{task_id}').status_code == 404


def test_validation_rejects_empty_title():
    response = client.post('/tasks', json={'title': ''})
    assert response.status_code == 422
'''},
        ]
    if "go" in stack:
        return [
            {"path": "README.md", "operation": "write", "description": "Project overview", "content": f"# {name}\n\n{obj}\n\n## Run\n\n```bash\ngo run .\n```\n\n## Test\n\n```bash\ngo test ./...\n```\n"},
            {"path": "go.mod", "operation": "write", "description": "Go module", "content": "module example.com/generated\n\ngo 1.22\n"},
            {"path": "main.go", "operation": "write", "description": "CLI entrypoint", "content": "package main\n\nimport (\n\t\"fmt\"\n\t\"os\"\n)\n\nfunc Run(args []string) string {\n\tif len(args) == 0 {\n\t\treturn \"generated CLI: ok\"\n\t}\n\treturn fmt.Sprintf(\"generated CLI: %s\", args[0])\n}\n\nfunc main() {\n\tfmt.Fprintln(os.Stdout, Run(os.Args[1:]))\n}\n"},
            {"path": "main_test.go", "operation": "write", "description": "Basic test", "content": "package main\n\nimport \"testing\"\n\nfunc TestRun(t *testing.T) {\n\tif got := Run(nil); got != \"generated CLI: ok\" {\n\t\tt.Fatalf(\"unexpected: %s\", got)\n\t}\n}\n"},
        ]
    # Generic Python scaffold
    return [
        {"path": "README.md", "operation": "write", "description": "Project overview", "content": f"# {name}\n\n{obj}\n\n## Run\n\n```bash\npython -m app\n```\n"},
        {"path": "app/__init__.py", "operation": "write", "description": "Package", "content": ""},
        {"path": "app/__main__.py", "operation": "write", "description": "Entrypoint", "content": "from .core import summarize\n\nif __name__ == '__main__':\n    print(summarize())\n"},
        {"path": "app/core.py", "operation": "write", "description": "Core logic", "content": f"def summarize() -> str:\n    return {obj!r}\n"},
        {"path": "tests/test_core.py", "operation": "write", "description": "Basic test", "content": "from app.core import summarize\n\ndef test_summarize():\n    assert isinstance(summarize(), str)\n    assert summarize()\n"},
    ]


MAX_REPAIR_CONTEXT_FILES = 24
MAX_REPAIR_CONTEXT_FILE_CHARS = 4000
MAX_REPAIR_CONTEXT_CHARS = 24000


def _repair_context_paths(state: WorkflowState) -> List[str]:
    """Select generated source files named by a validation traceback.

    Small local models copy long contexts poorly. When a traceback names a
    generated source file, limiting context to that file keeps the repair
    focused; tests are excluded because a source failure should be fixed in
    source. If no path is present, callers fall back to the full manifest.
    """
    allowed: set[str] = set()
    for records in (state.generation.get("manifest"), state.generation.get("applied")):
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, dict):
                value = record.get("path")
                if isinstance(value, str) and value.strip():
                    allowed.add(os.path.normcase(value.replace("\\", "/")))

    found: List[str] = []
    seen: set[str] = set()
    pattern = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z0-9_./\\-]+\.py)")
    results = state.generation.get("validation_results")
    if not isinstance(results, list):
        return []
    for result in results:
        if not isinstance(result, dict):
            continue
        text = f"{result.get('stdout') or ''}\n{result.get('stderr') or ''}"
        for match in pattern.findall(text):
            path = match.replace("\\", "/")
            if path.startswith("./"):
                path = path[2:]
            key = os.path.normcase(path)
            basename = path.rsplit("/", 1)[-1]
            if key not in allowed or key in seen:
                continue
            if path.startswith("tests/") or basename.startswith("test_"):
                continue
            seen.add(key)
            found.append(path)
    return found


def _generation_repair_source_context(state: WorkflowState, workspace: Any, paths: Optional[List[str]] = None) -> str:
    """Read a bounded, redacted snapshot of generated files relevant to repair.

    Only paths already present in the validated generation manifest or apply
    records are considered. The workspace is revalidated for every path; no
    directory walk or arbitrary user-file discovery is performed.
    """
    raw_paths: List[str] = []
    if paths is not None:
        raw_paths.extend(paths)
    for records in (state.generation.get("manifest"), state.generation.get("applied")):
        if paths is not None:
            break
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, dict):
                value = record.get("path")
                if isinstance(value, str) and value.strip():
                    raw_paths.append(value)

    unique_paths: List[str] = []
    seen: set[str] = set()
    for rel_path in raw_paths:
        key = os.path.normcase(rel_path.replace("\\", "/"))
        if key not in seen:
            seen.add(key)
            unique_paths.append(rel_path)
    if not unique_paths:
        return "(No validated generated file paths are available.)"

    sections: List[str] = []
    total_chars = 0
    for rel_path in unique_paths[:MAX_REPAIR_CONTEXT_FILES]:
        remaining = MAX_REPAIR_CONTEXT_CHARS - total_chars
        if remaining <= 0:
            break
        try:
            source_path = gen.validate_relative_path(workspace, rel_path)
            info = gen._lstat_path(source_path, rel_path)
            if info is None or not stat.S_ISREG(info.st_mode):
                continue
            with source_path.open("r", encoding="utf-8", errors="replace") as stream:
                content = stream.read(MAX_REPAIR_CONTEXT_FILE_CHARS + 1)
        except (OSError, gen.GenerationError):
            continue

        truncated = len(content) > MAX_REPAIR_CONTEXT_FILE_CHARS
        content = content[:MAX_REPAIR_CONTEXT_FILE_CHARS]
        content = gen.redact_validation_result({"source": content}).get("source", "")
        content = str(content)[:remaining]
        if not content:
            continue
        suffix = "\n...[file context truncated]" if truncated else ""
        section = f"--- {rel_path} ---\n{content}{suffix}"
        if len(section) > remaining:
            section = section[:remaining]
        sections.append(section)
        total_chars += len(section)

    if not sections:
        return "(No readable regular generated source files were found in the authorized workspace.)"
    return "\n\n".join(sections)


async def _exec_generation_step(state: WorkflowState, step: PlanStep) -> Dict[str, Any]:
    if not state.workspace:
        return {"status": "failed", "error": "No authorized workspace provided for generation task"}
    try:
        ws = gen.canonicalize_workspace(state.workspace)
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "error": str(exc)}

    state.generation.setdefault("enabled", True)
    state.generation.setdefault("approvals_granted", list(state.granted_approvals))
    sid = step.step_id

    if sid == "analyze_requirements":
        spec = None
        if selected_provider() == "ollama":
            prompt = (
                "Return ONLY JSON for a software project specification with keys: "
                "project_name, project_type, objective, features (array), stack, runtime_requirements (array), "
                "structure (array), dependencies (array), validation_requirements (array), security_considerations (array), assumptions (array). "
                f"User request: {state.user_input}\nAuthorized workspace: {state.workspace}\n"
            )
            spec = await _model_json(state, prompt, "You produce strict JSON project specifications. No markdown.")
        if not isinstance(spec, dict):
            spec = _default_generation_spec(state)
        spec["objective"] = spec.get("objective") or state.objective
        state.generation["spec"] = spec
        state.generation["status"] = "spec_ready"
        _event(state.task_id, "generation.spec_ready", {"project_name": spec.get("project_name"), "stack": spec.get("stack")})
        return {"status": "succeeded", "output": {"spec": spec}}

    if sid == "plan_project":
        spec = state.generation.get("spec") if isinstance(state.generation.get("spec"), dict) else _default_generation_spec(state)
        manifest = None
        if selected_provider() == "ollama":
            prompt = (
                "Return ONLY JSON with keys: files (array of {path, operation, description, content}), "
                "validation_commands (array of {name, argv, cwd, timeout_seconds, required}), "
                "notes (array). operation must be exactly \"write\" for new or updated files or exactly \"delete\" for removals. "
                "For Python, validation_commands must be exactly one entry with argv [\"python\",\"-m\",\"pytest\",\"-q\"], cwd \".\", timeout_seconds 300, required true; do not add paths or selectors. "
                "For FastAPI tests generate from fastapi.testclient import TestClient and use TestClient(app). "
                "Never use app.test_client() (Flask-only), and do not generate conftest.py hooks such as addinivalue_line('pytest.ini', ...). "
                "When SQLite CRUD is requested, implement working Pydantic request models and create/read/list/update/delete routes; do not leave TODO stubs. "
                "Include GET /health returning {'status': 'ok'} and initialize the SQLite table before serving requests. "
                "Use Python's standard-library sqlite3 directly and never add sqlite3 to requirements.txt. "
                "Write tests that exercise health plus the CRUD lifecycle with TestClient. "
                "Paths must be relative to the authorized workspace. No absolute paths, no .., no .git/env writes. "
                "Python file content must contain real line breaks, never literal backslash-n sequences or semicolon-separated statements; decorators and indented bodies must be on separate lines. "
                "Generate complete file contents, no placeholders. "
                f"Specification: {json.dumps(spec, ensure_ascii=False)[:12000]}\n"
            )
            obj = await _model_json(state, prompt, "You produce strict JSON file manifests for safe project generation.")
            if isinstance(obj, dict) and isinstance(obj.get("files"), list):
                manifest = obj.get("files")
                state.generation["validation_plan"] = obj.get("validation_commands") if isinstance(obj.get("validation_commands"), list) else []
                state.generation["plan_notes"] = obj.get("notes") if isinstance(obj.get("notes"), list) else []
        if not isinstance(manifest, list) or not manifest:
            manifest = _default_generation_manifest(state, spec)
            state.generation.setdefault("validation_plan", [])
        manifest = _normalize_generated_file_content(manifest)
        try:
            ops = gen.validate_file_operations(ws, manifest)
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "error": f"Invalid file manifest: {exc}"}
        state.generation["manifest"] = [op.to_dict() for op in ops]
        state.generation["status"] = "planned"
        _event(state.task_id, "plan.ready", {"file_count": len(ops)})
        return {"status": "succeeded", "output": {"file_count": len(ops), "files": [op.path for op in ops]}}

    if sid == "generate_files":
        manifest = state.generation.get("manifest") if isinstance(state.generation.get("manifest"), list) else []
        if not manifest:
            return {"status": "failed", "error": "No validated file manifest available"}
        try:
            ops = gen.validate_file_operations(ws, manifest)
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "error": f"Manifest validation failed: {exc}"}
        collisions = gen.inspect_collisions(ws, ops)
        overwrite_paths = [c["path"] for c in collisions if c.get("exists")]
        needs_overwrite = any(c.get("exists") for c in collisions)
        action_payload = {
            "manifest": [op.to_dict() for op in ops],
            "overwrite_paths": overwrite_paths,
            "plan_only": bool(state.generation.get("plan_only")),
        }
        digest = _generation_digest(state, "apply", action_payload)
        apply_scope = _gen_scope(state, "apply", digest)
        overwrite_scope = _gen_scope(state, "overwrite", digest)
        required_scope = overwrite_scope if needs_overwrite else apply_scope
        if not (_has_grant(state, required_scope) and _pending_scope_matches(state, required_scope, digest)):
            if needs_overwrite:
                reason = "Applying generated files will overwrite existing workspace files."
                details = {"paths": overwrite_paths}
            else:
                reason = "Approval required before writing generated files to the authorized workspace."
                details = {"paths": [op.path for op in ops], "file_count": len(ops)}
            _set_pending_approval(state, required_scope, digest, "overwrite" if needs_overwrite else "apply", reason=reason, **details)
            _event(state.task_id, "approval_required", {"scope": required_scope, "digest": digest, **details})
            return {"status": "blocked", "error": "approval_required", "approval_scope": required_scope, "paths": details.get("paths", [])[:50]}

        if not _consume_grant(state, required_scope):
            return {"status": "failed", "error": "generation approval grant is stale"}
        state.generation.pop("pending_approval", None)
        if state.generation.get("plan_only"):
            state.generation["status"] = "plan_only"
            return {"status": "succeeded", "output": {"plan_only": True, "planned_files": [op.path for op in ops], "file_count": len(ops)}}

        operation = _begin_pending_operation(
            state, "generation_apply", step.step_id,
            action_digest=digest, scope=required_scope,
            details={
                "paths": [item.path for item in ops][:50],
                "overwrite_paths": overwrite_paths[:50],
                "file_count": len(ops),
            },
        )
        stage = gen.stage_operations(ws, ops)
        state.generation["staged"] = stage
        for f in stage.get("files", []):
            if isinstance(f, dict):
                _event(state.task_id, "generation.file.staged", {"path": f.get("path"), "operation": f.get("operation")})
        applied = gen.apply_staged_operations(ws, stage, approved_overwrite_paths=overwrite_paths)
        state.generation["applied"] = applied.get("applied", [])
        state.generation["status"] = "files_applied"
        for rec in state.generation["applied"]:
            if isinstance(rec, dict):
                _event(state.task_id, "generation.file.written", {"path": rec.get("path"), "operation": rec.get("operation")})
        _finish_pending_operation(
            state, "succeeded", operation_id=operation.operation_id,
            generation_updates={"applied": state.generation["applied"], "status": "files_applied"},
            last_action_output={"status": "succeeded", "output": {
                "applied_count": applied.get("count", 0),
                "files": [r.get("path") for r in state.generation["applied"] if isinstance(r, dict)],
            }},
        )
        gen.cleanup_stage(stage, ws)
        return {"status": "succeeded", "output": {"applied_count": applied.get("count", 0), "files": [r.get("path") for r in state.generation["applied"] if isinstance(r, dict)]}}

    if sid == "validate_project":
        if state.generation.get("plan_only"):
            state.generation["validation_results"] = [{"name": "plan_only", "status": "skipped", "reason": "Plan-only mode; no files applied."}]
            return {"status": "succeeded", "output": {"skipped": True, "reason": "plan_only"}}
        commands = _normalize_validation_plan(state.generation.get("validation_plan"))
        if not commands:
            commands = gen.default_validation_commands(ws)
        if not commands:
            state.generation["validation_results"] = [{"name": "no_validation", "status": "skipped", "reason": "No applicable validation commands detected."}]
            _event(state.task_id, "validation.completed", {"status": "skipped"})
            return {"status": "succeeded", "output": {"validation_results": state.generation["validation_results"]}}
        command_payload = [cmd.to_dict() for cmd in commands]
        digest = _generation_digest(state, "validate", command_payload)
        validate_scope = _gen_scope(state, "validate", digest)
        if not (_has_grant(state, validate_scope) and _pending_scope_matches(state, validate_scope, digest)):
            _set_pending_approval(
                state, validate_scope, digest, "validate",
                reason="Approval required before executing validation commands in the workspace.",
                commands=[cmd.name for cmd in commands],
            )
            _event(state.task_id, "approval_required", {"scope": validate_scope, "digest": digest, "commands": [cmd.name for cmd in commands]})
            return {"status": "blocked", "error": "approval_required", "approval_scope": validate_scope}
        if not _consume_grant(state, validate_scope):
            return {"status": "failed", "error": "validation approval grant is stale"}
        state.generation.pop("pending_approval", None)
        operation = _begin_pending_operation(
            state, "generation_validate", step.step_id,
            action_digest=digest, scope=validate_scope,
            details={"commands": [cmd.name for cmd in commands][:20]},
        )
        results = []
        for cmd in commands:
            _event(state.task_id, "validation.started", {"name": cmd.name, "argv": cmd.argv})
            res = gen.run_validation_command(ws, cmd)
            results.append(res)
            _event(state.task_id, "validation.completed", _validation_event_details(res))
            if res.get("status") != "succeeded" and cmd.required:
                break
        safe_results = [gen.redact_validation_result(r) if isinstance(r, dict) else r for r in results]
        state.generation["validation_results"] = safe_results
        ok = all(r.get("status") == "succeeded" for r in results if r.get("status") != "skipped")
        state.generation["status"] = "validated" if ok else "validation_failed"
        _finish_pending_operation(
            state, "succeeded" if ok else "failed",
            generation_updates={
                "validation_results": [_validation_event_details(r) for r in safe_results],
                "status": state.generation["status"],
            },
            last_action_output={"status": "succeeded" if ok else "failed", "output": {
                "validation_results": [_validation_event_details(r) for r in safe_results],
            }},
        )
        return {"status": "succeeded" if ok else "failed", "output": {"validation_results": safe_results}}

    if sid == "repair_project":
        if state.generation.get("plan_only"):
            return {"status": "succeeded", "output": {"skipped": True, "reason": "plan_only"}}
        results = state.generation.get("validation_results") if isinstance(state.generation.get("validation_results"), list) else []
        failed = [r for r in results if isinstance(r, dict) and r.get("status") == "failed"]
        if not failed:
            return {"status": "succeeded", "output": {"message": "No repairs needed"}}
        attempts = int(state.generation.get("repair_attempts") or 0)
        if attempts >= gen.MAX_REPAIR_ATTEMPTS:
            return {"status": "failed", "error": f"Repair attempt limit reached ({gen.MAX_REPAIR_ATTEMPTS})", "output": {"validation_results": results}}

        # The exact repair manifest is produced before approval and persisted in
        # the checkpoint. A grant can never authorize a regenerated manifest.
        repair_manifest = state.generation.get("pending_repair_manifest")
        if not isinstance(repair_manifest, list) or not repair_manifest:
            repair_manifest = None
            if selected_provider() == "ollama":
                focused_paths = _repair_context_paths(state)
                source_context = _generation_repair_source_context(
                    state, ws, paths=focused_paths or None
                )
                prompt = (
                    "Return ONLY JSON with key 'files' as an array of {path, operation, description, content} for minimal repairs. "
                    "operation must be exactly \"write\" for new or updated files or exactly \"delete\" for removals. "
                    "Only include files that must change. Paths must be relative to workspace. Provide complete file contents, never patches or placeholders. "
                    "Return only that JSON object and stop; no Markdown fences, no explanation, no examples after it. "
                    "Diagnose the actual validation output against the current source below. Follow tracebacks and import chains; for missing imports/modules, "
                    "check the referenced module path, package __init__.py files, symbol names, and declared dependencies. "
                    "For FastAPI tests use fastapi.testclient.TestClient(app); app.test_client() is Flask-only and is invalid. "
                    "Remove pytest_configure hooks that call addinivalue_line('pytest.ini', ...); they are invalid pytest configuration. "
                    "Remove stray top-level raise statements and placeholder marker strings from generated source; they are not part of the requested application. "
                    "Python file content must contain real line breaks, never literal backslash-n sequences or semicolon-separated statements; decorators and indented bodies must be on separate lines. "
                    "Never pin the standard-library sqlite3 module in requirements.txt. "
                    "Escape every double quote inside JSON string values, including Python triple-quoted strings. "
                    "When the traceback points to one generated file, change only that file and preserve every other file byte-for-byte. "
                    "Do not emit duplicate path entries; if a path repeats, only its final operation is applied, so prefer exactly one write with complete content. "
                    "For an assertion mismatch, change the production source to satisfy the expected behavior unless the test itself is invalid. "
                    "Fix the root cause rather than suppressing the error or adding a stub. Preserve existing public behavior and unrelated code. "
                    "Include every file required for a coherent fix.\n"
                    f"Objective: {state.objective}\n"
                    f"Validation failures: {json.dumps(failed, ensure_ascii=False)[:12000]}\n"
                    f"Current manifest paths: {json.dumps([m.get('path') for m in (state.generation.get('manifest') or []) if isinstance(m, dict)], ensure_ascii=False)}\n"
                    "Current generated workspace source (fresh disk reads, bounded and secret-redacted):\n"
                    f"{source_context}\n"
                )
                obj = await _model_json(state, prompt, "You produce strict JSON minimal repair file operations.", json_mode=True)
                if isinstance(obj, dict) and isinstance(obj.get("files"), list):
                    repair_manifest = obj.get("files")
        if not repair_manifest:
            return {"status": "failed", "error": "Unable to generate repair plan; manual review required", "output": {"validation_results": results}}
        repair_manifest = _normalize_generated_file_content(_normalize_repair_manifest(repair_manifest))
        try:
            ops = gen.validate_file_operations(ws, repair_manifest)
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed", "error": f"Invalid repair manifest: {exc}"}
        normalized = [op.to_dict() for op in ops]
        collisions = gen.inspect_collisions(ws, ops)
        overwrite_paths = [item["path"] for item in collisions if item.get("exists")]
        digest = _generation_digest(state, "repair", {
            "manifest": normalized, "overwrite_paths": overwrite_paths, "attempt": attempts + 1,
        })
        stored_digest = state.generation.get("pending_repair_digest")
        if stored_digest is not None and stored_digest != digest:
            return {"status": "failed", "error": "Repair manifest changed after approval", "output": {"validation_results": results}}
        state.generation["pending_repair_manifest"] = normalized
        state.generation["pending_repair_digest"] = digest
        repair_scope = _gen_scope(state, "repair", digest)
        if not (_has_grant(state, repair_scope) and _pending_scope_matches(state, repair_scope, digest)):
            reason = ("Repair will overwrite existing workspace files." if overwrite_paths
                      else "Approval required before applying repair changes.")
            _set_pending_approval(
                state, repair_scope, digest, "repair", reason=reason,
                paths=overwrite_paths, file_count=len(ops),
            )
            _event(state.task_id, "approval_required", {
                "scope": repair_scope, "digest": digest, "paths": overwrite_paths[:50], "repair": True,
            })
            return {
                "status": "blocked", "error": "approval_required", "approval_scope": repair_scope,
                "paths": overwrite_paths[:50],
            }
        if not _consume_grant(state, repair_scope):
            return {"status": "failed", "error": "repair approval grant is stale", "output": {"validation_results": results}}
        state.generation.pop("pending_approval", None)

        operation = _begin_pending_operation(
            state, "generation_repair", step.step_id,
            action_digest=digest, scope=repair_scope,
            details={
                "attempt": attempts + 1,
                "paths": [item.path for item in ops][:50],
                "overwrite_paths": overwrite_paths[:50],
            },
        )
        state.generation["repair_attempts"] = attempts + 1
        _event(state.task_id, "repair.started", {"attempt": attempts + 1, "digest": digest})
        try:
            stage = gen.stage_operations(ws, ops)
            try:
                applied = gen.apply_staged_operations(ws, stage, approved_overwrite_paths=overwrite_paths)
            finally:
                gen.cleanup_stage(stage, ws)
            state.generation.pop("pending_repair_manifest", None)
            state.generation.pop("pending_repair_digest", None)
        except Exception as exc:  # noqa: BLE001
            _finish_pending_operation(
                state, "uncertain", attempt=attempts + 1,
                error=f"Repair apply failed: {type(exc).__name__}",
                generation_updates={"repair_attempts": attempts + 1},
                generation_clear=["pending_repair_manifest", "pending_repair_digest"],
                last_action_output={"status": "failed", "error": "Repair apply failed"},
            )
            return {"status": "failed", "error": f"Repair apply failed: {type(exc).__name__}"}
        repair_applied = [r.get("path") for r in applied.get("applied", []) if isinstance(r, dict)]
        for rec in applied.get("applied", []):
            if isinstance(rec, dict):
                _event(state.task_id, "generation.file.written", {
                    "path": rec.get("path"), "operation": rec.get("operation"),
                    "repair_attempt": attempts + 1, "source": "repair",
                })
        _event(state.task_id, "repair.applied", {
            "attempt": attempts + 1, "digest": digest,
            "files": repair_applied[:50], "file_count": len(repair_applied),
        })
        # Re-run validations
        cmds = _normalize_validation_plan(state.generation.get("validation_plan"))
        if not cmds:
            cmds = gen.default_validation_commands(ws)
        safe_results2 = []
        for cmd in cmds:
            _event(state.task_id, "validation.started", {"name": cmd.name, "argv": cmd.argv, "repair_attempt": attempts + 1})
            res = gen.redact_validation_result(gen.run_validation_command(ws, cmd))
            safe_results2.append(res)
            details = _validation_event_details(res)
            details["repair_attempt"] = attempts + 1
            _event(state.task_id, "validation.completed", details)
            if res.get("status") != "succeeded" and cmd.required:
                break
        state.generation["validation_results"] = safe_results2
        ok = all(r.get("status") == "succeeded" for r in safe_results2 if r.get("status") != "skipped")
        state.generation["status"] = "validated" if ok else "validation_failed"
        _event(state.task_id, "repair.completed", {
            "attempt": attempts + 1, "status": "succeeded" if ok else "failed",
            "files": repair_applied[:50], "file_count": len(repair_applied),
            "validation_status": [r.get("status") for r in safe_results2],
            "exit_codes": [r.get("exit_code") for r in safe_results2],
        })
        _finish_pending_operation(
            state, "succeeded" if ok else "failed",
            attempt=attempts + 1,
            generation_updates={
                "validation_results": [_validation_event_details(r) for r in safe_results2],
                "status": state.generation["status"],
                "repair_attempts": attempts + 1,
            },
            generation_clear=["pending_repair_manifest", "pending_repair_digest"],
            recovered_step_ids=["validate_project"] if ok else [],
            last_action_output={
                "status": "succeeded" if ok else "failed",
                "output": {
                    "applied": applied.get("applied", []),
                    "validation_results": [_validation_event_details(r) for r in safe_results2],
                    "attempt": attempts + 1,
                },
            },
        )
        if ok:
            # A successful repair revalidated the same project, so the failed
            # validation step is resolved by recovery rather than left as a
            # permanent failure that forces partial completion.
            validation_step = next(
                (s for s in state.plan if s.step_id == "validate_project"), None
            )
            if validation_step is not None and validation_step.status in {"failed", "skipped"}:
                validation_step.status = "completed"
                _plan_status_sync(state)
                _event(state.task_id, "step_recovered", {
                    "step_id": "validate_project", "via": "repair_project",
                    "attempt": attempts + 1,
                })
        return {"status": "succeeded" if ok else "failed", "output": {"applied": applied.get("applied", []), "validation_results": safe_results2, "attempt": attempts + 1}}

    if sid == "final_report":
        spec = state.generation.get("spec") if isinstance(state.generation.get("spec"), dict) else {}
        applied = state.generation.get("applied") if isinstance(state.generation.get("applied"), list) else []
        validations = state.generation.get("validation_results") if isinstance(state.generation.get("validation_results"), list) else []
        report = {
            "workspace": state.workspace,
            "project_name": spec.get("project_name"),
            "stack": spec.get("stack"),
            "files": [a.get("path") for a in applied if isinstance(a, dict)],
            "applied_operations": applied,
            "validations": validations,
            "repair_attempts": state.generation.get("repair_attempts", 0),
            "status": state.generation.get("status"),
        }
        state.generation["report"] = report
        _event(state.task_id, "generation.completed", {"status": report["status"], "file_count": len(report["files"])})
        return {"status": "succeeded", "output": report}

    return {"status": "failed", "error": f"Unknown generation step: {sid}"}


async def node_execute_step(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.graph_steps += 1
    state.wall_clock_ms = _elapsed_ms(state)
    if state.wall_clock_ms > MAX_WALL_CLOCK_MS:
        _mark_terminal(state, ExecutionStatus.TIMED_OUT, "Task timed out", f"Exceeded maximum wall-clock time ({MAX_WALL_CLOCK_MS}ms)")
        _persist_task_state(state)
        return state_to_checkpoint(state)

    manager = _get_manager(state.task_id)
    tools_by_name = _apply_objective_tool_constraints(state.objective, _tool_index(manager))
    step = next((s for s in state.plan if s.step_id == state.current_step_id), None)
    if step is None:
        _mark_terminal(state, ExecutionStatus.FAILED, "Execution state lost current step", "No current step selected")
        _persist_task_state(state)
        return state_to_checkpoint(state)

    state.current_step = f"executing:{step.step_id}"
    _event(state.task_id, "step_started", {"step_id": step.step_id, "description": step.description})

    if state.generation.get("enabled") and step.step_id in {
        "analyze_requirements", "plan_project", "generate_files", "validate_project", "repair_project", "final_report",
    }:
        try:
            out = await _exec_generation_step(state, step)
            # Normalize for evaluation.
            if isinstance(out, dict):
                if "output" in out and "result" not in out:
                    out["result"] = out["output"]
                if out.get("status") == "succeeded" and not out.get("model_output"):
                    out["model_output"] = _text(out.get("result") or out.get("output") or "Generation step completed", 4000)
                if out.get("status") == "blocked":
                    state.persistent_state["last_action_output"] = out
                    step.status = "waiting_approval"
                    state.execution_status = ExecutionStatus.WAITING_FOR_APPROVAL.value
                    state.failure_reason = str(out.get("reason") or out.get("error") or "Approval required")
                    _event(state.task_id, "approval_required", {"step_id": step.step_id, "scope": out.get("approval_scope")})
                    _persist_task_state(state)
                    return state_to_checkpoint(state)
            state.persistent_state["last_action_output"] = out
            if isinstance(out, dict):
                state.persistent_state["last_model_output"] = {
                    "execution_mode": "generation_runtime",
                    "provider": selected_provider(),
                    "model_output": out.get("model_output") or _text(out.get("result") or out.get("output") or "", 4000),
                }
        except WorkflowCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("generation step failed for %s", state.task_id)
            state.persistent_state["last_action_output"] = {"status": "failed", "error": f"Generation step failed: {type(exc).__name__}"}
        _persist_task_state(state)
        return state_to_checkpoint(state)

    # If there are MCP tools and provider is local, do not pretend autonomous execution.
    if manager is not None and manager.configs() and selected_provider() == "local" and _step_needs_tool(step, tools_by_name):
        _mark_terminal(state, ExecutionStatus.FAILED, "Configured provider cannot execute MCP tools autonomously", "MCP tools require CRANE_MODEL_PROVIDER=ollama with a tool-capable local model")
        step.status = "failed"
        state.failed_steps = [s.step_id for s in state.plan if s.status in {"failed", "skipped"}]
        _persist_task_state(state)
        return state_to_checkpoint(state)

    try:
        tool = _select_tool_for_step(state, step, tools_by_name)
        has_mcp = bool(manager is not None and manager.configs())
        use_model_tool_loop = bool(has_mcp and selected_provider() == "ollama")
        if tool and has_mcp and not use_model_tool_loop:
            output = await _execute_tool_direct(state, step, manager, tool)
            state.persistent_state["last_action_output"] = output
            if output.get("status") == "blocked" or output.get("error") == "approval_required":
                step.status = "waiting_approval"
                state.execution_status = ExecutionStatus.WAITING_FOR_APPROVAL.value
                state.failure_reason = "Approval required before executing a consequential tool action"
                _event(state.task_id, "approval_required", {"step_id": step.step_id, "tool": tool.get("name")})
                _persist_task_state(state)
                return state_to_checkpoint(state)
        elif use_model_tool_loop:
            model_tools = _model_tools_for_step(
                step,
                manager.langchain_tools(),
                tools_by_name,
                bool(_prior_tool_evidence(state)),
            )
            if not model_tools and step.required_tools:
                raise ProviderError("mcp_tool_unavailable", "A tool required by the current step is not available")
            if not model_tools and not _prior_tool_evidence(state):
                raise ProviderError("mcp_connect_failed", "No MCP tools were available for the configured provider")
            out = await _invoke_model_for_step(state, step, manager, model_tools)
            state.persistent_state["last_action_output"] = out
            state.persistent_state["last_model_output"] = out
            _event(state.task_id, "provider_result", {"step_id": step.step_id, "provider": out.get("provider"), "model": out.get("model")})
            _merge_tool_call_records(state, step.step_id, out, manager)
            _record_pending_mcp_approval(state, step, manager)
            # If model output reports blocked/approval, surface it.
            if isinstance(out, dict) and out.get("error") == "approval_required":
                state.execution_status = ExecutionStatus.WAITING_FOR_APPROVAL.value
                state.failure_reason = "Approval required before continuing"
                step.status = "waiting_approval"
                _persist_task_state(state)
                return state_to_checkpoint(state)
        else:
            out = await _invoke_model_for_step(state, step, manager, [])
            state.persistent_state["last_action_output"] = out
            state.persistent_state["last_model_output"] = out
            _event(state.task_id, "provider_result", {"step_id": step.step_id, "provider": out.get("provider"), "model": out.get("model")})
    except ProviderError as exc:
        state.persistent_state["last_action_output"] = {"status": "failed", "error": exc.message, "code": exc.code}
        state.persistent_state["last_error_code"] = exc.code
        state.last_error = exc.message
        _event(state.task_id, "provider_failed", {"code": exc.code, "step_id": step.step_id})
    except WorkflowCancelled:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("step execution failed for %s", state.task_id)
        state.persistent_state["last_action_output"] = {"status": "failed", "error": "Step execution failed unexpectedly"}
        state.last_error = "Step execution failed unexpectedly"

    _persist_task_state(state)
    return state_to_checkpoint(state)


def _evaluation_from_output(state: WorkflowState, step: PlanStep, output: Any) -> EvaluationResult:
    # Structured evaluation with deterministic checks first.
    if isinstance(output, dict) and output.get("status") == "blocked":
        return EvaluationResult(step.step_id, EvaluationOutcome.NEEDS_APPROVAL.value, "Action requires approval", [str(output.get("error") or "approval_required")], "wait_for_approval")
    if isinstance(output, dict) and output.get("status") == "failed":
        err = str(output.get("error") or output.get("message") or "tool failed")
        lower = err.lower()
        if "approval" in lower:
            return EvaluationResult(step.step_id, EvaluationOutcome.NEEDS_APPROVAL.value, err, [err], "wait_for_approval")
        if "timed out" in lower or "timeout" in lower or "temporar" in lower or "connection" in lower:
            return EvaluationResult(step.step_id, EvaluationOutcome.FAILED.value, err, [err], "retry")
        if "invalid" in lower or "schema" in lower or "argument" in lower:
            return EvaluationResult(step.step_id, EvaluationOutcome.FAILED.value, err, [err], "repair_args")
        if "not found" in lower and "tool" in lower:
            return EvaluationResult(step.step_id, EvaluationOutcome.NEEDS_REPLANNING.value, err, [err], "replan")
        return EvaluationResult(step.step_id, EvaluationOutcome.FAILED.value, err, [err], "recover")

    # Model output path
    if isinstance(output, dict) and ("model_output" in output or "execution_mode" in output):
        model_output = str(output.get("model_output") or "").strip()
        tool_calls = output.get("tool_calls") if isinstance(output.get("tool_calls"), list) else []
        exec_mode = str(output.get("execution_mode") or "")
        if exec_mode == "deterministic_local" and _step_needs_tool(step, _tool_index(_get_manager(state.task_id))):
            return EvaluationResult(step.step_id, EvaluationOutcome.FAILED.value, "Deterministic local mode cannot autonomously execute MCP tools", [model_output or "local mode"], "fail")
        current_outputs = [item for item in state.tool_outputs if item.get("step_id") == step.step_id]
        granted = set(state.granted_approvals or [])
        failed_outputs = []
        for idx, item in enumerate(current_outputs):
            status = str(item.get("status") or "").lower()
            if status not in {"failed", "error", "blocked"}:
                continue
            if status == "blocked":
                scope = _mcp_invocation_scope(state, item)
                if scope and any(
                    _mcp_invocation_scope(state, later) == scope
                    and str(later.get("status") or "").lower() != "blocked"
                    for later in current_outputs[idx + 1:]
                ):
                    # The exact action was approved and retried; the historical
                    # blocked record must not re-open the approval loop.
                    continue
                if scope and scope in granted:
                    # Approved but not yet executed; do not re-request approval.
                    continue
            failed_outputs.append(item)
        if failed_outputs:
            approval_outputs = [item for item in failed_outputs if str(item.get("status") or "").lower() == "blocked"]
            if approval_outputs:
                evidence = [str(item.get("error") or "approval_required")[:300] for item in approval_outputs]
                return EvaluationResult(step.step_id, EvaluationOutcome.NEEDS_APPROVAL.value, "A tool action requires approval", evidence, "wait_for_approval")
            evidence = [
                str(item.get("error") or _record_result_text(item.get("result")))[:300]
                for item in failed_outputs
            ]
            outcome = EvaluationOutcome.FAILED if len(failed_outputs) == len(current_outputs) else EvaluationOutcome.PARTIALLY_COMPLETED
            return EvaluationResult(step.step_id, outcome.value, "One or more tool calls did not complete", evidence, "recover")
        if tool_calls or model_output or current_outputs:
            if _step_needs_tool(step, _tool_index(_get_manager(state.task_id))) and not tool_calls and not current_outputs:
                return EvaluationResult(step.step_id, EvaluationOutcome.PARTIALLY_COMPLETED.value, "Model responded without required tool evidence", [model_output[:200]], "retry")
            return EvaluationResult(step.step_id, EvaluationOutcome.COMPLETED.value, "Model produced a grounded step result", [model_output[:300] or "tool output observed"], "continue")
        if exec_mode == "deterministic_local":
            return EvaluationResult(step.step_id, EvaluationOutcome.COMPLETED.value, "Deterministic local step completed", ["deterministic_local"], "continue")
        return EvaluationResult(step.step_id, EvaluationOutcome.FAILED.value, "Model returned empty output", [], "recover")

    # Tool output path
    if isinstance(output, dict):
        status = str(output.get("status") or "")
        text = _text(output.get("result"), 2000)
        if status == "succeeded" and text:
            # deterministic check: for run_python fibonacci 20, verify content
            if step.step_id == "execute_code" or any(t == "run_python" for t in step.required_tools):
                if "fibonacci" in state.objective.lower() and "20" in state.objective.lower():
                    ok = "6765" in text and "0" in text
                    if ok:
                        return EvaluationResult(step.step_id, EvaluationOutcome.COMPLETED.value, "Code executed and produced expected Fibonacci output", [text[:300]], "continue")
                    return EvaluationResult(step.step_id, EvaluationOutcome.PARTIALLY_COMPLETED.value, "Code executed but output did not match expected Fibonacci sequence", [text[:300]], "recover")
            if any(t == "web_search" for t in step.required_tools):
                if "http" in text.lower() or "result" in text.lower() or "title" in text.lower():
                    return EvaluationResult(step.step_id, EvaluationOutcome.COMPLETED.value, "Search returned actionable results", [text[:300]], "continue")
                return EvaluationResult(step.step_id, EvaluationOutcome.PARTIALLY_COMPLETED.value, "Search returned no clearly actionable results", [text[:300]], "recover")
            if any(t == "fetch_url" for t in step.required_tools):
                if len(text.strip()) > 40:
                    return EvaluationResult(step.step_id, EvaluationOutcome.COMPLETED.value, "URL content retrieved", [text[:300]], "continue")
                return EvaluationResult(step.step_id, EvaluationOutcome.PARTIALLY_COMPLETED.value, "Retrieved content was too small or empty", [text[:300]], "recover")
            return EvaluationResult(step.step_id, EvaluationOutcome.COMPLETED.value, "Tool produced output", [text[:300]], "continue")
        if status == "succeeded":
            return EvaluationResult(step.step_id, EvaluationOutcome.PARTIALLY_COMPLETED.value, "Tool succeeded but produced no useful output", [], "recover")
    return EvaluationResult(step.step_id, EvaluationOutcome.FAILED.value, "No actionable output observed", [], "recover")


async def node_observe_evaluate(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.graph_steps += 1
    state.current_step = "evaluating"
    state.wall_clock_ms = _elapsed_ms(state)

    step = next((s for s in state.plan if s.step_id == state.current_step_id), None)
    if step is None:
        _mark_terminal(state, ExecutionStatus.FAILED, "Missing step during evaluation", "No current step to evaluate")
        _persist_task_state(state)
        return state_to_checkpoint(state)

    output = state.persistent_state.get("last_action_output")
    # Compatibility: capture provider-observed tool calls not already persisted as MCP records.
    _merge_tool_call_records(state, step.step_id, output, _get_manager(state.task_id))
    # A one-shot MCP grant that has already produced a non-blocked attempt is
    # no longer reusable. Scrub it so stale checkpoint state cannot suppress a
    # future legitimate approval for the same exact action.
    if state.granted_approvals:
        satisfied: set[str] = set()
        for idx, item in enumerate(state.tool_outputs):
            if str(item.get("status") or "").lower() == "blocked":
                continue
            scope = _mcp_invocation_scope(state, item)
            if scope and scope in state.granted_approvals:
                satisfied.add(scope)
        if satisfied:
            state.granted_approvals = [g for g in state.granted_approvals if g not in satisfied]
            gen_grants = state.generation.get("approvals_granted")
            if isinstance(gen_grants, list):
                state.generation["approvals_granted"] = [g for g in gen_grants if g not in satisfied]

    evaluation = _evaluation_from_output(state, step, output)
    state.evaluation_results.append(evaluation)
    if len(state.evaluation_results) > 200:
        state.evaluation_results = state.evaluation_results[-200:]

    if evaluation.outcome == EvaluationOutcome.COMPLETED.value:
        step.status = "completed"
    elif evaluation.outcome == EvaluationOutcome.NEEDS_APPROVAL.value:
        step.status = "waiting_approval"
        state.execution_status = ExecutionStatus.WAITING_FOR_APPROVAL.value
    elif evaluation.outcome == EvaluationOutcome.NEEDS_MORE_INFORMATION.value:
        step.status = "waiting_input"
        state.execution_status = ExecutionStatus.WAITING_FOR_USER_INPUT.value
    elif evaluation.outcome in {EvaluationOutcome.FAILED.value, EvaluationOutcome.NEEDS_REPLANNING.value, EvaluationOutcome.PARTIALLY_COMPLETED.value}:
        # leave running/pending decision to recovery
        pass

    _plan_status_sync(state)
    _event(state.task_id, "step_evaluated", {"step_id": step.step_id, "outcome": evaluation.outcome, "summary": evaluation.summary})
    _persist_task_state(state)
    return state_to_checkpoint(state)


async def node_recover(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.graph_steps += 1
    state.current_step = "recovering"
    state.wall_clock_ms = _elapsed_ms(state)

    step = next((s for s in state.plan if s.step_id == state.current_step_id), None)
    evaluation = state.evaluation_results[-1] if state.evaluation_results else None
    if step is None or evaluation is None:
        _mark_terminal(state, ExecutionStatus.FAILED, "Recovery could not identify failed step", state.failure_reason or "Missing recovery context")
        _persist_task_state(state)
        return state_to_checkpoint(state)

    outcome = evaluation.outcome
    if outcome == EvaluationOutcome.NEEDS_APPROVAL.value:
        has_pending = bool(state.generation.get("pending_approval"))
        has_grant = bool(state.granted_approvals)
        if not has_pending and not has_grant:
            step.status = "failed"
            _mark_terminal(state, ExecutionStatus.FAILED, "Approval required but no pending scope was recorded", evaluation.summary or "Approval state inconsistent")
        else:
            step.status = "waiting_approval"
            _mark_terminal(state, ExecutionStatus.WAITING_FOR_APPROVAL, "Waiting for approval", "Approval required before continuing")
        _event(state.task_id, "waiting_approval", {"step_id": step.step_id})
        _persist_task_state(state)
        return state_to_checkpoint(state)
    if outcome == EvaluationOutcome.NEEDS_MORE_INFORMATION.value:
        step.status = "waiting_input"
        _mark_terminal(state, ExecutionStatus.WAITING_FOR_USER_INPUT, "Waiting for user input", evaluation.summary or "Additional user information is required")
        _event(state.task_id, "waiting_input", {"step_id": step.step_id})
        _persist_task_state(state)
        return state_to_checkpoint(state)

    # bounded retries per step
    step_retries = sum(1 for r in state.recovery_history if r.step_id == step.step_id)
    err = evaluation.summary or "Step failed"
    classification = "non_recoverable"
    action = "fail"
    recovered = False

    generation_validation_failure = (
        bool(state.generation.get("enabled"))
        and step.step_id == "validate_project"
        and outcome == EvaluationOutcome.FAILED.value
    )
    if generation_validation_failure:
        # Re-running the same validation cannot repair generated code. Mark the
        # step failed so the repair step becomes the next runnable step.
        classification = "generation_validation"
        action = "repair_step"
    elif step_retries < MAX_RETRIES_PER_STEP and len(state.tool_calls) < MAX_TOOL_CALLS_PER_TASK and state.graph_steps < MAX_GRAPH_STEPS:
        if evaluation.next_action in {"retry", "repair_args"}:
            classification = "transient_or_repairable"
            action = "retry_step"
            recovered = True
            step.status = "pending"
        elif evaluation.next_action == "replan" and state.plan_revisions < MAX_PLAN_REVISIONS:
            classification = "replan"
            action = "replan"
            recovered = True
            step.status = "pending"
        elif evaluation.next_action == "recover":
            classification = "recoverable"
            action = "retry_step"
            recovered = True
            step.status = "pending"

    rec = RecoveryRecord(step_id=step.step_id, error=err, classification=classification, action=action, recovered=recovered)
    state.recovery_history.append(rec)
    if len(state.recovery_history) > 100:
        state.recovery_history = state.recovery_history[-100:]
    state.retry_count += 1
    _event(state.task_id, "recovery_attempt", rec.to_dict())

    if not recovered:
        step.status = "failed"
        _plan_status_sync(state)
        # If there are remaining pending steps, we can continue with partial completion; else fail.
        if any(s.status == "pending" for s in state.plan):
            state.execution_status = ExecutionStatus.PARTIALLY_COMPLETED.value
            state.current_step = "selecting_next_step"
        else:
            _mark_terminal(state, ExecutionStatus.PARTIALLY_COMPLETED if state.completed_steps else ExecutionStatus.FAILED, "Task could not be fully completed", err)
    else:
        if action == "replan":
            state.plan_revisions += 1
            state.current_step = "planning"
            # simple replan: keep completed steps, rebuild remaining from default planner
            manager = _get_manager(state.task_id)
            tools_by_name = _apply_objective_tool_constraints(state.objective, _tool_index(manager))
            new_tail = _replan_remaining_plan(state, tools_by_name)
            # avoid duplicate step IDs
            existing = {s.step_id for s in state.plan}
            rebuilt: List[PlanStep] = [s for s in state.plan if s.status == "completed"]
            for s in new_tail:
                sid = s.step_id
                n = 2
                while sid in existing:
                    sid = f"{s.step_id}_r{n}"
                    n += 1
                s.step_id = sid
                existing.add(sid)
                rebuilt.append(s)
            ok, val_err = _validate_plan(state, rebuilt, tools_by_name)
            if ok and len(rebuilt) <= MAX_EXECUTION_STEPS:
                _set_plan(state, rebuilt)
                _event(state.task_id, "replanned", {"revision": state.plan_revisions, "steps": [s.step_id for s in rebuilt]})
            else:
                step.status = "failed"
                _plan_status_sync(state)
                _mark_terminal(state, ExecutionStatus.PARTIALLY_COMPLETED if state.completed_steps else ExecutionStatus.FAILED, "Replanning failed validation", val_err or err)
        else:
            state.current_step = "selecting_next_step"

    _persist_task_state(state)
    return state_to_checkpoint(state)


async def node_verify(raw: Dict[str, Any]) -> Dict[str, Any]:
    state = _as_state(raw)
    _check_cancelled(state.task_id)
    state.graph_steps += 1
    state.current_step = "verifying_completion"
    state.wall_clock_ms = _elapsed_ms(state)
    _plan_status_sync(state)

    completed = [s for s in state.plan if s.status == "completed"]
    failed = [s for s in state.plan if s.status in {"failed", "skipped"}]
    pending = [s for s in state.plan if s.status == "pending"]
    waiting_approval = [s for s in state.plan if s.status == "waiting_approval"]
    waiting_input = [s for s in state.plan if s.status == "waiting_input"]

    if state.execution_status == ExecutionStatus.WAITING_FOR_APPROVAL.value or waiting_approval:
        has_pending = bool(state.generation.get("pending_approval"))
        has_grant = bool(state.granted_approvals)
        if not has_pending and not has_grant:
            for s in waiting_approval:
                s.status = "failed"
            _mark_terminal(state, ExecutionStatus.FAILED, "Approval required but no pending scope was recorded", state.failure_reason or "Approval state inconsistent")
        else:
            _mark_terminal(state, ExecutionStatus.WAITING_FOR_APPROVAL, "Waiting for approval", state.failure_reason or "Approval required before continuing")
    elif state.execution_status == ExecutionStatus.WAITING_FOR_USER_INPUT.value or waiting_input:
        _mark_terminal(state, ExecutionStatus.WAITING_FOR_USER_INPUT, "Waiting for user input", state.failure_reason or "Additional user input is required")
    elif state.cancelled:
        _mark_terminal(state, ExecutionStatus.CANCELLED, "Task cancelled", "Task cancelled by supervisor request")
    elif pending:
        _mark_terminal(state, ExecutionStatus.PARTIALLY_COMPLETED, "Task ended with incomplete steps", "Not all planned steps completed")
    elif failed and completed:
        _mark_terminal(state, ExecutionStatus.PARTIALLY_COMPLETED, "Task partially completed", state.failure_reason or "Some steps failed")
    elif failed and not completed:
        _mark_terminal(state, ExecutionStatus.FAILED, "Task failed", state.failure_reason or "All steps failed")
    else:
        # verify objective with evidence
        has_evidence = bool(state.tool_outputs) or bool(state.evaluation_results)
        generation_evidence_error = None
        tool_evidence_error = None
        if _is_generation_task(state):
            generation_evidence_error = _generation_evidence_error(state)
            if generation_evidence_error:
                has_evidence = False
        else:
            tool_evidence_error = _tool_evidence_error(state, _tool_index(_get_manager(state.task_id)))
            if tool_evidence_error:
                has_evidence = False
        if generation_evidence_error:
            _mark_terminal(state, ExecutionStatus.FAILED, "Generation could not be verified", generation_evidence_error)
        elif tool_evidence_error:
            _mark_terminal(
                state,
                ExecutionStatus.PARTIALLY_COMPLETED if state.completed_steps else ExecutionStatus.FAILED,
                "Objective could not be verified",
                tool_evidence_error,
            )
        elif not has_evidence and selected_provider() == "local" and any(s.required_tools for s in state.plan):
            _mark_terminal(state, ExecutionStatus.FAILED, "No verified evidence was produced", "Local mode could not execute required tools")
        else:
            _mark_terminal(state, ExecutionStatus.FULLY_COMPLETED, "Objective completed and verified", None)

    final = _final_response(state)
    state.final_result = final
    grounded_output = str(final.get("model_output") or "").strip()
    # Preserve compatibility for existing tests/consumers: top-level result includes model_output and tool_calls
    model_output = grounded_output
    # Preserve the original model output from persistent_state for diagnostics;
    # it must NOT override the authoritative execution state when the task has
    # failed or only partially completed. If the model claims success while tools
    # have failed, the structured state prevails.
    last_model = state.persistent_state.get("last_model_output")
    if isinstance(last_model, dict) and str(last_model.get("model_output") or "").strip():
        # When the task failed or is only partially completed, the model_output must
        # remain grounded in the evidence from tool outputs and evaluation results.
        # Do not allow the model prose to claim success over failed tool records.
        if state.execution_status in {
            ExecutionStatus.FAILED.value,
            ExecutionStatus.PARTIALLY_COMPLETED.value,
        }:
            # Keep the evidence-grounded model_output; do not replace with model prose.
            pass
        else:
            # For fully completed or other statuses, model output may reflect the
            # model's explanation grounded in the evidence.
            model_output = str(last_model.get("model_output")).strip()
            final["model_output"] = model_output
    if (
        state.execution_status == ExecutionStatus.FULLY_COMPLETED.value
        and state.tool_outputs
        and any(str(item.get("status") or "").lower() == "succeeded" for item in state.tool_outputs)
        and _model_output_contradicts_evidence(model_output)
    ):
        model_output = grounded_output
        final["model_output"] = grounded_output
    state.result = {
        "execution_mode": (last_model or {}).get("execution_mode") if isinstance(last_model, dict) else (state.persistent_state.get("execution") or {}).get("name"),
        "provider": (last_model or {}).get("provider") if isinstance(last_model, dict) else selected_provider(),
        "model": (last_model or {}).get("model") if isinstance(last_model, dict) else state.persistent_state.get("execution", {}).get("model"),
        "model_output": model_output,
        "tool_calls": [tc.to_dict() for tc in state.tool_calls],
        "execution_status": state.execution_status,
        "plan": [s.to_dict() for s in state.plan],
        "completed_steps": [s.to_dict() for s in state.plan if s.status == "completed"],
        "failed_steps": [s.to_dict() for s in state.plan if s.status in {"failed", "skipped"}],
        "remaining_steps": [s.to_dict() for s in state.plan if s.status not in {"completed", "failed", "skipped"}],
        "verification": [e.to_dict() for e in state.evaluation_results],
        "tool_outputs": state.tool_outputs[-20:],
        "recovery_history": [r.to_dict() for r in state.recovery_history],
        "summary": state.result_summary,
    }
    if state.failure_reason:
        state.result["failure_reason"] = state.failure_reason
    err_code = state.persistent_state.get("last_error_code")
    if not err_code and isinstance(state.persistent_state.get("last_action_output"), dict):
        err_code = state.persistent_state["last_action_output"].get("code")
    if err_code and "code" not in state.result:
        state.result["code"] = err_code
    if isinstance(last_model, dict):
        for k in ["notice", "normalized_input", "input_bytes", "context_used", "execution_mode", "provider", "model"]:
            if k in last_model and k not in state.result:
                state.result[k] = last_model[k]
        # Preserve explicit model_output=None for deterministic local compatibility.
        if last_model.get("execution_mode") == "deterministic_local":
            state.result["model_output"] = last_model.get("model_output")
    # Back-compat: deterministic local should report execution_mode clearly and not claim LLM output.
    if state.result.get("execution_mode") == "deterministic_local" and state.result.get("model_output") is None:
        pass
    if state.generation.get("enabled"):
        report = state.generation.get("report") or {
            "workspace": state.workspace,
            "status": state.generation.get("status"),
            "files": [a.get("path") for a in (state.generation.get("applied") or []) if isinstance(a, dict)],
            "validations": state.generation.get("validation_results") or [],
            "repair_attempts": state.generation.get("repair_attempts", 0),
        }
        state.result["generation"] = report
        state.result["workspace"] = state.workspace
        # Provide a clear model_output for CLI display.
        if not str(state.result.get("model_output") or "").strip() or state.result.get("model_output") == final.get("model_output"):
            lines = [
                f"Generation status: {state.execution_status}",
                f"Workspace: {state.workspace}",
                f"Files: {len(report.get('files') or [])}",
            ]
            vals = report.get("validations") or []
            if vals:
                ok = sum(1 for v in vals if isinstance(v, dict) and v.get("status") == "succeeded")
                lines.append(f"Validations: {ok}/{len(vals)} succeeded")
            if report.get("repair_attempts"):
                lines.append(f"Repair attempts: {report.get('repair_attempts')}")
            state.result["model_output"] = "\n".join(lines)
            final["model_output"] = state.result["model_output"]
    state.current_step = "verified"
    _event(state.task_id, "verification_completed", {"execution_status": state.execution_status})
    _persist_task_state(state)
    return state_to_checkpoint(state)


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def _route_after_plan(raw: Dict[str, Any]) -> str:
    state = _as_state(raw)
    if state.state in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
        return "end"
    if not state.plan:
        return "end"
    return "select_next"


def _route_after_select(raw: Dict[str, Any]) -> str:
    state = _as_state(raw)
    if state.state in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
        return "verify"
    step = next((s for s in state.plan if s.step_id == state.current_step_id), None)
    if step is None or step.status != "running":
        return "verify"
    return "execute_step"


def _route_after_execute(raw: Dict[str, Any]) -> str:
    state = _as_state(raw)
    if state.state in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
        return "verify"
    if state.execution_status == ExecutionStatus.WAITING_FOR_APPROVAL.value:
        return "verify"
    return "observe_evaluate"


def _route_after_evaluate(raw: Dict[str, Any]) -> str:
    state = _as_state(raw)
    if state.state in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
        return "verify"
    evaluation = state.evaluation_results[-1] if state.evaluation_results else None
    if evaluation is None:
        return "verify"
    if evaluation.outcome == EvaluationOutcome.COMPLETED.value:
        return "select_next"
    if evaluation.outcome in {EvaluationOutcome.NEEDS_APPROVAL.value, EvaluationOutcome.NEEDS_MORE_INFORMATION.value}:
        return "recover"
    return "recover"


def _route_after_recover(raw: Dict[str, Any]) -> str:
    state = _as_state(raw)
    if state.state in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
        return "verify"
    if state.current_step == "planning":
        return "plan"
    if state.execution_status in {ExecutionStatus.WAITING_FOR_APPROVAL.value, ExecutionStatus.WAITING_FOR_USER_INPUT.value}:
        return "verify"
    # if recovered, go select next; if not, select next may verify/partial
    return "select_next"


# ---------------------------------------------------------------------------
# Graph build / execution
# ---------------------------------------------------------------------------


def _build_graph():
    graph = StateGraph(dict)
    graph.add_node("normalize", node_normalize)
    graph.add_node("plan", node_plan)
    graph.add_node("select_next", node_select_next)
    graph.add_node("execute_step", node_execute_step)
    graph.add_node("observe_evaluate", node_observe_evaluate)
    graph.add_node("recover", node_recover)
    graph.add_node("verify", node_verify)

    graph.add_edge(START, "normalize")
    graph.add_edge("normalize", "plan")
    graph.add_conditional_edges("plan", _route_after_plan, {"select_next": "select_next", "end": END})
    graph.add_conditional_edges("select_next", _route_after_select, {"execute_step": "execute_step", "verify": "verify"})
    graph.add_conditional_edges("execute_step", _route_after_execute, {"observe_evaluate": "observe_evaluate", "verify": "verify"})
    graph.add_conditional_edges("observe_evaluate", _route_after_evaluate, {"select_next": "select_next", "recover": "recover"})
    graph.add_conditional_edges("recover", _route_after_recover, {"plan": "plan", "select_next": "select_next", "verify": "verify"})
    graph.add_edge("verify", END)
    return graph.compile()


_COMPILED_GRAPH = None
_GRAPH_LOCK = threading.Lock()


def _graph():
    global _COMPILED_GRAPH
    with _GRAPH_LOCK:
        if _COMPILED_GRAPH is None:
            _COMPILED_GRAPH = _build_graph()
        return _COMPILED_GRAPH


async def _build_manager(
    task_id: str,
    mcp_servers: Optional[List[Dict[str, Any]]],
    granted_approvals: Optional[List[str]],
    workspace: Optional[str] = None,
) -> Optional[MCPManager]:
    if not mcp_servers:
        return None
    manager = configure_manager(
        task_id=task_id,
        configs=mcp_servers,
        granted_fingerprints=granted_approvals or [],
        workspace=workspace,
    )
    connect_results = await connect_all(manager)
    if not any(connect_results.values()):
        logger.warning("no MCP servers connected: %s", connect_results)
    return manager


def _build_initial_state(
    user_input: str,
    task_id: str,
    resume: bool,
    checkpoint: Optional[Dict[str, Any]],
    conversation_id: Optional[str],
    conversation_messages: Optional[List[Dict[str, Any]]],
    workspace: Optional[str] = None,
) -> WorkflowState:
    if resume and isinstance(checkpoint, dict):
        state = state_from_checkpoint(checkpoint)
        state.task_id = task_id or state.task_id
        state.user_input = user_input or state.user_input
        state.objective = state.objective or _normalize_objective(state.user_input)
        state.conversation_id = conversation_id or state.conversation_id
        if workspace:
            original = os.path.normcase(os.path.abspath(str(state.workspace))) if state.workspace else ""
            supplied = os.path.normcase(os.path.abspath(str(workspace)))
            if original and original != supplied:
                raise ValueError("resume cannot change the authorized workspace")
            state.workspace = workspace
    else:
        state = WorkflowState(task_id=task_id, user_input=user_input, objective=_normalize_objective(user_input), conversation_id=conversation_id, workspace=(workspace or ""))
    state.python_runtime_pid = os.getpid()
    runtime_context = build_runtime_context(
        user_input=state.user_input,
        conversation_id=state.conversation_id,
        conversation_messages=conversation_messages or [],
        mcp_tools=[],
    )
    if state.workspace:
        runtime_context["workspace"] = {"path": state.workspace, "authorized": True}
    state.runtime_context = runtime_context
    state.persistent_state["conversation_messages"] = list(conversation_messages or [])[-MAX_CONTEXT_MESSAGES:]
    return state


def _result_payload(state: WorkflowState) -> Dict[str, Any]:
    result = dict(state.result or {})
    result.setdefault("execution_status", state.execution_status)
    result.setdefault("summary", state.result_summary)
    result.setdefault("plan", [s.to_dict() for s in state.plan])
    result.setdefault("tool_calls", [tc.to_dict() for tc in state.tool_calls])
    result.setdefault("tool_outputs", state.tool_outputs[-20:])
    result.setdefault("verification", [e.to_dict() for e in state.evaluation_results])
    result.setdefault("recovery_history", [r.to_dict() for r in state.recovery_history])
    result.setdefault("model_output", (state.final_result or {}).get("model_output") or state.result_summary or "")
    if state.failure_reason and "failure_reason" not in result:
        result["failure_reason"] = state.failure_reason
    return result


def _terminal_protocol_status(state: WorkflowState) -> str:
    if state.execution_status == ExecutionStatus.CANCELLED.value or state.state == TaskState.CANCELLED:
        return "cancelled"
    if state.execution_status == ExecutionStatus.FULLY_COMPLETED.value or state.state == TaskState.SUCCEEDED:
        return "succeeded"
    return "failed"


async def execute_task(
    user_input: str,
    task_id: str = "",
    resume: bool = False,
    checkpoint: Optional[Dict[str, Any]] = None,
    mcp_servers: Optional[List[Dict[str, Any]]] = None,
    granted_approvals: Optional[List[str]] = None,
    env: Optional[Dict[str, str]] = None,
    conversation_id: Optional[str] = None,
    conversation_messages: Optional[List[Dict[str, Any]]] = None,
    python_runtime_pid: Optional[int] = None,
    resume_checkpoint: Optional[Dict[str, Any]] = None,
    workspace: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute a task through the LangGraph System 2 workflow.

    Returns a protocol-compatible terminal result dict.
    """
    checkpoint = resume_checkpoint if resume_checkpoint is not None else checkpoint
    resume = bool(resume or checkpoint is not None)
    cancel_event = threading.Event()
    _register_cancellation(task_id, cancel_event)
    manager: Optional[MCPManager] = None
    state = _build_initial_state(user_input, task_id, resume, checkpoint, conversation_id, conversation_messages, workspace)
    if python_runtime_pid is not None:
        state.python_runtime_pid = python_runtime_pid
    env_restore: Dict[str, Optional[str]] = {}
    try:
        if env:
            for key, value in env.items():
                name = str(key)
                if not name or value is None:
                    continue
                env_restore[name] = os.environ.get(name)
                os.environ[name] = str(value)
        # Connect MCP before planning so tool discovery is real.
        manager = await _build_manager(task_id, mcp_servers, granted_approvals, state.workspace)
        tools = _available_tools(manager)
        state.runtime_context = build_runtime_context(
            user_input=state.user_input,
            conversation_id=state.conversation_id,
            conversation_messages=conversation_messages or [],
            mcp_tools=tools,
        )
        if state.workspace:
            state.runtime_context["workspace"] = {"path": state.workspace, "authorized": True}
        _set_manager(task_id, manager)

        # Fail fast for impossible provider/tool combinations.
        if manager and manager.configs() and selected_provider() == "local":
            state.state = TaskState.FAILED
            state.execution_status = ExecutionStatus.FAILED.value
            state.failure_reason = "MCP tools require CRANE_MODEL_PROVIDER=ollama with a tool-capable local model"
            state.result_summary = "Configured provider cannot execute MCP tools autonomously"
            state.current_step = "provider_incompatible"
            state.result = {
                "execution_mode": "deterministic_local",
                "provider": "local",
                "model_output": "MCP tools are configured but the deterministic local provider cannot execute them autonomously. Configure CRANE_MODEL_PROVIDER=ollama with a tool-capable model.",
                "execution_status": state.execution_status,
                "summary": state.result_summary,
                "failure_reason": state.failure_reason,
                "tool_calls": [],
                "tool_outputs": [],
                "verification": [],
                "plan": [],
            }
            _persist_task_state(state)
            return {
                "task_id": task_id,
                "status": "failed",
                "result": state.result,
                "result_summary": state.result_summary,
                "failure_reason": state.failure_reason,
                "graph_steps": state.graph_steps,
                "wall_clock_ms": _elapsed_ms(state),
                "current_step": state.current_step,
                "checkpoint": state_to_checkpoint(state),
                "execution_status": state.execution_status,
            }

        final_raw = await _graph().ainvoke(state_to_checkpoint(state), config={"recursion_limit": MAX_GRAPH_STEPS * 4})
        state = _as_state(final_raw)
        _pop_manager(task_id)
        if cancel_event.is_set() and state.state != TaskState.CANCELLED:
            _mark_terminal(state, ExecutionStatus.CANCELLED, "Task cancelled", "Task cancelled by supervisor request")
            state.final_result = _final_response(state)
            state.result = _result_payload(state)
        if state.state not in {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED}:
            # Should not happen, but never leave ambiguous terminal state.
            verified = await node_verify(state_to_checkpoint(state))
            state = _as_state(verified)
        if not state.final_result:
            state.final_result = _final_response(state)
        if not state.result:
            state.result = _result_payload(state)
        _persist_task_state(state)
    except WorkflowCancelled:
        state = _as_state(state_to_checkpoint(state))
        _pop_manager(task_id)
        _mark_terminal(state, ExecutionStatus.CANCELLED, "Task cancelled", "Task cancelled by supervisor request")
        state.final_result = _final_response(state)
        state.result = _result_payload(state)
        _persist_task_state(state)
    except ProviderError as exc:
        _pop_manager(task_id)
        state.state = TaskState.FAILED
        state.execution_status = ExecutionStatus.FAILED.value
        state.failure_reason = exc.message
        state.result_summary = "Model provider error"
        state.result = {
            "execution_mode": selected_provider(),
            "provider": selected_provider(),
            "model_output": exc.message,
            "execution_status": state.execution_status,
            "summary": state.result_summary,
            "failure_reason": state.failure_reason,
            "tool_calls": [tc.to_dict() for tc in state.tool_calls],
            "tool_outputs": state.tool_outputs[-20:],
            "verification": [e.to_dict() for e in state.evaluation_results],
            "recovery_history": [r.to_dict() for r in state.recovery_history],
            "plan": [s.to_dict() for s in state.plan],
        }
        _persist_task_state(state)
    except Exception as exc:  # noqa: BLE001
        logger.exception("workflow execution failed for %s", task_id)
        _pop_manager(task_id)
        state.state = TaskState.FAILED
        state.execution_status = ExecutionStatus.FAILED.value
        state.failure_reason = f"Workflow execution failed: {type(exc).__name__}"
        state.result_summary = "Workflow execution failed"
        state.result = {
            "execution_status": state.execution_status,
            "summary": state.result_summary,
            "failure_reason": state.failure_reason,
            "model_output": state.failure_reason,
            "tool_calls": [tc.to_dict() for tc in state.tool_calls],
            "tool_outputs": state.tool_outputs[-20:],
            "verification": [e.to_dict() for e in state.evaluation_results],
            "recovery_history": [r.to_dict() for r in state.recovery_history],
            "plan": [s.to_dict() for s in state.plan],
        }
        _persist_task_state(state)
    finally:
        for name, previous in env_restore.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous
        _unregister_cancellation(task_id)
        _pop_manager(task_id)
        if manager is not None:
            with contextlib.suppress(Exception):
                await shutdown_all(manager)

    status = _terminal_protocol_status(state)
    result = _result_payload(state)
    return {
        "task_id": task_id,
        "status": status,
        "result": result,
        "result_summary": state.result_summary,
        "failure_reason": state.failure_reason,
        "graph_steps": state.graph_steps,
        "wall_clock_ms": state.wall_clock_ms or _elapsed_ms(state),
        "current_step": state.current_step,
        "checkpoint": state_to_checkpoint(state),
        "execution_status": state.execution_status,
    }
