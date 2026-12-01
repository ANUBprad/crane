"""Focused System 2 workflow tests (unit-level, no live Ollama/MCP)."""
from __future__ import annotations

import asyncio
import os
import threading
import unittest
from unittest import mock

from crane.python_runtime import protocol, workflow_engine
from crane.python_runtime.workflow_state import (
    EvaluationOutcome,
    ExecutionStatus,
    MAX_MODEL_CALLS_PER_TASK,
    MAX_RETRIES_PER_STEP,
    PlanStep,
    TaskState,
    WorkflowState,
)


class PlanValidationTests(unittest.TestCase):
    def test_rejects_cycle(self) -> None:
        state = WorkflowState(task_id="t1", user_input="x", objective="x")
        plan = [
            PlanStep(step_id="a", description="a", expected_outcome="a", dependencies=["b"], completion_criteria="a"),
            PlanStep(step_id="b", description="b", expected_outcome="b", dependencies=["a"], completion_criteria="b"),
        ]
        ok, err = workflow_engine._validate_plan(state, plan, {})
        self.assertFalse(ok)
        self.assertIn("cyclic", err.lower())

    def test_rejects_unknown_tool(self) -> None:
        state = WorkflowState(task_id="t1", user_input="x", objective="x")
        plan = [
            PlanStep(
                step_id="s1", description="d", expected_outcome="e", dependencies=[],
                required_tools=["missing_tool"], completion_criteria="c",
            )
        ]
        ok, err = workflow_engine._validate_plan(state, plan, {"web_search": {"name": "web_search"}})
        self.assertFalse(ok)
        self.assertIn("unknown tool", err.lower())

    def test_objective_prohibitions_filter_tools_without_granting_others(self) -> None:
        tools_by_name = {
            "crane_builtin_web_search": {
                "model_name": "crane_builtin_web_search", "name": "web_search",
                "server_id": "crane-builtin", "policy_class": "approval_required",
            },
            "web_search": {
                "model_name": "crane_builtin_web_search", "name": "web_search",
                "server_id": "crane-builtin", "policy_class": "approval_required",
            },
            "crane_builtin_run_python": {
                "model_name": "crane_builtin_run_python", "name": "run_python",
                "server_id": "crane-builtin", "policy_class": "approval_required",
            },
            "run_python": {
                "model_name": "crane_builtin_run_python", "name": "run_python",
                "server_id": "crane-builtin", "policy_class": "approval_required",
            },
        }
        objective = (
            "Use exactly one run_python call. "
            "Do not use web_search or fetch_url."
        )

        filtered = workflow_engine._apply_objective_tool_constraints(objective, tools_by_name)

        self.assertEqual(set(filtered), {"crane_builtin_run_python", "run_python"})
        self.assertEqual(filtered["run_python"]["policy_class"], "approval_required")

    def test_recovery_replan_preserves_explicit_tool_intent(self) -> None:
        tools_by_name = {
            "run_python": {
                "model_name": "crane_builtin_run_python", "name": "run_python",
                "server_id": "crane-builtin", "policy_class": "approval_required",
            },
        }
        state = WorkflowState(
            task_id="replan",
            user_input="Repair calc.py using exactly one run_python call.",
            objective="Repair calc.py using exactly one run_python call.",
        )

        plan = workflow_engine._replan_remaining_plan(state, tools_by_name)

        self.assertEqual([step.required_tools for step in plan], [["run_python"]])

    def test_rejects_missing_fields_and_duplicate_ids(self) -> None:
        state = WorkflowState(task_id="t1", user_input="x", objective="x")
        bad = [PlanStep(step_id="s1", description="", expected_outcome="e", completion_criteria="c")]
        ok, err = workflow_engine._validate_plan(state, bad, {})
        self.assertFalse(ok)
        self.assertIn("missing required fields", err.lower())

        dup = [
            PlanStep(step_id="s1", description="d", expected_outcome="e", completion_criteria="c"),
            PlanStep(step_id="s1", description="d2", expected_outcome="e2", completion_criteria="c2"),
        ]
        ok, err = workflow_engine._validate_plan(state, dup, {})
        self.assertFalse(ok)
        self.assertIn("Duplicate step ID", err)


