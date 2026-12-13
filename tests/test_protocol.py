"""Wire protocol tests against a fake editor over real sockets. No Unreal needed."""

import json
import socket
import threading
import time

import pytest

from uemcp import remote_exec
from uemcp.remote_exec import (
    PROTOCOL_MAGIC,
    PROTOCOL_VERSION,
    TYPE_COMMAND,
    TYPE_COMMAND_RESULT,
    TYPE_PONG,
    CommandChannel,
    CommandOutcomeUnknown,
    RemoteExecutionClient,
    RemoteExecutionConfig,
    RemoteExecutionError,
    UnrealInstance,
    is_local_address,
    make_message,
    parse_message,
)


def test_message_roundtrip():
    raw = make_message(TYPE_COMMAND, "node-a", dest="node-b", data={"command": "x"})
    message = parse_message(raw)
    assert message is not None
    assert message["version"] == PROTOCOL_VERSION
    assert message["magic"] == PROTOCOL_MAGIC
    assert message["source"] == "node-a"
    assert message["dest"] == "node-b"
    assert message["data"] == {"command": "x"}


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b'"a string"',
        b'{"version": 99, "magic": "ue_py", "source": "x", "type": "ping"}',
        b'{"version": 1, "magic": "wrong", "source": "x", "type": "ping"}',
        b'{"version": 1, "magic": "ue_py", "type": "ping"}',
    ],
)
def test_parse_message_rejects_garbage(payload):
    assert parse_message(payload) is None


def _fake_editor(sock: socket.socket, response_chunks: list[bytes]):
    """Read one command, then reply in the given chunks (to exercise framing)."""
    buffer = b""
    while True:
        chunk = sock.recv(65536)
        buffer += chunk
        try:
            message = json.loads(buffer.decode("utf-8"))
            break
        except json.JSONDecodeError:
            continue
    assert message["type"] == TYPE_COMMAND
    for piece in response_chunks:
        sock.sendall(piece)


def _run_channel_against(response_chunks: list[bytes]):
    client_sock, editor_sock = socket.socketpair()
    thread = threading.Thread(
        target=_fake_editor, args=(editor_sock, response_chunks), daemon=True
    )
    thread.start()
    channel = CommandChannel(client_sock, "client-node", "editor-node")
    try:
        return channel.run_command("print('hi')", timeout=5.0)
    finally:
        channel.close()
        editor_sock.close()
        thread.join(timeout=2)


def _result_message(**data) -> bytes:
    return make_message(TYPE_COMMAND_RESULT, "editor-node", dest="client-node", data=data)


def test_command_result_single_send():
    output = [{"type": "Info", "output": "hi"}]
    payload = _result_message(success=True, result="None", output=output)
    result = _run_channel_against([payload])
    assert result.success is True
    assert result.output_text() == "hi"


def test_command_result_split_across_tcp_segments():
    big_output = [{"type": "Info", "output": f"line {i}"} for i in range(200)]
    payload = _result_message(success=True, result="None", output=big_output)
    midpoint = len(payload) // 2
    result = _run_channel_against([payload[:midpoint], payload[midpoint:]])
    assert result.success is True
    assert "line 199" in result.output_text()


def test_command_failure_propagates():
    payload = _result_message(success=False, result="SyntaxError", output=[])
    result = _run_channel_against([payload])
    assert result.success is False
    assert result.result == "SyntaxError"


def test_closed_connection_raises():
    client_sock, editor_sock = socket.socketpair()
    editor_sock.close()
    channel = CommandChannel(client_sock, "client-node", "editor-node")
    with pytest.raises(RemoteExecutionError):
        channel.run_command("print('hi')", timeout=2.0)
    channel.close()


def test_discover_with_retries_stops_on_first_hit(monkeypatch):
    client = RemoteExecutionClient(RemoteExecutionConfig(discovery_attempts=3))
    found = UnrealInstance(node_id="n1", project_name="Demo")
    calls = {"n": 0}

    def fake_discover():
        calls["n"] += 1
        return [found] if calls["n"] >= 2 else []  # miss once, then hit

    monkeypatch.setattr(client, "discover", fake_discover)
    assert client.discover_with_retries() == [found]
    assert calls["n"] == 2  # stopped as soon as an editor answered


