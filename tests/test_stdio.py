"""The server as a client meets it: started as a program, spoken to over stdio.

No editor and no network are needed. Discovery is pointed at a port nothing
listens on, and the one failing call fails before it reaches for the network.
The messages are written by hand so the test does not depend on which mcp SDK
is installed, which is the point: the wire must look the same under 1.x and 2.x.
"""

import json
import os
import queue
import subprocess
import sys
import threading

import pytest

import uemcp

REPLY_TIMEOUT = 60.0


class Server:
    def __init__(self):
        env = dict(os.environ)
        env.pop("MESHY_API_KEY", None)
        env.update(
            UEMCP_DISCOVERY_ATTEMPTS="1",
            UEMCP_DISCOVERY_TIMEOUT="0.2",
            UEMCP_MULTICAST_PORT="6799",
        )
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uemcp.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self.lines = queue.Queue()
        self.stderr = []
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=lambda: self.stderr.extend(self.proc.stderr), daemon=True).start()
        self.next_id = 0

    def _read_stdout(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, message):
        self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def ask(self, method, params=None):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        while True:
            try:
                line = self.lines.get(timeout=REPLY_TIMEOUT)
            except queue.Empty:
                pytest.fail(f"no reply to {method} within {REPLY_TIMEOUT:.0f} s")
            if line is None:
                detail = b"".join(self.stderr).decode("utf-8", "replace")[-2000:]
                pytest.fail(f"the server closed its output before answering {method}:\n{detail}")
            # Every line on stdout must be a protocol message; anything else breaks a client.
            message = json.loads(line)
            if message.get("id") == self.next_id:
                assert "error" not in message, message
                return message["result"]

    def stop(self):
        self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=30)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()


@pytest.fixture
def server():
    running = Server()
    try:
        yield running
    finally:
        if running.proc.poll() is None:
            running.proc.kill()
            running.proc.wait()


def _text(result):
    return "".join(part.get("text", "") for part in result["content"])


def test_a_session_over_stdio(server):
    hello = server.ask(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "uemcp-tests", "version": "0"},
        },
    )
    assert hello["serverInfo"]["name"] == "uemcp"
    assert "Unreal" in hello["instructions"]
    server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    tools = {tool["name"]: tool for tool in server.ask("tools/list")["tools"]}
    assert len(tools) == 40
    assert tools["ue_python"]["annotations"]["destructiveHint"] is True
    assert tools["ue_get_actor"]["inputSchema"]["required"] == ["label"]
    assert tools["ue_get_actor"]["description"].startswith("Get an actor")

    # A tool that looks for an editor and finds none (or, on a machine that
    # cannot open the discovery socket, says why).
    status = server.ask("tools/call", {"name": "ue_status", "arguments": {}})
    if status["isError"]:
        assert _text(status).startswith("Error executing tool ue_status: ")
    else:
        assert json.loads(_text(status))["connected"] is False

    # A tool that refuses: the reason has to reach the caller.
    refused = server.ask(
        "tools/call", {"name": "ue_generate_model", "arguments": {"prompt": "a chair"}}
    )
    assert refused["isError"] is True
    assert _text(refused).startswith("Error executing tool ue_generate_model: ")
    assert "MESHY_API_KEY" in _text(refused)

    # Arguments that do not fit the tool: the caller is told which one.
    wrong = server.ask("tools/call", {"name": "ue_get_actor", "arguments": {"name": "Cube"}})
    assert wrong["isError"] is True
    assert "label" in _text(wrong)

    prompts = server.ask("prompts/list")["prompts"]
    assert [prompt["name"] for prompt in prompts] == ["unreal_workflow_strategy"]

    assert server.stop() == 0


def test_the_server_answers_a_ping_while_a_tool_is_running(server):
    server.ask(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "uemcp-tests", "version": "0"},
        },
    )
    server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    # Three searches for an editor, one after another, then a ping sent behind them.
    for n in (101, 102, 103):
        server.send(
            {
                "jsonrpc": "2.0",
                "id": n,
                "method": "tools/call",
                "params": {"name": "ue_status", "arguments": {}},
            }
        )
    server.send({"jsonrpc": "2.0", "id": 200, "method": "ping"})

    order, replies = [], {}
    while len(order) < 4:
        line = server.lines.get(timeout=REPLY_TIMEOUT)
        assert line is not None, "the server closed its output"
        message = json.loads(line)
        if "id" in message:
            order.append(message["id"])
            replies[message["id"]] = message
    assert [n for n in order if n != 200] == [101, 102, 103]
    if any(replies[n]["result"]["isError"] for n in (101, 102, 103)):
        pytest.skip("this machine cannot open the discovery socket, so the tool does not wait")
    assert order[0] == 200


def test_the_stdio_session_names_this_release(server):
    hello = server.ask(
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "uemcp-tests", "version": "0"},
        },
    )
    reported = hello["serverInfo"]["version"]
    if reported != uemcp.__version__:
        import importlib.metadata

        # mcp 1.x reports its own version here and offers no way to change it.
        assert importlib.metadata.version("mcp").startswith("1.")
        assert reported == importlib.metadata.version("mcp")