class EvaluationAndStateTests(unittest.TestCase):
    def test_deterministic_local_no_tool_step_completes(self) -> None:
        state = WorkflowState(task_id="t1", user_input="hello", objective="hello")
        step = PlanStep(step_id="respond", description="respond", expected_outcome="resp", completion_criteria="done")
        out = {"execution_mode": "deterministic_local", "provider": "local", "model_output": None}
        ev = workflow_engine._evaluation_from_output(state, step, out)
        self.assertEqual(ev.outcome, EvaluationOutcome.COMPLETED.value)

    def test_missing_required_tool_evidence_retries_same_step(self) -> None:
        state = WorkflowState(task_id="t1", user_input="x", objective="x")
        step = PlanStep(
            step_id="s1", description="d", expected_outcome="e",
            completion_criteria="c", required_tools=["run_python"],
        )
        output = {
            "execution_mode": "langchain_ollama_mcp",
            "model_output": '{"name": "run_python", "parameters": {"code": "print(1)"}}',
            "tool_calls": [],
        }

        with mock.patch.object(workflow_engine, "_tool_index", return_value={"run_python": {}}):
            evaluation = workflow_engine._evaluation_from_output(state, step, output)

        self.assertEqual(evaluation.outcome, EvaluationOutcome.PARTIALLY_COMPLETED.value)
        self.assertEqual(evaluation.next_action, "retry")

    def test_tool_failure_classifies_as_failed(self) -> None:
        state = WorkflowState(task_id="t1", user_input="x", objective="x")
        step = PlanStep(step_id="s1", description="d", expected_outcome="e", completion_criteria="c")
        ev = workflow_engine._evaluation_from_output(state, step, {"status": "failed", "error": "boom"})
        self.assertEqual(ev.outcome, EvaluationOutcome.FAILED.value)

    def test_waiting_approval_maps_to_failed_terminal_with_execution_status(self) -> None:
        state = WorkflowState(task_id="t1", user_input="x", objective="x")
        workflow_engine._mark_terminal(state, ExecutionStatus.WAITING_FOR_APPROVAL, "Waiting for approval", "Approval required")
        self.assertEqual(state.state, TaskState.FAILED)
        self.assertEqual(state.execution_status, ExecutionStatus.WAITING_FOR_APPROVAL.value)
        self.assertEqual(state.failure_reason, "Approval required")


class WorkflowIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_mode_with_mcp_tools_fails_without_fake_autonomy(self) -> None:
        async def no_connect(manager):
            return {}
        with mock.patch.dict(os.environ, {"CRANE_MODEL_PROVIDER": "local"}, clear=False), \
             mock.patch.object(protocol, "write_stdout", lambda *_: None), \
             mock.patch.object(workflow_engine, "connect_all", side_effect=no_connect), \
             mock.patch.object(workflow_engine, "configure_manager") as cfg:
            mgr = mock.Mock()
            mgr.configs.return_value = [{"server_id": "s1"}]
            mgr.tools.return_value = []
            mgr.langchain_tools.return_value = []
            cfg.return_value = mgr
            result = await workflow_engine.execute_task(
                "use tools",
                task_id="t-local-mcp",
                mcp_servers=[{"server_id": "s1", "name": "s1", "transport": "stdio", "command": "python", "args": ["server.py"], "enabled": True}],
            )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result.get("execution_status"), ExecutionStatus.FAILED.value)
        self.assertIn("MCP tools require", result.get("failure_reason") or "")

    async def test_cancellation_interrupts_blocking_model_call(self) -> None:
        task_id = "t-cancel-blocking"
        started = threading.Event()
        release = threading.Event()

        def slow_invoke(*args, **kwargs):
            started.set()
            release.wait(2)
            return {"execution_mode": "deterministic_local", "provider": "local", "model_output": "ok"}

        with mock.patch.dict(os.environ, {"CRANE_MODEL_PROVIDER": "local"}, clear=False), \
             mock.patch.object(protocol, "write_stdout", lambda *_: None), \
             mock.patch.object(workflow_engine, "invoke_provider", side_effect=slow_invoke):
            task = asyncio.create_task(workflow_engine.execute_task("hello", task_id=task_id))
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            workflow_engine.request_cancellation(task_id)
            result = await asyncio.wait_for(task, 2)
            release.set()
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["execution_status"], ExecutionStatus.CANCELLED.value)


if __name__ == "__main__":
    unittest.main()