def test_discover_with_retries_exhausts_attempts(monkeypatch):
    client = RemoteExecutionClient(RemoteExecutionConfig(discovery_attempts=3))
    calls = {"n": 0}

    def fake_discover():
        calls["n"] += 1
        return []

    monkeypatch.setattr(client, "discover", fake_discover)
    assert client.discover_with_retries() == []
    assert calls["n"] == 3  # tried the full budget before giving up


def test_discovery_attempts_from_env(monkeypatch):
    monkeypatch.setenv("UEMCP_DISCOVERY_ATTEMPTS", "5")
    assert RemoteExecutionConfig.from_env().discovery_attempts == 5


def test_discovery_attempts_bad_env_keeps_default(monkeypatch):
    monkeypatch.setenv("UEMCP_DISCOVERY_ATTEMPTS", "notanumber")
    assert RemoteExecutionConfig.from_env().discovery_attempts == 3


# ------------------------------------------------------------ hardening ----


def test_is_local_address():
    assert is_local_address("127.0.0.1")
    assert is_local_address("localhost")
    assert not is_local_address("192.0.2.1")


def _converse(script, timeout=5.0):
    """Run one command against a fake editor that reads it, then runs `script(sock)`."""
    client_sock, editor_sock = socket.socketpair()

    def editor():
        _read_command(editor_sock)
        script(editor_sock)

    thread = threading.Thread(target=editor, daemon=True)
    thread.start()
    channel = CommandChannel(client_sock, "client-node", "editor-node")
    try:
        return channel.run_command("print('hi')", timeout=timeout)
    finally:
        thread.join(timeout=2)
        channel.close()
        editor_sock.close()


def _read_command(sock):
    buffer = b""
    while True:
        buffer += sock.recv(65536)
        try:
            assert json.loads(buffer)["type"] == TYPE_COMMAND
            return
        except json.JSONDecodeError:
            continue


def test_result_followed_by_separate_newline_chunk():
    def script(sock):
        sock.sendall(_result_message(success=True, result="None", output=[]))
        time.sleep(0.05)
        sock.sendall(b"\n")

    assert _converse(script).success is True


def test_foreign_message_is_skipped():
    foreign = json.dumps(
        {"version": PROTOCOL_VERSION, "magic": "other", "source": "x", "type": TYPE_COMMAND_RESULT}
    ).encode()

    def script(sock):
        sock.sendall(foreign)
        time.sleep(0.05)
        sock.sendall(_result_message(success=True, result="real", output=[]))

    assert _converse(script).result == "real"


def test_output_keeps_only_dict_entries():
    output = ["text", {"output": "ok"}]
    result = _run_channel_against([_result_message(success=True, result="", output=output)])
    assert result.output_text() == "ok"


def test_string_data_is_a_failure_not_a_crash():
    payload = make_message(TYPE_COMMAND_RESULT, "editor-node", dest="client-node", data="oops")
    assert _run_channel_against([payload]).success is False


def test_silent_editor_is_outcome_unknown():
    with pytest.raises(CommandOutcomeUnknown, match="not sent again"):
        _converse(lambda sock: time.sleep(0.6), timeout=0.3)


def test_close_before_any_reply_is_a_plain_error():
    with pytest.raises(RemoteExecutionError) as info:
        _converse(lambda sock: sock.close())
    assert type(info.value) is RemoteExecutionError


