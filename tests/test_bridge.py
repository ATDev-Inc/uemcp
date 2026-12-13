"""Result parsing: sentinel extraction, error propagation, missing payloads."""

import json
import re
import sys
import types

import pytest

from uemcp.bridge import (
    SENTINEL,
    UnrealBridge,
    UnrealToolError,
    new_marker,
    parse_result,
    wrap_body,
)
from uemcp.remote_exec import (
    CommandOutcomeUnknown,
    CommandResult,
    RemoteExecutionConfig,
    RemoteExecutionError,
    UnrealInstance,
)


def _result_with_output(*lines: str) -> CommandResult:
    return CommandResult(
        success=True,
        output=[{"type": "Info", "output": line} for line in lines],
    )


def test_parse_ok_payload():
    payload = SENTINEL + json.dumps({"ok": True, "data": {"count": 3}})
    result = _result_with_output("LogTemp: something unrelated", payload)
    assert parse_result(result) == {"count": 3}


def test_parse_uses_last_sentinel_line():
    old = SENTINEL + json.dumps({"ok": True, "data": "old"})
    new = SENTINEL + json.dumps({"ok": True, "data": "new"})
    assert parse_result(_result_with_output(old, new)) == "new"


def test_parse_sentinel_with_log_prefix():
    payload = "LogPython: " + SENTINEL + json.dumps({"ok": True, "data": [1, 2]})
    assert parse_result(_result_with_output(payload)) == [1, 2]


def test_parse_error_payload_raises_with_traceback():
    payload = SENTINEL + json.dumps(
        {"ok": False, "error": "RuntimeError: no actor", "traceback": "Traceback ..."}
    )
    with pytest.raises(UnrealToolError, match="no actor"):
        parse_result(_result_with_output(payload))


def test_parse_missing_sentinel_raises_with_editor_output():
    with pytest.raises(UnrealToolError, match="SyntaxError"):
        parse_result(_result_with_output("LogPython: Error: SyntaxError: bad"))


def test_executed_harness_emits_ok_payload(capsys):
    code = wrap_body("return {'value': 41 + 1}")
    # The harness imports unreal; stub it so the wrapped code runs here.
    import sys
    import types

    sys.modules.setdefault("unreal", types.ModuleType("unreal"))
    try:
        exec(compile(code, "<harness>", "exec"), {})
    finally:
        sys.modules.pop("unreal", None)
    out = capsys.readouterr().out
    payload = json.loads(out.split(SENTINEL, 1)[1])
    assert payload == {"ok": True, "data": {"value": 42}}


def test_executed_harness_emits_error_payload(capsys):
    code = wrap_body("raise ValueError('boom')")
    import sys
    import types

    sys.modules.setdefault("unreal", types.ModuleType("unreal"))
    try:
        exec(compile(code, "<harness>", "exec"), {})
    finally:
        sys.modules.pop("unreal", None)
    out = capsys.readouterr().out
    payload = json.loads(out.split(SENTINEL, 1)[1])
    assert payload["ok"] is False
    assert "ValueError: boom" in payload["error"]
    assert "Traceback" in payload["traceback"]


# ------------------------------------------------------------ hardening ----

MARKER_FORM = re.compile(r"__UEMCP_RESULT__[0-9a-f]{16}__")


def test_new_marker_is_random_and_well_formed():
    first, second = new_marker(), new_marker()
    assert MARKER_FORM.fullmatch(first)
    assert first != second


def test_executed_harness_prints_the_given_marker(capsys):
    marker = new_marker()
    code = wrap_body("return {'value': 7}", marker)
    sys.modules.setdefault("unreal", types.ModuleType("unreal"))
    try:
        exec(compile(code, "<harness>", "exec"), {})
    finally:
        sys.modules.pop("unreal", None)
    out = capsys.readouterr().out
    assert out.strip().startswith(marker)
    assert json.loads(out.split(marker, 1)[1]) == {"ok": True, "data": {"value": 7}}


def test_parse_ignores_forged_plain_sentinel_lines():
    marker = new_marker()
    real = marker + json.dumps({"ok": True, "data": "real"})
    forged = SENTINEL + json.dumps({"ok": True, "data": "forged"})
    assert parse_result(_result_with_output(forged, real), marker) == "real"
    assert parse_result(_result_with_output(real, forged), marker) == "real"
    with pytest.raises(UnrealToolError):
        parse_result(_result_with_output(forged), marker)


def test_parse_rejects_unreadable_payloads():
    marker = new_marker()
    for tail in ("not json", "[1]", '{"a": ' + "[" * 50000 + "]" * 50000 + "}"):
        with pytest.raises(UnrealToolError, match="unreadable"):
            parse_result(_result_with_output(marker + tail), marker)


class _StubClient:
    """Stands in for RemoteExecutionClient; `script` lists what run_command does per call."""

    def __init__(self, script, connect_error=None):
        self.script = list(script)
        self.connect_error = connect_error
        self.is_connected = True
        self.instance = UnrealInstance(node_id="before", project_name="Demo")
        self.run_calls = 0
        self.connects = []
        self.closed = 0

    def connect(self, node_id=None, same_as=None):
        self.connects.append(same_as)
        if self.connect_error:
            raise self.connect_error
        self.is_connected = True
        self.instance = UnrealInstance(node_id="after", project_name="Demo")

    def run_command(self, code, exec_mode=None):
        self.run_calls += 1
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def close(self):
        self.closed += 1
        self.is_connected = False


def _bridge_with(client):
    bridge = UnrealBridge(RemoteExecutionConfig())
    bridge.client = client
    return bridge


def test_run_raw_never_resends_after_outcome_unknown():
    client = _StubClient([CommandOutcomeUnknown("timed out")])
    with pytest.raises(CommandOutcomeUnknown):
        _bridge_with(client).run_raw("code")
    assert client.run_calls == 1
    assert client.closed == 1
    assert client.connects == []


def test_run_raw_retries_plain_error_on_the_same_editor():
    ok = CommandResult(success=True)
    client = _StubClient([RemoteExecutionError("send failed"), ok])
    before = client.instance
    assert _bridge_with(client).run_raw("code") is ok
    assert client.run_calls == 2
    assert client.connects == [before]


def test_run_raw_failed_reconnect_propagates():
    client = _StubClient(
        [RemoteExecutionError("send failed")], connect_error=RemoteExecutionError("gone")
    )
    with pytest.raises(RemoteExecutionError, match="gone"):
        _bridge_with(client).run_raw("code")
    assert client.run_calls == 1


def test_run_json_uses_a_fresh_marker_per_call(monkeypatch):
    bridge = _bridge_with(_StubClient([]))
    markers = []

    def fake_run_raw(code, exec_mode=None):
        marker = MARKER_FORM.search(code).group(0)
        markers.append(marker)
        line = marker + json.dumps({"ok": True, "data": {"n": len(markers)}})
        return _result_with_output(line)

    monkeypatch.setattr(bridge, "run_raw", fake_run_raw)
    assert bridge.run_json("return 1") == {"n": 1}
    assert bridge.run_json("return 1") == {"n": 2}
    assert markers[0] != markers[1]
