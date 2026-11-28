import asyncio
import time
import unittest
from unittest import mock

from crane.python_runtime import workflow_engine
from crane.python_runtime.workflow_state import (
    MAX_WALL_CLOCK_MS,
    ExecutionStatus,
    WorkflowState,
    state_from_checkpoint,
)


class ApprovalBudgetTests(unittest.TestCase):
    def test_approval_wait_does_not_consume_active_budget(self) -> None:
        state = WorkflowState(
            task_id="task-budget",
            user_input="echo",
            submitted_at=time.time() - 200,
        )
        state.approval_wait_ms = 190_000

        elapsed = workflow_engine._elapsed_ms(state)

        self.assertLess(elapsed, MAX_WALL_CLOCK_MS)
        self.assertGreaterEqual(elapsed, 9_000)
        self.assertLess(elapsed, 11_000)

    def test_waiting_checkpoint_freezes_active_time(self) -> None:
        state = WorkflowState(
            task_id="task-pause",
            user_input="echo",
            submitted_at=time.time() - 50,
        )

        workflow_engine._mark_terminal(state, ExecutionStatus.WAITING_FOR_APPROVAL, "Waiting for approval")

        self.assertIsNotNone(state.paused_at)
        frozen = state.wall_clock_ms
        time.sleep(0.05)
        still_frozen = workflow_engine._elapsed_ms(state)
        self.assertLess(abs(still_frozen - frozen), 250)

    def test_resume_records_wait_and_keeps_execution_budget(self) -> None:
        now = time.time()
        state = WorkflowState(
            task_id="task-resume",
            user_input="echo",
            submitted_at=now - 40,
            execution_status=ExecutionStatus.WAITING_FOR_APPROVAL.value,
            granted_approvals=["generation:apply:task-resume:abc123"],
        )
        state.paused_at = now - 30
        checkpoint = state.to_dict()

        with mock.patch.object(workflow_engine, "provider_details", return_value={"name": "test"}), \
                mock.patch.object(workflow_engine, "_require_generation_workspace", return_value=True), \
                mock.patch.object(workflow_engine, "_event"), \
                mock.patch.object(workflow_engine, "_persist_task_state"):
            resumed_checkpoint = asyncio.run(workflow_engine.node_normalize(checkpoint))

        resumed = state_from_checkpoint(resumed_checkpoint)
        self.assertIsNone(resumed.paused_at)
        self.assertGreaterEqual(resumed.approval_wait_ms, 29_000)
        self.assertLessEqual(resumed.wall_clock_ms, 12_000)
        self.assertEqual(resumed.execution_status, ExecutionStatus.RUNNING.value)


if __name__ == "__main__":
    unittest.main()
