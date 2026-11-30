import unittest
from unittest import mock

from crane.python_runtime import cli


class _Stream:
    def __init__(self) -> None:
        self.calls = []

    def reconfigure(self, **kwargs: object) -> None:
        self.calls.append(kwargs)


class Utf8StdioTest(unittest.TestCase):
    def test_protocol_stdio_is_reconfigured_to_utf8(self) -> None:
        stdin, stdout, stderr = _Stream(), _Stream(), _Stream()
        with mock.patch.object(cli.sys, "stdin", stdin):
            with mock.patch.object(cli.sys, "stdout", stdout):
                with mock.patch.object(cli.sys, "stderr", stderr):
                    cli._force_utf8_stdio()

        for stream in (stdin, stdout, stderr):
            self.assertEqual(stream.calls, [{"encoding": "utf-8"}])

    def test_streams_without_reconfigure_are_ignored(self) -> None:
        with mock.patch.object(cli.sys, "stdin", object()):
            with mock.patch.object(cli.sys, "stdout", object()):
                with mock.patch.object(cli.sys, "stderr", object()):
                    cli._force_utf8_stdio()


if __name__ == "__main__":
    unittest.main()
