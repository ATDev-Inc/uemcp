"""Glue between MCP tools and the remote execution client.

Every tool builds a small Python snippet (the "body"). The bridge wraps that
body in a harness that runs inside Unreal, catches exceptions, and prints a
single sentinel-prefixed JSON line. The bridge then parses that line out of
the editor's log output so tools get structured data back, not log soup.
"""

from __future__ import annotations

import json
import secrets
import textwrap

from .remote_exec import (
    MODE_EXEC_FILE,
    CommandOutcomeUnknown,
    CommandResult,
    RemoteExecutionClient,
    RemoteExecutionConfig,
    RemoteExecutionError,
)

SENTINEL = "__UEMCP_RESULT__"

_HARNESS_HEADER = """\
import json as _json
import traceback as _tb
import unreal

def __uemcp_main():
"""

_HARNESS_FOOTER = """

try:
    _r = __uemcp_main()
    print("__UEMCP_RESULT__" + _json.dumps({"ok": True, "data": _r}, default=str))
except Exception as _e:
    print("__UEMCP_RESULT__" + _json.dumps({
        "ok": False,
        "error": "%s: %s" % (type(_e).__name__, _e),
        "traceback": _tb.format_exc(),
    }, default=str))
"""


class UnrealToolError(RuntimeError):
    """A tool failed inside the editor; the message carries the UE traceback."""


def new_marker() -> str:
    """A result marker nothing in the editor can know in advance.

    The marker tells the harness's own result line apart from everything else the
    editor prints. With a fixed marker, text that merely passes through the editor
    (an actor label, an asset name, a log line) could pose as a tool result.
    """
    return f"{SENTINEL}{secrets.token_hex(8)}__"


def wrap_body(body: str, marker: str = SENTINEL) -> str:
    """Wrap a flush-left snippet body into the in-editor harness."""
    indented = textwrap.indent(textwrap.dedent(body).strip("\n"), "    ")
    return _HARNESS_HEADER + indented + _HARNESS_FOOTER.replace(SENTINEL, marker)


def parse_result(result: CommandResult, marker: str = SENTINEL):
    """Pull the marker-prefixed JSON line out of a command result."""
    for entry in reversed(result.output):
        text = str(entry.get("output", ""))
        index = text.find(marker)
        if index < 0:
            continue
        try:
            payload = json.loads(text[index + len(marker):])
        except (ValueError, RecursionError) as exc:
            raise UnrealToolError(f"Unreal returned an unreadable result payload: {exc}") from exc
        if not isinstance(payload, dict):
            raise UnrealToolError("Unreal returned an unreadable result payload")
        if payload.get("ok"):
            return payload.get("data")
        error = payload.get("error", "Unknown error inside Unreal")
        traceback_text = payload.get("traceback", "")
        raise UnrealToolError(f"{error}\n{traceback_text}".rstrip())
    detail = result.output_text() or result.result or "(no output)"
    raise UnrealToolError(
        "Unreal did not return a result payload. Editor output was:\n" + detail
    )


class UnrealBridge:
    """Lazy, self-healing connection to the editor shared by all tools."""

    def __init__(self, config: RemoteExecutionConfig | None = None):
        self.config = config or RemoteExecutionConfig.from_env()
        self.client = RemoteExecutionClient(self.config)

    def ensure_connected(self) -> None:
        if not self.client.is_connected:
            self.client.connect()

    def run_raw(self, code: str, exec_mode: str = MODE_EXEC_FILE) -> CommandResult:
        """Run code in the editor, reconnecting once if the channel went stale.

        The command is sent a second time only when the first attempt cannot
        have run: the connection was already closed before the send, or the send
        itself failed. Once the command has been sent in full, a timeout, a broken
        reply or a dropped connection means the editor may have run it, so the
        error is raised instead. The retry goes to the same editor (or the same
        project after a restart), never to whichever editor answers first.
        """
        self.ensure_connected()
        previous = self.client.instance
        try:
            return self.client.run_command(code, exec_mode=exec_mode)
        except CommandOutcomeUnknown:
            # Drop the channel so a late reply cannot be read as the next result.
            self.client.close()
            raise
        except RemoteExecutionError:
            # The editor may have restarted since the last call; retry once.
            self.client.close()
            self.client.connect(same_as=previous)
            try:
                return self.client.run_command(code, exec_mode=exec_mode)
            except RemoteExecutionError:
                self.client.close()
                raise

    def run_json(self, body: str):
        """Run a snippet body inside the harness and return its structured result."""
        marker = new_marker()
        result = self.run_raw(wrap_body(body, marker))
        if not result.success and not result.output:
            raise UnrealToolError(
                "Unreal rejected the command: " + (result.result or "(no detail)")
            )
        return parse_result(result, marker)

    def close(self) -> None:
        self.client.close()
