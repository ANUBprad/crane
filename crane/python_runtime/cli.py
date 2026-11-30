"""CRANE Python agent runtime CLI entry point.

Stdout is reserved for versioned protocol messages in child-process mode.
Diagnostics always go to stderr.
"""
import json
import logging
import sys

from crane.python_runtime.mcp_protocol import MCPProtocolRuntime
from crane.python_runtime.protocol_runtime import ProtocolRuntime
from crane.python_runtime.provider import collect_diagnostics
from crane.python_runtime.runtime import Runtime, build_health_response


def _force_utf8_stdio() -> None:
    """Use UTF-8 for the versioned NDJSON protocol on Windows pipe stdio."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")


def main() -> None:
    """CLI entry point for the CRANE Python agent runtime."""
    _force_utf8_stdio()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    runtime = Runtime()

    if len(sys.argv) > 1 and sys.argv[1] == "--health":
        print(build_health_response(runtime.version, runtime.python_version))
        return

    if len(sys.argv) > 1 and sys.argv[1] == "--doctor":
        print(json.dumps(collect_diagnostics(), ensure_ascii=False))
        return

    if len(sys.argv) > 1 and sys.argv[1] == "--protocol":
        raise SystemExit(ProtocolRuntime().run())

    if len(sys.argv) > 1 and sys.argv[1] == "--mcp-protocol":
        raise SystemExit(MCPProtocolRuntime().run())

    raise SystemExit(ProtocolRuntime().run())


if __name__ == "__main__":
    main()
