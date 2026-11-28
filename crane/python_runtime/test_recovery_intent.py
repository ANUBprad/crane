import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from crane.python_runtime import protocol, workflow_engine
from crane.python_runtime.workflow_state import state_from_checkpoint


class _RecordingManager:
    def __init__(self, behavior=None):
        self.behavior = behavior
        self.calls = []

    async def invoke(self, server_id, tool_name, arguments, invocation_id=None):
        self.calls.append((server_id, tool_name, arguments, invocation_id))
        if self.behavior is not None:
            return self.behavior(invocation_id)
        return SimpleNamespace(
            invocation_id=invocation_id,
            result_text="web result marker",
            structured_result=None,
            error=None,
            status="succeeded",
        )


class RecoveryIntentTests(unittest.IsolatedAsyncioTestCase):
    def _state_and_step(self):
        state = workflow_engine.WorkflowState(
            task_id="recovery-intent-task",
            user_input="Search official documentation about Python",
        )
        step = workflow_engine.PlanStep(
            step_id="search_docs",
            description="Search documentation",
            expected_outcome="A useful result",
            required_tools=["web_search"],
        )
        tool = {
            "name": "web_search",
            "server_id": "builtin",
            "policy_class": "allowed",
        }
        return state, step, tool

    def test_pending_operation_survives_checkpoint_round_trip(self):
        state, _, _ = self._state_and_step()
        operation = workflow_engine._begin_pending_operation(
            state, "mcp_tool", "search_docs",
            action_digest="abc123", scope="scope-1",
            invocation_id="inv-1", server_id="builtin", tool_name="web_search",
        )

        restored = state_from_checkpoint(state.to_dict())

        self.assertIsNotNone(restored.pending_operation)
        self.assertEqual(restored.pending_operation.operation_id, operation.operation_id)
        self.assertEqual(restored.pending_operation.invocation_id, "inv-1")
        self.assertEqual(restored.pending_operation.action_digest, "abc123")

    async def test_tool_invocation_uses_durable_operation_id(self):
        state, step, tool = self._state_and_step()
        observed = {}

        def checkpoint(state_value):
            observed["operation"] = (
                state_value.pending_operation.to_dict()
                if state_value.pending_operation is not None else None
            )

        manager = _RecordingManager()
        with mock.patch.object(workflow_engine, "_persist_task_state", side_effect=checkpoint), \
                mock.patch.object(protocol, "write_stdout"):
            output = await workflow_engine._execute_tool_direct(state, step, manager, tool)

        self.assertEqual(output["status"], "succeeded")
        self.assertIsNotNone(observed["operation"])
        self.assertEqual(observed["operation"]["kind"], "mcp_tool")
        self.assertEqual(manager.calls[0][3], observed["operation"]["invocation_id"])
        self.assertIsNone(state.pending_operation)

    async def test_tool_timeout_records_uncertain_operation_evidence(self):
        state, step, tool = self._state_and_step()
        manager = _RecordingManager()

        async def timeout(*args, **kwargs):
            raise asyncio.TimeoutError

        manager.invoke = timeout
        with mock.patch.object(workflow_engine, "_persist_task_state"), \
                mock.patch.object(protocol, "write_stdout") as write:
            output = await workflow_engine._execute_tool_direct(state, step, manager, tool)

        events = [call.args[0] for call in write.call_args_list if call.args and isinstance(call.args[0], dict)]
        completed = [event for event in events if event.get("event_type") == "operation_completed"]
        self.assertEqual(output["status"], "failed")
        self.assertTrue(completed)
        self.assertEqual(completed[-1]["payload"]["status"], "uncertain")
        self.assertIsNone(state.pending_operation)

    async def test_successful_invocation_evidence_can_reconstruct_checkpoint_state(self):
        state, step, tool = self._state_and_step()
        manager = _RecordingManager()
        with mock.patch.object(workflow_engine, "_persist_task_state"), \
                mock.patch.object(protocol, "write_stdout") as write:
            await workflow_engine._execute_tool_direct(state, step, manager, tool)

        events = [call.args[0] for call in write.call_args_list if call.args and isinstance(call.args[0], dict)]
        completed = [event for event in events if event.get("event_type") == "operation_completed"]
        self.assertTrue(completed)
        payload = completed[-1]["payload"]
        self.assertEqual(payload["status"], "succeeded")
        self.assertEqual(payload["invocation_id"], manager.calls[0][3])
        self.assertEqual(payload["tool_call"]["invocation_id"], manager.calls[0][3])
        self.assertEqual(payload["last_action_output"]["status"], "succeeded")


if __name__ == "__main__":
    unittest.main()
