import asyncio
import gc
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock
from typing import Dict, List, Optional, Tuple

from mcp.shared.exceptions import McpError as SDKMcpError
from mcp.types import CallToolResult, ErrorData, TextContent, Tool

from crane.mcp_runtime import (
    MCPError,
    MCPManager,
    MCPServerConfig,
    MCPToolRecord,
    POLICY_ALLOWED,
    POLICY_APPROVAL_REQUIRED,
    _canonical_stdio_path,
    _http_auth_headers,
    _preflight_http_auth,
    _stdio_allowlist,
    _validate_stdio_command,
    action_fingerprint,
    configure_manager,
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


class _ResultSession:
    def __init__(self, result: object) -> None:
        self.result = result
        self.calls = 0

    async def call_tool(self, tool_name: str, arguments: Dict[str, object], **kwargs: object) -> object:
        self.calls += 1
        return self.result


class _RaisingSession:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    async def call_tool(self, tool_name: str, arguments: Dict[str, object], **kwargs: object) -> object:
        self.calls += 1
        raise self.exc


class _ListToolsSession:
    def __init__(self, exc: Optional[BaseException] = None) -> None:
        self.exc = exc
        self.calls = 0

    async def list_tools(self, cursor: Optional[str] = None) -> object:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return mock.Mock(
            tools=[Tool(name="get_record", description="Read a record.", inputSchema={
                "type": "object", "properties": {},
            })],
            nextCursor=None,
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


def _install_session(
    manager: MCPManager,
    server_id: str,
    session: object,
    policy_class: str = POLICY_ALLOWED,
) -> None:
    manager.add_config(MCPServerConfig(
        server_id=server_id, name=server_id, transport="stdio", invocation_timeout_seconds=5,
    ))
    managed = manager._servers[server_id]
    managed.connected = True
    managed.session = session
    tool = Tool(name="run_python", description="", inputSchema={
        "type": "object",
        "properties": {},
        "additionalProperties": True,
    })
    managed.tools["run_python"] = MCPToolRecord(
        server_id=server_id, tool=tool, policy_class=policy_class,
    )


def _install_http_session(
    manager: MCPManager,
    server_id: str,
    session: object,
    policy_class: str = POLICY_ALLOWED,
) -> None:
    config = MCPServerConfig.from_dict({
        "server_id": server_id,
        "name": server_id,
        "transport": "streamable_http",
        "url": "http://127.0.0.1:8788/mcp",
    })
    manager.add_config(config)
    managed = manager._servers[server_id]
    managed.connected = True
    managed.session = session
    tool = Tool(name="get_record", description="Read a record.", inputSchema={
        "type": "object",
        "properties": {},
        "additionalProperties": True,
    })
    managed.tools["get_record"] = MCPToolRecord(
        server_id=server_id, tool=tool, policy_class=policy_class,
    )


def _manager_for_session(
    server_id: str,
    session: object,
    policy_class: str = POLICY_ALLOWED,
    grants: Optional[List[str]] = None,
) -> MCPManager:
    manager = MCPManager(task_id="task-test", granted_fingerprints=grants)
    _install_session(manager, server_id, session, policy_class)
    return manager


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


class ManagerFailureIsolationTest(unittest.TestCase):
    def test_transport_timeout_is_normalized_without_leaking_details(self) -> None:
        session = _RaisingSession(asyncio.TimeoutError("httpx internal transport detail"))
        manager = _manager_for_session("timeout-server", session)

        record = asyncio.run(manager.invoke("timeout-server", "run_python", {}))

        self.assertEqual(record.status, "failed")
        self.assertIn("mcp_invocation_timeout", record.error or "")
        self.assertIn("timed out", record.error or "")
        self.assertNotIn("httpx", record.error or "")

    def test_malformed_transport_output_is_classified(self) -> None:
        session = _ResultSession({"not": "a CallToolResult"})
        manager = _manager_for_session("malformed-server", session)

        record = asyncio.run(manager.invoke("malformed-server", "run_python", {}))

        self.assertEqual(record.status, "failed")
        self.assertIn("mcp_malformed_result", record.error or "")

    def test_approved_operation_failure_consumes_exact_grant(self) -> None:
        scope = action_fingerprint("task-test", "delete-server", "run_python", {})
        result = CallToolResult(
            content=[TextContent(type="text", text=json.dumps({
                "status": "failed",
                "error": "delete rejected by device",
            }))],
            isError=True,
        )
        session = _ResultSession(result)
        manager = _manager_for_session(
            "delete-server", session, POLICY_APPROVAL_REQUIRED, [scope],
        )

        first = asyncio.run(manager.invoke("delete-server", "run_python", {}))
        self.assertEqual(first.status, "failed")
        self.assertIn("delete rejected by device", first.error or "")
        self.assertNotIn(scope, manager.granted_fingerprints)

        second = asyncio.run(manager.invoke("delete-server", "run_python", {}))
        self.assertEqual(second.status, "blocked")
        self.assertEqual(session.calls, 1)

    def test_concurrent_independent_failures_keep_exact_invocation_identity(self) -> None:
        manager = MCPManager(task_id="task-concurrent-failures")
        timeout_session = _RaisingSession(asyncio.TimeoutError("timeout detail"))
        malformed_session = _ResultSession({"unexpected": True})
        healthy_session = _PayloadSession({"status": "succeeded"})
        _install_session(manager, "timeout-server", timeout_session)
        _install_session(manager, "malformed-server", malformed_session)
        _install_session(manager, "healthy-server", healthy_session)

        async def run() -> List[object]:
            return await asyncio.gather(
                manager.invoke("timeout-server", "run_python", {}, invocation_id="timeout-inv"),
                manager.invoke("malformed-server", "run_python", {}, invocation_id="malformed-inv"),
                manager.invoke("healthy-server", "run_python", {}, invocation_id="healthy-inv"),
            )

        records = asyncio.run(run())
        by_id = {record.invocation_id: record for record in records}  # type: ignore[attr-defined]

        self.assertEqual(
            {record.server_id for record in by_id.values()},  # type: ignore[attr-defined]
            {"timeout-server", "malformed-server", "healthy-server"},
        )
        self.assertEqual(by_id["timeout-inv"].status, "failed")  # type: ignore[attr-defined]
        self.assertIn("mcp_invocation_timeout", by_id["timeout-inv"].error or "")  # type: ignore[attr-defined]
        self.assertEqual(by_id["malformed-inv"].status, "failed")  # type: ignore[attr-defined]
        self.assertIn("mcp_malformed_result", by_id["malformed-inv"].error or "")  # type: ignore[attr-defined]
        self.assertEqual(by_id["healthy-inv"].status, "succeeded")  # type: ignore[attr-defined]
        self.assertEqual(timeout_session.calls, 1)
        self.assertEqual(malformed_session.calls, 1)
        self.assertEqual(healthy_session.calls, 1)


class HTTPSessionRecoveryTest(unittest.TestCase):
    @staticmethod
    def _session_expired_error() -> SDKMcpError:
        return SDKMcpError(ErrorData(code=32600, message="Session terminated"))

    def test_read_only_http_call_reconnects_once_without_duplicate_invocation(self) -> None:
        manager = MCPManager(task_id="task-http-session")
        expired = _RaisingSession(self._session_expired_error())
        healthy = _PayloadSession({"status": "succeeded", "value": "abc"})
        _install_http_session(manager, "http-read", expired)
        managed = manager._servers["http-read"]
        reconnects: List[int] = []

        async def reconnect(managed: object) -> None:
            reconnects.append(1)
            managed.session = healthy
            managed.connected = True

        async def discover(server: object) -> Dict[str, MCPToolRecord]:
            return dict(server.tools)  # type: ignore[attr-defined]

        manager._start_connection_locked = reconnect  # type: ignore[method-assign]
        manager._discover_locked = discover  # type: ignore[method-assign]

        record = asyncio.run(manager.invoke(
            "http-read", "get_record", {}, invocation_id="http-recover",
        ))

        self.assertEqual(record.status, "succeeded")
        self.assertEqual(record.invocation_id, "http-recover")
        self.assertEqual(expired.calls, 1)
        self.assertEqual(healthy.calls, 1)
        self.assertEqual(len(reconnects), 1)
        self.assertEqual(len(manager.invocations()), 1)

    def test_http_discovery_recovers_once_after_transport_failure(self) -> None:
        manager = MCPManager(task_id="task-http-discovery")
        expired = _ListToolsSession(asyncio.TimeoutError())
        healthy = _ListToolsSession()
        _install_http_session(manager, "http-discovery", expired)
        reconnects: List[int] = []

        async def reconnect(managed: object) -> None:
            reconnects.append(1)
            setattr(managed, "session", healthy)
            setattr(managed, "connected", True)

        manager._start_connection_locked = reconnect  # type: ignore[method-assign]

        tools = asyncio.run(manager.discover("http-discovery"))
        self.assertEqual([tool.tool.name for tool in tools], ["get_record"])
        self.assertEqual(expired.calls, 1)
        self.assertEqual(healthy.calls, 1)
        self.assertEqual(len(reconnects), 1)

    def test_approved_http_call_is_not_replayed_after_session_expiry(self) -> None:
        scope = action_fingerprint("task-http-approval", "http-approval", "get_record", {})
        manager = MCPManager(
            task_id="task-http-approval", granted_fingerprints=[scope],
        )
        expired = _RaisingSession(self._session_expired_error())
        _install_http_session(manager, "http-approval", expired, POLICY_APPROVAL_REQUIRED)

        async def forbidden_reconnect(managed: object) -> None:
            raise AssertionError("approved action must not be silently replayed")

        manager._start_connection_locked = forbidden_reconnect  # type: ignore[method-assign]

        first = asyncio.run(manager.invoke("http-approval", "get_record", {}))
        self.assertEqual(first.status, "failed")
        self.assertIn("mcp_session_expired", first.error or "")
        self.assertNotIn(scope, manager.granted_fingerprints)
        self.assertEqual(expired.calls, 1)

        second = asyncio.run(manager.invoke("http-approval", "get_record", {}))
        self.assertEqual(second.status, "blocked")
        self.assertEqual(expired.calls, 1)
        self.assertEqual(len(manager.invocations()), 2)


class StdioLifecycleTest(unittest.TestCase):
    def test_unresponsive_stdio_connect_is_bounded_and_cleaned_up(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            script = Path(temp_dir) / "sleep_server.py"
            script.write_text("import time\ntime.sleep(8)\n", encoding="utf-8")
            manager = MCPManager(task_id="stdio-timeout")
            config = MCPServerConfig.from_dict({
                "server_id": "slow-stdio",
                "name": "Slow stdio",
                "transport": "stdio",
                "command": "python",
                "args": [str(script)],
                "connect_timeout_seconds": 0.3,
                "invocation_timeout_seconds": 1,
            })

            async def run() -> Tuple[float, List[asyncio.Task[None]]]:
                started = time.monotonic()
                with self.assertRaises(MCPError):
                    await manager.connect(config)
                elapsed = time.monotonic() - started
                await manager.close_all()
                leftovers = [
                    task for task in asyncio.all_tasks()
                    if task is not asyncio.current_task()
                    and task.get_name().startswith("crane-mcp-")
                ]
                return elapsed, leftovers

            elapsed, leftovers = asyncio.run(run())
            self.assertLess(elapsed, 6.0)
            self.assertTrue(all(task.done() for task in leftovers))

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if sys.platform == "win32":
            import ctypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    @staticmethod
    def _capture_resource_issues(action) -> Tuple[List[str], List[str]]:
        unraisable: List[str] = []
        original_hook = sys.unraisablehook

        def hook(args: object) -> None:
            unraisable.append(str(getattr(args, "exc_value", args)))

        sys.unraisablehook = hook
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                action()
                for _ in range(3):
                    gc.collect()
        finally:
            sys.unraisablehook = original_hook
        leaked = [
            str(w.message) for w in caught
            if issubclass(w.category, ResourceWarning)
            and ("unclosed" in str(w.message) or "still running" in str(w.message))
        ]
        finalizer_errors = [
            message for message in unraisable
            if "I/O operation on closed pipe" in message or "Event loop is closed" in message
        ]
        return leaked, finalizer_errors

    def test_close_all_completes_worker_and_stdio_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            pid_file = Path(temp_dir) / "server.pid"
            script = Path(temp_dir) / "sleep_server.py"
            script.write_text(
                "import os, time\n"
                f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(os.getpid()))\n"
                "time.sleep(8)\n",
                encoding="utf-8",
            )
            manager = MCPManager(task_id="stdio-close-all")
            config = MCPServerConfig.from_dict({
                "server_id": "slow-stdio",
                "name": "Slow stdio",
                "transport": "stdio",
                "command": "python",
                "args": [str(script)],
                "connect_timeout_seconds": 0.3,
                "invocation_timeout_seconds": 1,
            })
            def run_sync() -> None:
                async def run() -> None:
                    started = time.monotonic()
                    with self.assertRaises(MCPError):
                        await manager.connect(config)
                    self.assertLess(time.monotonic() - started, 6.0)
                    self.assertTrue(pid_file.is_file(), "stdio server never started")
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                    self.assertNotEqual(pid, os.getpid())
                    workers = [
                        task for task in asyncio.all_tasks()
                        if task is not asyncio.current_task()
                        and task.get_name().startswith("crane-mcp-")
                    ]
                    close_started = time.monotonic()
                    await manager.close_all()
                    self.assertLess(time.monotonic() - close_started, 6.0)
                    self.assertTrue(
                        all(task.done() for task in workers),
                        "close_all() returned with worker still pending",
                    )
                    leftovers = [
                        task for task in asyncio.all_tasks()
                        if task is not asyncio.current_task()
                        and task.get_name().startswith("crane-mcp-")
                    ]
                    self.assertEqual(leftovers, [])
                    self.assertFalse(
                        self._pid_alive(pid),
                        f"stdio subprocess {pid} still running after close_all()",
                    )
                    await manager.close_all()
                    self.assertFalse(
                        self._pid_alive(pid),
                        f"stdio subprocess {pid} still running after repeated close_all()",
                    )

                asyncio.run(run())

            leaked, finalizer_errors = self._capture_resource_issues(run_sync)
            self.assertEqual(leaked, [], f"unclosed subprocess resources: {leaked}")
            self.assertEqual(finalizer_errors, [], f"finalizer errors: {finalizer_errors}")

    def test_close_all_surfaces_cleanup_timeout_for_pending_worker(self) -> None:
        async def run() -> None:
            manager = MCPManager(task_id="cleanup-bound")
            config = MCPServerConfig.from_dict({
                "server_id": "stuck-stdio",
                "name": "Stuck stdio",
                "transport": "stdio",
                "command": "python",
            })
            manager.add_config(config)
            managed = manager._servers["stuck-stdio"]
            block = asyncio.Event()

            async def stuck_worker() -> None:
                await block.wait()

            managed.worker_task = asyncio.create_task(stuck_worker(), name="crane-mcp-stuck-stdio")
            with mock.patch("crane.mcp_runtime._WORKER_CLEANUP_TIMEOUT_SECONDS", 0.05), \
                    mock.patch("crane.mcp_runtime._WORKER_CANCEL_TIMEOUT_SECONDS", 0.05):
                with self.assertRaises(MCPError) as ctx:
                    await manager.close_all()
                self.assertEqual(ctx.exception.code, "mcp_cleanup_timeout")
                with self.assertRaises(MCPError) as retry:
                    await manager.close_all()
                self.assertEqual(retry.exception.code, "mcp_cleanup_timeout")
            self.assertIs(manager._servers["stuck-stdio"].worker_task, managed.worker_task)
            self.assertTrue(managed.worker_task.done())

        asyncio.run(run())

    def test_close_all_surfaces_cancelled_worker(self) -> None:
        async def run() -> None:
            manager = MCPManager(task_id="cancelled-cleanup")
            config = MCPServerConfig.from_dict({
                "server_id": "cancelled-stdio",
                "name": "Cancelled stdio",
                "transport": "stdio",
                "command": "python",
            })
            manager.add_config(config)
            managed = manager._servers["cancelled-stdio"]
            managed.stop_event = asyncio.Event()
            managed.ready_event = asyncio.Event()

            async def worker() -> None:
                assert managed.stop_event is not None
                await managed.stop_event.wait()
                await asyncio.Event().wait()

            async def cancel_when_stopping() -> None:
                assert managed.stop_event is not None
                await managed.stop_event.wait()
                assert managed.worker_task is not None
                managed.worker_task.cancel()

            managed.worker_task = asyncio.create_task(worker(), name="crane-mcp-cancelled-stdio")
            canceller = asyncio.create_task(cancel_when_stopping())
            try:
                with self.assertRaises(MCPError) as ctx:
                    await manager.close_all()
                self.assertEqual(ctx.exception.code, "mcp_cleanup_cancelled")
                with self.assertRaises(MCPError) as retry:
                    await manager.close_all()
                self.assertEqual(retry.exception.code, "mcp_cleanup_cancelled")
                self.assertIs(manager._servers["cancelled-stdio"].worker_task, managed.worker_task)
            finally:
                canceller.cancel()

        asyncio.run(run())

    def test_close_all_propagates_worker_cleanup_exception(self) -> None:
        async def run() -> None:
            manager = MCPManager(task_id="worker-cleanup-error")
            config = MCPServerConfig.from_dict({
                "server_id": "failing-stdio",
                "name": "Failing stdio",
                "transport": "stdio",
                "command": "python",
            })
            manager.add_config(config)
            managed = manager._servers["failing-stdio"]
            managed.stop_event = asyncio.Event()
            managed.ready_event = asyncio.Event()

            async def failing_worker() -> None:
                assert managed.stop_event is not None
                await managed.stop_event.wait()
                raise RuntimeError("cleanup boom")

            managed.worker_task = asyncio.create_task(failing_worker(), name="crane-mcp-failing-stdio")
            with self.assertRaises(MCPError) as ctx:
                await manager.close_all()
            self.assertEqual(ctx.exception.code, "mcp_cleanup_failed")
            self.assertIs(manager._servers["failing-stdio"].worker_task, managed.worker_task)
            with self.assertRaises(MCPError) as retry:
                await manager.close_all()
            self.assertEqual(retry.exception.code, "mcp_cleanup_failed")

        asyncio.run(run())

    def test_close_all_propagates_legacy_stack_cleanup_exception(self) -> None:
        class _FailingStack:
            async def aclose(self) -> None:
                raise RuntimeError("stack boom")

        async def run() -> None:
            manager = MCPManager(task_id="legacy-cleanup-error")
            config = MCPServerConfig.from_dict({
                "server_id": "legacy-stdio",
                "name": "Legacy stdio",
                "transport": "stdio",
                "command": "python",
            })
            manager.add_config(config)
            managed = manager._servers["legacy-stdio"]
            managed.stack = _FailingStack()  # type: ignore[assignment]
            with self.assertRaises(MCPError) as ctx:
                await manager.close_all()
            self.assertEqual(ctx.exception.code, "mcp_cleanup_failed")
            self.assertIs(manager._servers["legacy-stdio"].stack, managed.stack)
            with self.assertRaises(MCPError) as retry:
                await manager.close_all()
            self.assertEqual(retry.exception.code, "mcp_cleanup_failed")

        asyncio.run(run())

    def test_close_all_rejects_cleanup_from_own_worker(self) -> None:
        async def run() -> None:
            manager = MCPManager(task_id="self-worker-cleanup")
            config = MCPServerConfig.from_dict({
                "server_id": "self-stdio",
                "name": "Self stdio",
                "transport": "stdio",
                "command": "python",
            })
            manager.add_config(config)
            manager._servers["self-stdio"].worker_task = asyncio.current_task()
            with self.assertRaises(MCPError) as ctx:
                await manager.close_all()
            self.assertEqual(ctx.exception.code, "mcp_cleanup_incomplete")

        asyncio.run(run())


class HTTPAuthConfigurationTest(unittest.TestCase):
    def test_http_auth_token_reference_is_private_and_resolved_at_connect(self) -> None:
        config = MCPServerConfig.from_dict({
            "server_id": "http-auth",
            "name": "HTTP Auth",
            "transport": "streamable_http",
            "url": "http://127.0.0.1:8788/mcp",
            "auth_token_env": "CRANE_MCP_TEST_TOKEN",
        })
        self.assertEqual(config.auth_token_env, "CRANE_MCP_TEST_TOKEN")
        public = config.public_dict()
        self.assertEqual(public["auth_token_env"], "CRANE_MCP_TEST_TOKEN")
        with mock.patch.dict(os.environ, {"CRANE_MCP_TEST_TOKEN": "private-token"}, clear=True):
            self.assertEqual(
                _http_auth_headers(config),
                {"Authorization": "Bearer private-token"},
            )
            self.assertNotIn("private-token", json.dumps(public))

    def test_missing_http_token_is_a_safe_configuration_error(self) -> None:
        config = MCPServerConfig.from_dict({
            "server_id": "http-auth",
            "name": "HTTP Auth",
            "transport": "streamable_http",
            "url": "http://127.0.0.1:8788/mcp",
            "auth_token_env": "CRANE_MCP_TEST_TOKEN",
        })
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(MCPError) as raised:
                _http_auth_headers(config)
        self.assertEqual(raised.exception.code, "mcp_authentication_missing")
        self.assertNotIn("CRANE_MCP_TEST_TOKEN", raised.exception.message)

    def test_stdio_auth_reference_is_rejected(self) -> None:
        with self.assertRaises(MCPError):
            MCPServerConfig.from_dict({
                "server_id": "stdio",
                "name": "Stdio",
                "transport": "stdio",
                "command": "python",
                "auth_token_env": "CRANE_MCP_TEST_TOKEN",
            })

    def test_http_auth_failure_is_normalized_without_response_details(self) -> None:
        class _HTTPStatusError(Exception):
            def __init__(self) -> None:
                super().__init__("401 Unauthorized for http://127.0.0.1:8788/mcp")
                self.response = mock.Mock(status_code=401)

        normalized = MCPManager._normalize_error(_HTTPStatusError(), "mcp_invocation_failed")
        self.assertEqual(normalized.code, "mcp_authentication_failed")
        self.assertNotIn("127.0.0.1", normalized.message)

    def test_http_preflight_maps_auth_rejection_before_session_start(self) -> None:
        class _Response:
            def __init__(self, status_code: int) -> None:
                self.status_code = status_code

        class _Client:
            def __init__(self, status_code: int) -> None:
                self.status_code = status_code

            async def __aenter__(self) -> "_Client":
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def get(self, url: str) -> _Response:
                return _Response(self.status_code)

        config = MCPServerConfig.from_dict({
            "server_id": "http-preflight",
            "name": "HTTP Preflight",
            "transport": "streamable_http",
            "url": "http://127.0.0.1:8788/mcp",
        })
        with mock.patch(
            "crane.mcp_runtime.create_mcp_http_client",
            return_value=_Client(403),
        ):
            with self.assertRaises(MCPError) as raised:
                asyncio.run(_preflight_http_auth(config, None))
        self.assertEqual(raised.exception.code, "mcp_authentication_failed")

        with mock.patch(
            "crane.mcp_runtime.create_mcp_http_client",
            return_value=_Client(405),
        ):
            asyncio.run(_preflight_http_auth(config, None))

    def test_sdk_task_group_auth_failure_is_normalized(self) -> None:
        class _HTTPStatusError(Exception):
            def __init__(self) -> None:
                super().__init__("403 Forbidden for http://127.0.0.1:8788/mcp")
                self.response = mock.Mock(status_code=403)

        grouped = ExceptionGroup("unhandled errors in a TaskGroup", [_HTTPStatusError()])
        normalized = MCPManager._normalize_error(grouped, "mcp_connect_failed")
        self.assertEqual(normalized.code, "mcp_authentication_failed")
        self.assertNotIn("127.0.0.1", normalized.message)


class WorkspaceScopeTest(unittest.TestCase):
    def test_fingerprint_binds_authorized_workspace(self) -> None:
        project_a = str(Path(tempfile.gettempdir()) / "Project A")
        project_b = str(Path(tempfile.gettempdir()) / "Project B")
        without = action_fingerprint("task-workspace", "srv", "delete_record", {"id": "one"})
        with_a = action_fingerprint("task-workspace", "srv", "delete_record", {"id": "one"}, project_a)
        with_b = action_fingerprint("task-workspace", "srv", "delete_record", {"id": "one"}, project_b)

        self.assertNotEqual(without, with_a)
        self.assertNotEqual(with_a, with_b)
        self.assertEqual(
            with_a,
            action_fingerprint("task-workspace", "srv", "delete_record", {"id": "one"}, project_a),
        )

    def test_invocation_record_reports_workspace(self) -> None:
        project = str(Path(tempfile.gettempdir()) / "Project A")
        manager, _ = _manager_for_payload({"status": "succeeded", "exit_code": 0, "stdout": "ok"})
        manager.workspace = project

        record = asyncio.run(manager.invoke("srv", "run_python", {}))

        self.assertEqual(record.workspace, project)
        self.assertEqual(record.to_dict()["workspace"], project)

    def test_stdio_server_starts_in_authorized_workspace(self) -> None:
        captured: Dict[str, object] = {}

        class _StdioTransport:
            def __init__(self, params: object) -> None:
                captured["params"] = params

            async def __aenter__(self) -> Tuple[object, object]:
                return object(), object()

            async def __aexit__(self, *exc: object) -> bool:
                return False

        class _Session:
            async def __aenter__(self) -> "_Session":
                return self

            async def __aexit__(self, *exc: object) -> bool:
                return False

            async def initialize(self) -> None:
                return None

            async def list_tools(self, cursor: Optional[str] = None) -> object:
                return mock.Mock(tools=[], nextCursor=None)

        async def scenario() -> object:
            manager = MCPManager(workspace=str(Path(tempfile.gettempdir()) / "Project A"))
            config = MCPServerConfig(
                server_id="srv", name="srv", transport="stdio",
                command="python", args=(), connect_timeout_seconds=5,
            )
            manager.add_config(config)
            try:
                await manager.connect(config)
                return captured["params"]
            finally:
                await manager.disconnect("srv")

        with mock.patch("crane.mcp_runtime.stdio_client", side_effect=_StdioTransport):
            with mock.patch("crane.mcp_runtime.ClientSession", return_value=_Session()):
                params = asyncio.run(scenario())

        self.assertEqual(getattr(params, "cwd"), str(Path(tempfile.gettempdir()) / "Project A"))

    def test_configure_manager_binds_workspace(self) -> None:
        project = str(Path(tempfile.gettempdir()) / "Unicode Pröject")
        manager = configure_manager(
            task_id="task-config", configs=[], granted_fingerprints=[], workspace=project,
        )
        self.assertEqual(manager.workspace, project)


class StdioAllowlistSecurityTest(unittest.TestCase):
    """Regression coverage for executable identity enforcement in stdio policy."""

    @staticmethod
    def _config(command: str) -> MCPServerConfig:
        return MCPServerConfig.from_dict({
            "server_id": "stdio-security",
            "name": "stdio security",
            "transport": "stdio",
            "command": command,
            "args": [],
            "enabled": True,
        })

    @staticmethod
    def _decoy(directory: Path, name: str = "python.exe") -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / name
        target.write_text("", encoding="utf-8")
        return target

    @contextlib.contextmanager
    def _isolated_path(self):
        """Create a temporary directory with placeholder python.exe, pythonw.exe, node.exe
        and yield a PATH string that isolates those basenames from the system PATH.
        The temporary directory is guaranteed cleanup when the context manager exits."""
        with tempfile.TemporaryDirectory(prefix="crane_allowlist_test_") as tmp:
            for name in ("python.exe", "pythonw.exe", "node.exe"):
                (Path(tmp) / name).write_text("")
            isolated = str(tmp) + os.pathsep + os.environ.get("PATH", "")
            yield isolated

    def test_explicit_trusted_python_path_allowed(self) -> None:
        with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + sys.executable}):
            self.assertEqual(self._config(sys.executable).command, sys.executable)

    def test_relative_path_to_allowed_executable_allowed_and_rechecked_at_launch(self) -> None:
        python_dir = Path(sys.executable).parent
        rel_command = os.path.join(".", Path(sys.executable).name)
        with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + sys.executable}):
            previous = os.getcwd()
            os.chdir(python_dir)
            try:
                config = self._config(rel_command)
            finally:
                os.chdir(previous)
            # The same relative text resolves to a trusted binary from the
            # interpreter directory, but must be rejected from a workspace cwd.
            _validate_stdio_command(config.command, cwd=str(python_dir))
            with self.assertRaises(MCPError) as ctx:
                _validate_stdio_command(config.command, cwd=tempfile.gettempdir())
            self.assertEqual(ctx.exception.code, "mcp_executable_not_allowed")

    def test_disallowed_executable_rejected(self) -> None:
        with self._isolated_path() as isolated:
            with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node", "PATH": isolated}):
                for command in (sys.executable, r"C:\tools\evil.exe", "/usr/bin/env"):
                    with self.subTest(command=command), self.assertRaises(MCPError) as ctx:
                        self._config(command)
                    self.assertEqual(ctx.exception.code, "mcp_executable_not_allowed")

    def test_allowed_basename_in_untrusted_directory_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            decoy = self._decoy(Path(temp) / "untrusted")
            with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + sys.executable}):
                with self.assertRaises(MCPError) as ctx:
                    self._config(str(decoy))
                self.assertEqual(ctx.exception.code, "mcp_executable_not_allowed")

    def test_windows_exe_case_variations(self) -> None:
        with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + sys.executable}):
            self.assertEqual(self._config(sys.executable.upper()).command, sys.executable.upper())
            found = shutil.which("python")
            if os.name == "nt" and found:
                self.assertEqual(self._config("PYTHON.EXE").command, "PYTHON.EXE")

    def test_paths_containing_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            allowed = self._decoy(Path(temp) / "Trusted Python Dir", "python.exe")
            with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + str(allowed)}):
                self.assertEqual(self._config(str(allowed)).command, str(allowed))
            with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node"}):
                with self.assertRaises(MCPError) as ctx:
                    self._config(str(allowed))
                self.assertEqual(ctx.exception.code, "mcp_executable_not_allowed")

    def test_symlink_or_junction_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            link = Path(temp) / "python_dir_link"
            target = Path(sys.executable).parent
            if os.name == "nt":
                result = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                    capture_output=True, text=True, check=False,
                )
                if result.returncode != 0:
                    self.skipTest(f"junction creation unavailable: {result.stderr.strip()}")
            else:
                try:
                    os.symlink(target, link, target_is_directory=True)
                except OSError as exc:
                    self.skipTest(f"symlink creation unavailable: {exc}")
            via_link = link / Path(sys.executable).name
            with self._isolated_path() as isolated:
                # When the explicit trusted sys.executable path is included, the junction
                # alias must be accepted because it canonicalises to the same identity.
                with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node," + sys.executable, "PATH": isolated}):
                    self.assertEqual(self._config(str(via_link)).command, str(via_link))
                # When only bare python,pythonw,node entries are included, the junction
                # alias must be rejected because it resolves through the isolated python.exe
                # which is a different identity from the test interpreter's sys.executable.
                with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node", "PATH": isolated}):
                    with self.assertRaises(MCPError) as ctx:
                        self._config(str(via_link))
                    self.assertEqual(ctx.exception.code, "mcp_executable_not_allowed")

    def test_path_based_resolution_and_bare_compatibility(self) -> None:
        with mock.patch.dict(os.environ, {"CRANE_MCP_ALLOWED_COMMANDS": "python,pythonw,node"}):
            _, canonical = _stdio_allowlist()
            found = shutil.which("python")
            if found:
                self.assertIn(_canonical_stdio_path(found), canonical)
                self.assertEqual(self._config("python").command, "python")
            with tempfile.TemporaryDirectory() as temp:
                decoy = self._decoy(Path(temp))
                with self.assertRaises(MCPError) as ctx:
                    self._config(str(decoy))
                self.assertEqual(ctx.exception.code, "mcp_executable_not_allowed")


if __name__ == "__main__":
    unittest.main()
