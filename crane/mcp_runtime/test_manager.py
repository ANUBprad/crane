import asyncio
import json
import unittest
from typing import Dict, List, Optional, Tuple

from mcp.types import CallToolResult, TextContent, Tool

from crane.mcp_runtime import (
    MCPManager,
    MCPServerConfig,
    MCPToolRecord,
    POLICY_ALLOWED,
    POLICY_APPROVAL_REQUIRED,
    action_fingerprint,
)


class _PayloadSession:
    def __init__(self, payload: Dict[str, object], is_error: bool = False) -> None:
        self.payload = payload
        self.is_error = is_error
        self.calls = 0

    async def call_tool(self, tool_name: str, arguments: Dict[str, object], **kwargs: object) -> CallToolResult:
        self.calls += 1
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(self.payload))],
            isError=self.is_error,
        )


def _manager_for_payload(
    payload: Dict[str, object],
    policy_class: str = POLICY_ALLOWED,
    grants: Optional[List[str]] = None,
) -> Tuple[MCPManager, _PayloadSession]:
    manager = MCPManager(task_id="task-test", granted_fingerprints=grants)
    manager.add_config(MCPServerConfig(
        server_id="srv", name="srv", transport="stdio", invocation_timeout_seconds=5,
    ))
    managed = manager._servers["srv"]
    managed.connected = True
    session = _PayloadSession(payload)
    managed.session = session
    tool = Tool(name="run_python", description="", inputSchema={
        "type": "object",
        "properties": {},
        "additionalProperties": True,
    })
    managed.tools["run_python"] = MCPToolRecord(
        server_id="srv", tool=tool, policy_class=policy_class,
    )
    return manager, session


class ManagerResultClassificationTest(unittest.TestCase):
    def test_embedded_timeout_is_failed_even_without_transport_error(self) -> None:
        manager, _ = _manager_for_payload({
            "status": "failed",
            "timed_out": True,
            "error": "run_python timed out after 1s",
            "stdout": "started\n",
            "stderr": "",
        })

        record = asyncio.run(manager.invoke("srv", "run_python", {}))

        self.assertEqual(record.status, "failed")
        self.assertIn("timed out", record.error or "")
        self.assertIn("started", record.result_text)

    def test_embedded_failure_status_is_failed(self) -> None:
        manager, _ = _manager_for_payload({
            "status": "failed",
            "exit_code": 3,
            "error": "run_python exited with status 3",
        })

        record = asyncio.run(manager.invoke("srv", "run_python", {}))

        self.assertEqual(record.status, "failed")
        self.assertIn("status 3", record.error or "")

    def test_successful_payload_remains_succeeded(self) -> None:
        manager, _ = _manager_for_payload({
            "status": "succeeded",
            "exit_code": 0,
            "stdout": "ok",
            "stderr": "",
        })

        record = asyncio.run(manager.invoke("srv", "run_python", {}))

        self.assertEqual(record.status, "succeeded")
        self.assertIsNone(record.error)

    def test_approval_grant_is_consumed_after_timed_out_attempt(self) -> None:
        scope = action_fingerprint("task-test", "srv", "run_python", {})
        manager, session = _manager_for_payload(
            {
                "status": "failed",
                "timed_out": True,
                "error": "run_python timed out after 1s",
            },
            policy_class=POLICY_APPROVAL_REQUIRED,
            grants=[scope],
        )

        first = asyncio.run(manager.invoke("srv", "run_python", {}))
        self.assertEqual(first.status, "failed")
        self.assertNotIn(scope, manager.granted_fingerprints)

        second = asyncio.run(manager.invoke("srv", "run_python", {}))
        self.assertEqual(second.status, "blocked")
        self.assertEqual(session.calls, 1)


if __name__ == "__main__":
    unittest.main()
