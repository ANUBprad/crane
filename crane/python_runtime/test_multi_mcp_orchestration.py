"""Deterministic regressions for multi-MCP-server orchestration."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

from crane.mcp_runtime import MCPManager, MCPServerConfig, action_fingerprint, model_tool_name
from crane.python_runtime import protocol, workflow_engine
from crane.python_runtime.workflow_state import PlanStep, WorkflowState

ROOT = Path(__file__).resolve().parents[2]
TEST_SERVER = ROOT / "crane" / "mcp_runtime" / "test_server.py"
OLLAMA_ENV = {"CRANE_MODEL_PROVIDER": "ollama"}
SOURCE_TOKEN = "SOURCE-TOKEN-7419"
DISCONNECT_TOKEN = "DISCONNECT-TOKEN-9281"


def stdio_config(server_id: str, probe_file: Path | None = None) -> MCPServerConfig:
    env = {}
    if probe_file is not None:
        env["CRANE_MCP_TOOL_PROBE_STATUS_FILE"] = str(probe_file)
    return MCPServerConfig.from_dict({
        "server_id": server_id,
        "name": f"Multi test {server_id}",
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(TEST_SERVER)],
        "env": env,
        "enabled": True,
        "connect_timeout_seconds": 10,
        "invocation_timeout_seconds": 20,
    })


def broken_config(server_id: str) -> MCPServerConfig:
    return MCPServerConfig.from_dict({
        "server_id": server_id,
        "name": f"Broken {server_id}",
        "transport": "streamable_http",
        "url": "http://127.0.0.1:1/mcp",
        "enabled": True,
        "connect_timeout_seconds": 1,
        "invocation_timeout_seconds": 1,
    })


def make_step(step_id: str, description: str, tools: List[str] | None = None, deps: List[str] | None = None) -> PlanStep:
    return PlanStep(
        step_id=step_id,
        description=description,
        expected_outcome=description,
        dependencies=deps or [],
        required_tools=tools or [],
        risk_classification="low",
        completion_criteria=description,
    )


def _allow_test_python(test: unittest.TestCase) -> None:
    """Explicitly trust the running interpreter for real stdio test servers."""
    patcher = mock.patch.dict(
        os.environ,
        {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + sys.executable},
    )
    patcher.start()
    test.addCleanup(patcher.stop)


class ToolNamespaceTests(unittest.TestCase):
    def setUp(self) -> None:
        _allow_test_python(self)

    def test_sanitized_server_id_collisions_do_not_collapse(self) -> None:
        pairs = [("srv-1", "get_value"), ("srv.1", "get_value"), ("srv_1", "get_value")]
        names = [model_tool_name(server_id, tool_name, pairs) for server_id, tool_name in pairs]
        self.assertEqual(len(set(names)), 3)
        self.assertTrue(all(name.endswith("_get_value") for name in names))

        nested = [("srv", "get_value"), ("srv_get_value", "get_value")]
        nested_names = [model_tool_name(server_id, tool_name, nested) for server_id, tool_name in nested]
        self.assertEqual(len(set(nested_names)), 2)

    def test_model_tool_loop_is_restricted_to_planned_tools(self) -> None:
        class _NamedTool:
            def __init__(self, name: str) -> None:
                self.name = name

        all_tools = [
            _NamedTool("multi_a_get_test_echo"),
            _NamedTool("multi_b_tool_probe"),
        ]
        tools_by_name = {tool.name: {"model_name": tool.name} for tool in all_tools}
        dependent = make_step("dependent", "Probe through the second server.", ["multi_b_tool_probe"])

        selected = workflow_engine._model_tools_for_step(dependent, all_tools, tools_by_name, False)

        self.assertEqual([tool.name for tool in selected], ["multi_b_tool_probe"])
        verification = make_step("verify", "Summarize verified evidence.")
        self.assertEqual(
            workflow_engine._model_tools_for_step(verification, all_tools, tools_by_name, True),
            [],
        )

    def test_explicit_tool_names_become_ordered_dependent_steps(self) -> None:
        tools_by_name = {
            "multi_a_get_test_echo": {"model_name": "multi_a_get_test_echo", "name": "get_test_echo", "policy_class": "allowed"},
            "multi_b_tool_probe": {"model_name": "multi_b_tool_probe", "name": "tool_probe", "policy_class": "allowed"},
            "multi_a_delete_test_record": {"model_name": "multi_a_delete_test_record", "name": "delete_test_record", "policy_class": "approval_required"},
        }
        objective = (
            "First call multi_a_get_test_echo, then call multi_b_tool_probe. "
            "Do not use multi_a_delete_test_record."
        )

        plan = workflow_engine._plan_from_explicit_tools(objective, tools_by_name)

        self.assertIsNotNone(plan)
        self.assertEqual([step.required_tools for step in plan], [
            ["multi_a_get_test_echo"],
            ["multi_b_tool_probe"],
        ])
        self.assertEqual(plan[1].dependencies, [plan[0].step_id])
        self.assertFalse(any(step.approval_required for step in plan))

    def test_capability_plan_uses_metadata_for_outcome_based_objective(self) -> None:
        tools = {
            "source_get_record": {
                "model_name": "source_get_record", "name": "get_record",
                "server_id": "source", "server_name": "Record source",
                "description": "Retrieve a stored record and its current value.",
                "input_schema": {"type": "object", "properties": {"record_id": {"type": "string"}}},
                "annotations": {"readOnlyHint": True}, "policy_class": "allowed",
            },
            "source_transform_value": {
                "model_name": "source_transform_value", "name": "transform_value",
                "server_id": "source", "server_name": "Record source",
                "description": "Transform a returned value into a normalized value.",
                "input_schema": {"type": "object", "properties": {"value": {"type": "string"}}},
                "annotations": {"readOnlyHint": True}, "policy_class": "allowed",
            },
            "sink_submit_value": {
                "model_name": "sink_submit_value", "name": "submit_value",
                "server_id": "sink", "server_name": "Submission sink",
                "description": "Submit a value to the connected service.",
                "input_schema": {"type": "object", "properties": {"value": {"type": "string"}}},
                "annotations": {}, "policy_class": "approval_required",
            },
        }
        objective = (
            "Retrieve a record from one connected service, transform the returned value, "
            "and submit it to another connected service."
        )

        plan = workflow_engine._capability_plan(objective, tools)

        tool_steps = [step for step in plan if step.required_tools]
        self.assertEqual(
            [step.required_tools for step in tool_steps],
            [["source_get_record"], ["source_transform_value"], ["sink_submit_value"]],
        )
        self.assertEqual(tool_steps[1].dependencies, [tool_steps[0].step_id])
        self.assertEqual(tool_steps[2].dependencies, [tool_steps[1].step_id])
        self.assertFalse(tool_steps[0].approval_required)
        self.assertTrue(tool_steps[-1].approval_required)
        self.assertIsNone(workflow_engine._plan_requires_clarification(plan))

    def test_incomplete_model_plan_is_rejected_before_execution(self) -> None:
        tools = {
            "source_get_record": {
                "model_name": "source_get_record", "name": "get_record", "server_id": "source",
                "description": "Retrieve a stored record and its current value.",
                "annotations": {"readOnlyHint": True}, "policy_class": "allowed",
            },
            "sink_submit_value": {
                "model_name": "sink_submit_value", "name": "submit_value", "server_id": "sink",
                "description": "Submit a value to the connected service.",
                "annotations": {}, "policy_class": "approval_required",
            },
        }
        objective = (
            "Retrieve a record from one connected service, "
            "then submit that exact value to another connected service."
        )
        incomplete = [
            make_step("retrieve", "Retrieve the stored record.", ["source_get_record"]),
            make_step("respond", "Summarize the retrieved value."),
        ]
        incomplete[0].required_capabilities = ["retrieve"]

        self.assertFalse(workflow_engine._plan_covers_objective(incomplete, objective, tools))

        capability_plan = workflow_engine._capability_plan(objective, tools)
        self.assertTrue(workflow_engine._plan_covers_objective(capability_plan, objective, tools))

    def test_model_plan_tools_are_grounded_in_available_metadata(self) -> None:
        tools = {
            "source_get_record": {
                "model_name": "source_get_record", "name": "get_record",
                "server_id": "source", "server_name": "Record source",
                "description": "Retrieve a stored record and its current value.",
                "input_schema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True}, "policy_class": "allowed",
            },
        }
        plan = [make_step(
            "retrieve", "Retrieve a record from a connected service.", ["invented_tool"],
        )]

        grounded, ambiguous = workflow_engine._ground_plan_tools(
            plan, "Retrieve a record from a connected service.", tools,
        )

        self.assertFalse(ambiguous)
        self.assertEqual(grounded[0].required_tools, ["source_get_record"])
        self.assertGreaterEqual(grounded[0].confidence, 0.6)

    def test_low_confidence_plan_requests_clarification(self) -> None:
        step = make_step("retrieve", "Retrieve a record from an unnamed service.")
        step.clarifying_question = "Which connected service stores the record?"

        self.assertEqual(
            workflow_engine._plan_requires_clarification([step]),
            "Which connected service stores the record?",
        )

    def test_provider_observation_matches_authoritative_invocation(self) -> None:
        text = '{\n  "echo": "MATCH-TOKEN"\n}'
        call = {
            "name": "multi_a_get_test_echo",
            "arguments": {"value": "MATCH-TOKEN"},
            "result": {"value": text},
        }
        invocation = {
            "tool_name": "get_test_echo",
            "arguments": {"value": "MATCH-TOKEN"},
            "result": {"structured": None, "text": text},
        }

        self.assertTrue(workflow_engine._tool_call_matches_invocation(call, invocation))
        invocation["result"] = {"structured": None, "text": '{"echo": "DIFFERENT"}'}
        self.assertFalse(workflow_engine._tool_call_matches_invocation(call, invocation))

    def test_two_live_servers_keep_distinct_names_and_isolate_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            probe_file = Path(tmp) / "probe.json"

            async def scenario() -> None:
                manager = MCPManager(task_id="multi-namespace")
                config_a = stdio_config("multi_a", probe_file)
                config_b = stdio_config("multi_b", probe_file)
                config_bad = broken_config("multi_bad")
                for config in (config_a, config_b, config_bad):
                    manager.add_config(config)
                try:
                    results = await _mcp_connect_all(manager)
                    self.assertTrue(results[config_a.server_id])
                    self.assertTrue(results[config_b.server_id])
                    self.assertFalse(results[config_bad.server_id])

                    tools_a = manager.server_tools(config_a.server_id)
                    tools_b = manager.server_tools(config_b.server_id)
                    self.assertEqual(len(tools_a), 5)
                    self.assertEqual(len(tools_b), 5)
                    self.assertEqual({tool.server_id for tool in tools_a.values()}, {"multi_a"})
                    self.assertEqual({tool.server_id for tool in tools_b.values()}, {"multi_b"})

                    names = [tool.name for tool in manager.langchain_tools()]
                    self.assertEqual(len(names), len(set(names)))
                    self.assertEqual(sum(name.startswith("multi_a_") for name in names), 5)
                    self.assertEqual(sum(name.startswith("multi_b_") for name in names), 5)

                    index = workflow_engine._tool_index(manager)
                    self.assertIn("multi_a_get_test_echo", index)
                    self.assertIn("multi_b_get_test_echo", index)
                    self.assertNotIn("get_test_echo", index)
                    step_a = make_step("a", "echo", ["multi_a_get_test_echo"])
                    step_b = make_step("b", "echo", ["multi_b_get_test_echo"])
                    state_a = WorkflowState(task_id="select-a", user_input="echo", objective="echo")
                    state_b = WorkflowState(task_id="select-b", user_input="echo", objective="echo")
                    self.assertEqual(workflow_engine._select_tool_for_step(state_a, step_a, index)["server_id"], "multi_a")
                    self.assertEqual(workflow_engine._select_tool_for_step(state_b, step_b, index)["server_id"], "multi_b")

                    record_a = await manager.invoke("multi_a", "get_test_echo", {"value": "A-VALUE"})
                    record_b = await manager.invoke("multi_b", "get_test_echo", {"value": "B-VALUE"})
                    self.assertEqual(record_a.status, "succeeded")
                    self.assertEqual(record_b.status, "succeeded")
                    self.assertIn("A-VALUE", record_a.result_text)
                    self.assertIn("B-VALUE", record_b.result_text)

                    states = {state["config"]["server_id"]: state for state in manager.server_states()}
                    self.assertTrue(states["multi_a"]["connected"])
                    self.assertTrue(states["multi_b"]["connected"])
                    self.assertFalse(states["multi_bad"]["connected"])

                    await manager.disconnect("multi_a")
                    states = {state["config"]["server_id"]: state for state in manager.server_states()}
                    self.assertFalse(states["multi_a"]["connected"])
                    self.assertTrue(states["multi_b"]["connected"])
                    after_disconnect = await manager.invoke("multi_b", "get_test_echo", {"value": "STILL-ALIVE"})
                    self.assertEqual(after_disconnect.status, "succeeded")

                    await manager.connect(config_a)
                    states = {state["config"]["server_id"]: state for state in manager.server_states()}
                    self.assertTrue(states["multi_a"]["connected"])
                    self.assertTrue(states["multi_b"]["connected"])

                    records = await asyncio.gather(
                        manager.invoke("multi_a", "get_test_echo", {"value": "parallel-a"}, invocation_id="parallel-a"),
                        manager.invoke("multi_b", "get_test_echo", {"value": "parallel-b"}, invocation_id="parallel-b"),
                    )
                    self.assertEqual([record.invocation_id for record in records], ["parallel-a", "parallel-b"])
                    self.assertEqual([record.server_id for record in records], ["multi_a", "multi_b"])
                finally:
                    await _mcp_shutdown_all(manager)

            asyncio.run(scenario())

    def test_each_server_unavailability_is_isolated(self) -> None:
        for unavailable, available in (("first", "second"), ("second", "first")):
            with self.subTest(unavailable=unavailable):
                manager = MCPManager(task_id=f"unavailable-{unavailable}")
                manager.add_config(broken_config(f"bad_{unavailable}"))
                manager.add_config(stdio_config(f"good_{available}"))
                try:
                    results = asyncio.run(_mcp_connect_all(manager))
                    self.assertFalse(results[f"bad_{unavailable}"])
                    self.assertTrue(results[f"good_{available}"])
                finally:
                    asyncio.run(_mcp_shutdown_all(manager))


class CrossServerExecutionTests(unittest.TestCase):
    def setUp(self) -> None:
        _allow_test_python(self)

    def test_prior_tool_evidence_is_injected_into_later_model_prompt(self) -> None:
        state = WorkflowState(task_id="evidence-prompt", user_input="follow up", objective="follow up")
        step = make_step("follow", "Use the source result in a dependent call.")
        state.tool_outputs.append({
            "step_id": "source",
            "server_id": "multi_a",
            "tool_name": "get_test_echo",
            "status": "succeeded",
            "result": {"text": json.dumps({"echo": SOURCE_TOKEN})},
        })
        captured: Dict[str, Any] = {}

        def fake_provider(prompt: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
            captured["prompt"] = prompt
            return {"execution_mode": "test", "provider": "test", "model": "none", "model_output": "done"}

        with mock.patch.dict(os.environ, OLLAMA_ENV), \
             mock.patch.object(workflow_engine, "prepare_provider"), \
             mock.patch.object(workflow_engine, "warm_provider"), \
             mock.patch.object(workflow_engine, "invoke_provider", side_effect=fake_provider):
            asyncio.run(workflow_engine._invoke_model_for_step(state, step, None, []))

        self.assertIn("multi_a.get_test_echo", captured["prompt"])
        self.assertIn(SOURCE_TOKEN, captured["prompt"])
        self.assertIn("Exact values to reuse verbatim", captured["prompt"])
        self.assertIn(f"echo={SOURCE_TOKEN}", captured["prompt"])
        self.assertIn(f"Use this exact value verbatim for the current tool call: {SOURCE_TOKEN}", captured["prompt"])

    def test_autonomous_two_server_workflow_propagates_real_tool_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            probe_file = Path(tmp) / "probe.json"
            tool_results: List[Dict[str, Any]] = []
            prompts: List[str] = []
            fallback_prompts: List[str] = []

            def write_stdout(message: Dict[str, Any]) -> None:
                decoded = protocol.decode(protocol.encode(message))
                if decoded["type"] == protocol.TYPE_TOOL_RESULT:
                    tool_results.append(decoded)

            async def fake_model(prompt: str, tools: list, env: Any = None, system_prompt: str = "", messages: Any = None, **kwargs: Any) -> Dict[str, Any]:
                prompts.append(prompt)
                if len(prompts) == 1:
                    tool = next(item for item in tools if item.name == "multi_a_get_test_echo")
                    output = await tool.ainvoke({"value": SOURCE_TOKEN})
                    return {
                        "execution_mode": "test_tool_model", "provider": "test", "model": "none",
                        "model_output": f"Source server returned {output}",
                        "notice": None,
                    }
                if len(prompts) == 2:
                    tool = next(item for item in tools if item.name == "multi_b_tool_probe")
                    output = await tool.ainvoke({"value": SOURCE_TOKEN})
                    return {
                        "execution_mode": "test_tool_model", "provider": "test", "model": "none",
                        "model_output": f"Dependent server probed {output}",
                        "notice": None,
                    }
                return {
                    "execution_mode": "test_tool_model", "provider": "test", "model": "none",
                    "model_output": f"Cross-server workflow used {SOURCE_TOKEN} from multi_a in multi_b.",
                    "notice": None,
                }

            def reasoning_fallback(prompt: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
                fallback_prompts.append(prompt)
                if len(fallback_prompts) < 3:
                    self.fail("non-tool provider path executed for an MCP tool step")
                self.assertIn(SOURCE_TOKEN, prompt)
                return {
                    "execution_mode": "test_provider", "provider": "test", "model": "none",
                    "model_output": f"Cross-server workflow used {SOURCE_TOKEN} from multi_a in multi_b.",
                    "notice": None,
                }

            plan = [
                make_step("source", "Call the source-server echo tool and capture its exact returned value.", ["multi_a_get_test_echo"]),
                make_step("dependent", "Call the dependent-server probe tool with the exact value returned by the source server.", ["multi_b_tool_probe"], ["source"]),
                make_step("verify_and_summarize", "Summarize the verified cross-server result.", [], ["dependent"]),
            ]

            with mock.patch.dict(os.environ, OLLAMA_ENV), \
                 mock.patch.object(protocol, "write_stdout", side_effect=write_stdout), \
                 mock.patch.object(workflow_engine, "prepare_provider"), \
                 mock.patch.object(workflow_engine, "warm_provider"), \
                 mock.patch.object(workflow_engine, "_build_plan_with_model", return_value=None), \
                 mock.patch.object(workflow_engine, "invoke_with_tools", side_effect=fake_model), \
                 mock.patch.object(workflow_engine, "invoke_provider", side_effect=reasoning_fallback), \
                 mock.patch.object(workflow_engine, "_default_plan", return_value=plan):
                outcome = asyncio.run(workflow_engine.execute_task(
                    "Use the source MCP server to echo a token, then use that exact token with the dependent MCP server.",
                    task_id="multi-cross-deterministic",
                    mcp_servers=[
                        stdio_config("multi_a", probe_file).to_dict(),
                        stdio_config("multi_b", probe_file).to_dict(),
                    ],
                ))

            self.assertEqual(outcome["status"], "succeeded")
            self.assertEqual(outcome["execution_status"], "fully_completed")
            self.assertIn("multi_a.get_test_echo", prompts[1])
            self.assertIn(SOURCE_TOKEN, prompts[1])
            self.assertEqual(len(tool_results), 2)
            self.assertEqual({result["server_id"] for result in tool_results}, {"multi_a", "multi_b"})
            invocation_ids = [result["invocation_id"] for result in tool_results]
            self.assertEqual(len(invocation_ids), len(set(invocation_ids)))
            dependent = next(result for result in tool_results if result["server_id"] == "multi_b")
            self.assertIn(SOURCE_TOKEN, json.dumps(dependent, ensure_ascii=False))
            self.assertIn(SOURCE_TOKEN, probe_file.read_text(encoding="utf-8"))

    def test_mid_workflow_disconnect_does_not_stop_the_other_server(self) -> None:
        tool_results: List[Dict[str, Any]] = []
        prompts: List[str] = []
        fallback_prompts: List[str] = []
        states_after_disconnect: Dict[str, bool] = {}

        def write_stdout(message: Dict[str, Any]) -> None:
            decoded = protocol.decode(protocol.encode(message))
            if decoded["type"] == protocol.TYPE_TOOL_RESULT:
                tool_results.append(decoded)

        async def fake_model(prompt: str, tools: list, **kwargs: Any) -> Dict[str, Any]:
            prompts.append(prompt)
            manager = workflow_engine._get_manager("multi-mid-disconnect")
            if len(prompts) == 1:
                tool = next(item for item in tools if item.name == "multi_a_get_test_echo")
                output = await tool.ainvoke({"value": DISCONNECT_TOKEN})
                self.assertIsNotNone(manager)
                await manager.disconnect("multi_a")
                states_after_disconnect.update({
                    state["config"]["server_id"]: state["connected"]
                    for state in manager.server_states()
                })
                return {
                    "execution_mode": "test_tool_model", "provider": "test", "model": "none",
                    "model_output": f"Source returned {output}", "notice": None,
                }
            if len(prompts) == 2:
                tool = next(item for item in tools if item.name == "multi_b_tool_probe")
                output = await tool.ainvoke({"value": DISCONNECT_TOKEN})
                return {
                    "execution_mode": "test_tool_model", "provider": "test", "model": "none",
                    "model_output": f"Dependent returned {output}", "notice": None,
                }
            return {
                "execution_mode": "test_tool_model", "provider": "test", "model": "none",
                "model_output": f"Used {DISCONNECT_TOKEN} after source server disconnected.",
                "notice": None,
            }

        def reasoning_fallback(prompt: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
            fallback_prompts.append(prompt)
            if len(fallback_prompts) < 3:
                self.fail("non-tool provider path executed for an MCP tool step")
            self.assertIn(DISCONNECT_TOKEN, prompt)
            return {
                "execution_mode": "test_provider", "provider": "test", "model": "none",
                "model_output": f"Used {DISCONNECT_TOKEN} after source server disconnected.",
                "notice": None,
            }

        plan = [
            make_step("source", "Call the source-server echo tool.", ["multi_a_get_test_echo"]),
            make_step("dependent", "Call the dependent-server probe tool with the source token.", ["multi_b_tool_probe"], ["source"]),
            make_step("verify_and_summarize", "Summarize the verified cross-server result.", [], ["dependent"]),
        ]
        with mock.patch.dict(os.environ, OLLAMA_ENV), \
             mock.patch.object(protocol, "write_stdout", side_effect=write_stdout), \
             mock.patch.object(workflow_engine, "prepare_provider"), \
             mock.patch.object(workflow_engine, "warm_provider"), \
             mock.patch.object(workflow_engine, "_build_plan_with_model", return_value=None), \
             mock.patch.object(workflow_engine, "invoke_with_tools", side_effect=fake_model), \
             mock.patch.object(workflow_engine, "invoke_provider", side_effect=reasoning_fallback), \
             mock.patch.object(workflow_engine, "_default_plan", return_value=plan):
            outcome = asyncio.run(workflow_engine.execute_task(
                "Echo a token on source, disconnect source, then probe dependent with that token.",
                task_id="multi-mid-disconnect",
                mcp_servers=[
                    stdio_config("multi_a").to_dict(),
                    stdio_config("multi_b").to_dict(),
                ],
            ))

        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["execution_status"], "fully_completed")
        self.assertEqual(states_after_disconnect, {"multi_a": False, "multi_b": True})
        self.assertEqual(len(tool_results), 2)
        self.assertEqual([result["server_id"] for result in tool_results], ["multi_a", "multi_b"])
        self.assertTrue(all(result["status"] == "succeeded" for result in tool_results))
        dependent = tool_results[1]
        self.assertIn(DISCONNECT_TOKEN, json.dumps(dependent, ensure_ascii=False))

    def test_grant_for_one_server_does_not_authorize_another_server(self) -> None:
        state = WorkflowState(task_id="approval-isolation", user_input="delete", objective="delete")
        step = make_step("delete", "Delete records on both servers.")
        arguments = {"record_id": "r1"}
        blocked_a = {
            "invocation_id": "inv-a", "server_id": "multi_a", "tool_name": "delete_test_record",
            "arguments": dict(arguments), "status": "blocked", "policy_decision": "approval_required",
            "error": "This tool requires explicit approval for this exact action",
        }
        blocked_b = dict(blocked_a, invocation_id="inv-b", server_id="multi_b")
        grant_a = action_fingerprint(state.task_id, "multi_a", "delete_test_record", arguments)
        state.granted_approvals = [grant_a]
        manager = _InvocationManager([blocked_a, blocked_b])
        with mock.patch.object(workflow_engine, "_event"):
            workflow_engine._record_pending_mcp_approval(state, step, manager)

        pending = state.generation["pending_approval"]
        self.assertEqual(pending["server_id"], "multi_b")
        self.assertEqual(pending["scope"], action_fingerprint(state.task_id, "multi_b", "delete_test_record", arguments))
        self.assertNotEqual(pending["scope"], grant_a)


class _InvocationManager:
    def __init__(self, invocations: List[Dict[str, Any]]) -> None:
        self._invocations = invocations

    def invocations(self) -> List[Dict[str, Any]]:
        return self._invocations


async def _mcp_connect_all(manager: MCPManager) -> Dict[str, bool]:
    from crane.mcp_runtime import connect_all
    return await connect_all(manager)


async def _mcp_shutdown_all(manager: MCPManager) -> None:
    from crane.mcp_runtime import shutdown_all
    await shutdown_all(manager)


if __name__ == "__main__":
    unittest.main()
