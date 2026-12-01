import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from crane.mcp_runtime.builtin_server import (
    MAX_CODE_OUTPUT,
    _is_private_host,
    fetch_url,
    run_python,
)


class BuiltinServerTest(unittest.TestCase):
    def test_private_host_detection(self) -> None:
        self.assertTrue(_is_private_host("127.0.0.1"))
        self.assertTrue(_is_private_host("localhost"))
        self.assertTrue(_is_private_host("10.0.0.1"))

    def test_fetch_url_rejects_private_host(self) -> None:
        result = json.loads(fetch_url("http://127.0.0.1/test"))
        self.assertIn("error", result)

    def test_run_python_executes_code(self) -> None:
        result = json.loads(run_python("print('ok')", timeout_seconds=10))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("ok", result["stdout"])
        self.assertFalse(result["timed_out"])

    def test_run_python_preserves_toolchain_home_locations(self) -> None:
        # Language toolchains such as Go resolve their build cache and module
        # state from these locations. They are paths, not credentials, and the
        # validation runner already passes them through.
        with mock.patch.dict(os.environ, {
            "LOCALAPPDATA": r"C:\Users\tester\AppData\Local",
            "USERPROFILE": r"C:\Users\tester",
        }):
            result = json.loads(run_python(
                "import os\n"
                "print(os.environ.get('LOCALAPPDATA'))\n"
                "print(os.environ.get('USERPROFILE'))",
                timeout_seconds=10,
            ))
        self.assertEqual(result["status"], "succeeded")
        self.assertIn(r"C:\Users\tester\AppData\Local", result["stdout"])
        self.assertIn(r"C:\Users\tester", result["stdout"])

    def test_run_python_non_zero_exit_is_failure(self) -> None:
        result = json.loads(run_python("import sys\nprint('before-exit')\nsys.exit(3)", timeout_seconds=10))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 3)
        self.assertIn("before-exit", result["stdout"])
        self.assertFalse(result["timed_out"])
        self.assertIn("status 3", result["error"])

    def test_run_python_timeout_is_failure_with_partial_output(self) -> None:
        result = json.loads(run_python(
            "import time\nprint('started', flush=True)\ntime.sleep(5)\nprint('late')",
            timeout_seconds=1,
        ))
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])
        self.assertIn("started", result["stdout"])
        self.assertNotIn("late", result["stdout"])
        self.assertIn("timed out after 1s", result["error"])
        self.assertLess(result["duration_ms"], 5000)

    def test_run_python_timeout_terminates_child_tree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crane-orphan-test-") as td:
            marker = Path(td) / "orphan.txt"
            child_code = (
                "import time, pathlib, sys; "
                "time.sleep(3); "
                "pathlib.Path(sys.argv[1]).write_text('orphan', encoding='utf-8')"
            )
            parent_code = (
                "import subprocess, sys, time\n"
                f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}, {str(marker)!r}])\n"
                "print(child.pid, flush=True)\n"
                "time.sleep(10)\n"
            )
            result = json.loads(run_python(parent_code, timeout_seconds=1))
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["timed_out"])
            # The child would write this marker three seconds after the parent
            # was killed if it survived as an orphan.
            time.sleep(4)
            self.assertFalse(marker.exists(), "timed-out child process survived")

    def test_run_python_output_is_bounded(self) -> None:
        result = json.loads(run_python(
            "import sys\nprint('x' * 100000)\nsys.stderr.write('y' * 100000)",
            timeout_seconds=10,
        ))
        self.assertEqual(result["status"], "succeeded")
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["stdout"]), MAX_CODE_OUTPUT)
        self.assertLessEqual(len(result["stderr"]), MAX_CODE_OUTPUT)

    def test_run_python_empty_code_is_failure(self) -> None:
        result = json.loads(run_python("   ", timeout_seconds=10))
        self.assertEqual(result["status"], "failed")
        self.assertIn("code must not be empty", result["error"])


if __name__ == "__main__":
    unittest.main()