def test_close_after_partial_reply_is_outcome_unknown():
    payload = _result_message(success=True, result="None", output=[])
    with pytest.raises(CommandOutcomeUnknown):
        _converse(lambda sock: (sock.sendall(payload[: len(payload) // 2]), sock.close()))


def test_oversized_reply_is_outcome_unknown(monkeypatch):
    monkeypatch.setattr(remote_exec, "_MAX_RESULT_BYTES", 100)
    with pytest.raises(CommandOutcomeUnknown):
        _converse(lambda sock: sock.sendall(b'{"a": "' + b"x" * 200))


def _instances(*specs):
    return [
        UnrealInstance(node_id=node, project_name=name, project_root=root)
        for node, name, root in specs
    ]


def test_pick_instance_single():
    client = RemoteExecutionClient(RemoteExecutionConfig())
    (only,) = found = _instances(("n1", "Demo", ""))
    assert client._pick_instance(found, None) is only


def test_pick_instance_refuses_to_guess_between_editors():
    client = RemoteExecutionClient(RemoteExecutionConfig())
    found = _instances(("n1", "Demo", ""), ("n2", "Other", ""))
    with pytest.raises(RemoteExecutionError, match="--project"):
        client._pick_instance(found, None)


def test_pick_instance_by_project_name_ignores_case():
    client = RemoteExecutionClient(RemoteExecutionConfig(project_name="demo"))
    found = _instances(("n1", "Other", ""), ("n2", "Demo", ""))
    assert client._pick_instance(found, None) is found[1]


def test_pick_instance_same_as():
    client = RemoteExecutionClient(RemoteExecutionConfig())
    previous = UnrealInstance(node_id="n1", project_name="Demo", project_root="C:/p/Demo")

    same_node = _instances(("n2", "Other", "C:/p/Other"), ("n1", "Demo", "C:/p/Demo"))
    assert client._pick_instance(same_node, None, previous) is same_node[1]

    restarted = _instances(("n2", "Other", "C:/p/Other"), ("n9", "Demo", "C:/p/Demo"))
    assert client._pick_instance(restarted, None, previous) is restarted[1]

    gone = _instances(("n2", "Other", "C:/p/Other"))
    with pytest.raises(RemoteExecutionError, match="no longer running"):
        client._pick_instance(gone, None, previous)

    no_root = UnrealInstance(node_id="n1", project_name="Demo")
    with pytest.raises(RemoteExecutionError, match="no longer running"):
        client._pick_instance(_instances(("n9", "Demo", "")), None, no_root)


class _FakeMulticast:
    def __init__(self, replies):
        self._replies = list(replies)

    def sendto(self, data, addr):
        pass

    def settimeout(self, value):
        pass

    def recvfrom(self, size):
        if not self._replies:
            raise TimeoutError
        return self._replies.pop(0)

    def close(self):
        pass


def _discover_with(monkeypatch, config):
    monkeypatch.setattr(remote_exec, "is_local_address", lambda a: a.startswith("127."))
    client = RemoteExecutionClient(config)

    def pong(node, project):
        return make_message(TYPE_PONG, node, data={"project_name": project})

    replies = [
        (pong("far", "Remote"), ("203.0.113.9", 6766)),
        (pong("near", "Local"), ("127.0.0.1", 6766)),
    ]
    monkeypatch.setattr(client, "_open_multicast_socket", lambda: _FakeMulticast(replies))
    return client.discover(timeout=1.0)


def test_discover_drops_replies_from_other_hosts(monkeypatch):
    found = _discover_with(monkeypatch, RemoteExecutionConfig())
    assert [(i.node_id, i.address) for i in found] == [("near", "127.0.0.1")]


def test_discover_keeps_remote_replies_for_a_remote_command_host(monkeypatch):
    found = _discover_with(monkeypatch, RemoteExecutionConfig(command_host="203.0.113.50"))
    assert {i.node_id: i.address for i in found} == {"far": "203.0.113.9", "near": "127.0.0.1"}


def test_same_host(monkeypatch):
    monkeypatch.setattr(remote_exec, "is_local_address", lambda a: a.startswith("127."))
    same = RemoteExecutionClient._same_host
    assert same("203.0.113.9", "") is True
    assert same("203.0.113.9", "203.0.113.9") is True
    assert same("203.0.113.8", "203.0.113.9") is False
    assert same("203.0.113.9", "127.0.0.1") is False
    assert same("127.0.0.1", "127.0.0.1") is True


def _connect_later(port):
    def run():
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
        except OSError:
            pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_accept_from_accepts_the_answering_host(monkeypatch):
    monkeypatch.setattr(remote_exec, "is_local_address", lambda a: a.startswith("127."))
    client = RemoteExecutionClient(RemoteExecutionConfig())
    listener = client._open_command_listener()
    try:
        thread = _connect_later(listener.getsockname()[1])
        conn = client._accept_from(listener, UnrealInstance(node_id="n", address="127.0.0.1"))
        conn.close()
        thread.join(timeout=3)
    finally:
        listener.close()


def test_accept_from_turns_away_other_hosts(monkeypatch):
    monkeypatch.setattr(remote_exec, "is_local_address", lambda a: a.startswith("127."))
    client = RemoteExecutionClient(RemoteExecutionConfig(discovery_timeout=-2.5))
    listener = client._open_command_listener()
    try:
        thread = _connect_later(listener.getsockname()[1])
        with pytest.raises(RemoteExecutionError, match="did not connect back"):
            client._accept_from(listener, UnrealInstance(node_id="n", address="203.0.113.9"))
        thread.join(timeout=3)
    finally:
        listener.close()
