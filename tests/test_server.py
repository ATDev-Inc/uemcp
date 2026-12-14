"""Tool surface tests: annotations and the checks around editor-reported values.

The bridge is a fake, so these run with no editor and no network.
"""

import asyncio
import base64
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from uemcp import render
from uemcp import server as server_module
from uemcp.server import create_server

VALID_MAP = "/Game/Maps/Main"


class FakeBridge:
    def __init__(self, targets=None, saved=None, handler=None):
        self.targets = targets
        self.saved = saved
        self.handler = handler
        self.bodies = []

    def run_json(self, body):
        self.bodies.append(body)
        if self.handler:
            return self.handler(body)
        return self.saved if "_asset_path" in body else self.targets


def _call(bridge, name, args):
    return asyncio.run(create_server(bridge).call_tool(name, args))


def _tools():
    return {tool.name: tool for tool in asyncio.run(create_server(FakeBridge()).list_tools())}


def _content(result):
    """The content blocks of a tool result, as plain dicts under their protocol names.

    mcp 2.x returns a result object; 1.x returns the blocks, alone or with the
    structured form beside them.
    """
    if hasattr(result, "content"):
        blocks = result.content
    elif isinstance(result, tuple):
        blocks = result[0]
    else:
        blocks = result
    return [block.model_dump(by_alias=True) for block in blocks]


def _hints(tool):
    """A tool's hints under their protocol names (mcp 2.x spells the attributes otherwise)."""
    return tool.annotations.model_dump(by_alias=True)


# ------------------------------------------------------------- annotations ----


needs_annotations = pytest.mark.skipif(
    not server_module._READ, reason="installed mcp SDK predates tool annotations"
)


@needs_annotations
def test_every_tool_has_annotations():
    tools = _tools()
    assert len(tools) == 40
    assert all(tool.annotations is not None for tool in tools.values())


@needs_annotations
@pytest.mark.parametrize("name", ["ue_python", "ue_console_command"])
def test_code_running_tools_are_destructive_and_open_world(name):
    hints = _hints(_tools()[name])
    assert hints["destructiveHint"] is True
    assert hints["openWorldHint"] is True
    assert hints["readOnlyHint"] is False


@needs_annotations
def test_read_and_web_hints():
    tools = _tools()
    assert _hints(tools["ue_list_actors"])["readOnlyHint"] is True
    assert _hints(tools["ue_list_actors"])["openWorldHint"] is False
    assert _hints(tools["ue_delete_asset"])["destructiveHint"] is True
    assert _hints(tools["ue_search_sketchfab"])["readOnlyHint"] is True
    assert _hints(tools["ue_search_sketchfab"])["openWorldHint"] is True


# ---------------------------------------------- one at a time, with reasons ----


class SlowBridge(FakeBridge):
    """Records which calls ran, in order, and how many were ever inside at once."""

    def __init__(self):
        super().__init__()
        self.inside = 0
        self.peak = 0
        self.threads = set()
        self._guard = threading.Lock()

    def run_json(self, body):
        with self._guard:
            self.inside += 1
            self.peak = max(self.peak, self.inside)
            self.threads.add(threading.current_thread())
            self.bodies.append(body)
        time.sleep(0.02)
        with self._guard:
            self.inside -= 1
        return {}


def test_calls_sent_together_run_one_at_a_time_in_the_order_sent():
    bridge = SlowBridge()
    server = create_server(bridge)
    labels = [f"Actor{n:02d}" for n in range(12)]

    async def burst():
        calls = [server.call_tool("ue_get_actor", {"label": label}) for label in labels]
        await asyncio.gather(*calls)

    asyncio.run(burst())
    assert bridge.peak == 1
    assert len(bridge.bodies) == len(labels)
    assert all(repr(label) in body for label, body in zip(labels, bridge.bodies, strict=True))


def test_a_tool_runs_off_the_event_loop():
    bridge = SlowBridge()
    _call(bridge, "ue_get_actor", {"label": "Cube"})
    assert bridge.threads and threading.main_thread() not in bridge.threads


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (RuntimeError("No actor found with label 'Cube'"), "No actor found with label 'Cube'"),
        (ValueError("Non-finite location value"), "Non-finite location value"),
        (KeyError(), "KeyError"),
    ],
)
def test_a_failure_keeps_its_reason(error, text):
    def handler(body):
        raise error

    with pytest.raises(Exception) as caught:
        _call(FakeBridge(handler=handler), "ue_get_actor", {"label": "Cube"})
    assert str(caught.value) == f"Error executing tool ue_get_actor: {text}"


def test_a_failed_call_gives_up_its_turn():
    calls = []

    def handler(body):
        calls.append(body)
        if len(calls) == 1:
            raise RuntimeError("first call fails")
        return {}

    server = create_server(FakeBridge(handler=handler))

    async def two_calls():
        return await asyncio.gather(
            server.call_tool("ue_get_actor", {"label": "A"}),
            server.call_tool("ue_get_actor", {"label": "B"}),
            return_exceptions=True,
        )

    first, second = asyncio.run(two_calls())
    assert isinstance(first, Exception)
    assert not isinstance(second, Exception)


@pytest.mark.parametrize("how", ["task", "scope"])
def test_a_cancelled_call_never_overlaps_the_next_one(how):
    """`task` is asyncio's own cancel; `scope` is anyio's, which the mcp SDK uses."""
    import anyio

    bridge = SlowBridge()
    server = create_server(bridge)

    async def entered():
        while not bridge.bodies:  # wait until the first call is inside the editor
            await asyncio.sleep(0.001)

    async def cancel_then_call():
        if how == "task":
            first = asyncio.ensure_future(server.call_tool("ue_get_actor", {"label": "A"}))
            await entered()
            first.cancel()
        else:
            async with anyio.create_task_group() as group:
                group.start_soon(server.call_tool, "ue_get_actor", {"label": "A"})
                await entered()
                group.cancel_scope.cancel()
        await server.call_tool("ue_get_actor", {"label": "B"})

    asyncio.run(cancel_then_call())
    assert bridge.peak == 1
    assert len(bridge.bodies) == 2


def test_every_tool_is_registered_through_the_wrapper():
    source = Path(server_module.__file__).read_text(encoding="utf-8")
    assert "@mcp.tool" not in source
    assert source.count("    @tool(**") == 40


def test_the_server_reports_its_own_version_where_the_sdk_allows():
    import inspect

    from uemcp import __version__

    server = server_module._new_server()
    if "version" not in inspect.signature(type(server).__init__).parameters:
        pytest.skip("mcp 1.x reports the SDK version and offers no way to set it")
    assert server.version == __version__


# ------------------------------------------------------- headless render ----


@pytest.fixture
def no_editor_override(monkeypatch):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)


@pytest.fixture
def launches(monkeypatch):
    calls = []

    def fake_run_headless(*args):
        calls.append(args)
        return {"exit_code": 0, "files": []}

    monkeypatch.setattr(render, "run_headless", fake_run_headless)
    return calls


def _render_bridge(tmp_path, **overrides):
    exe = tmp_path / "UnrealEditor.exe"
    project = tmp_path / "Demo.uproject"
    exe.write_text("")
    project.write_text("{}")
    targets = {
        "editor_exe": str(exe),
        "project_file": str(project),
        "project_dir": str(tmp_path),
        "map_object": VALID_MAP + ".Main",
        "map_package": VALID_MAP,
    }
    targets.update({k: v for k, v in overrides.items() if k in targets})
    saved = {"config_object": "/Game/UEMCP/Render/MRQ_Seq.MRQ_Seq", "output_dir": str(tmp_path)}
    saved.update({k: v for k, v in overrides.items() if k in saved})
    return FakeBridge(targets, saved)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"map_package": "open('x','w')"}, "Invalid map"),
        ({"editor_exe": sys.executable}, "UEMCP_EDITOR_CMD"),
        ({"project_file": "//host/share/Demo.uproject"}, "uproject"),
        ({"config_object": "/Game/X.X -ExecCmds=quit"}, "Invalid config"),
    ],
)
def test_headless_render_refuses_editor_reported_junk(
    tmp_path, no_editor_override, launches, overrides, message
):
    bridge = _render_bridge(tmp_path, **overrides)
    with pytest.raises(Exception, match=message):
        _call(bridge, "ue_render_sequence", {"sequence_path": "/Game/Seq", "headless": True})
    assert launches == []


def test_headless_render_launches_checked_values(tmp_path, no_editor_override, launches):
    bridge = _render_bridge(tmp_path)
    _call(bridge, "ue_render_sequence", {"sequence_path": "/Game/Seq", "headless": True})
    (args,) = launches
    editor_cmd, project_file, map_package, _sequence, config_object = args[:5]
    assert editor_cmd == str(tmp_path / "UnrealEditor.exe")
    assert project_file == str(tmp_path / "Demo.uproject")
    assert map_package == VALID_MAP
    assert config_object == "/Game/UEMCP/Render/MRQ_Seq.MRQ_Seq"


def test_headless_render_accepts_a_reported_map_with_a_dash(
    tmp_path, no_editor_override, launches
):
    bridge = _render_bridge(tmp_path, map_package="/Game/Maps/Level-01")
    _call(bridge, "ue_render_sequence", {"sequence_path": "/Game/Seq", "headless": True})
    assert launches[0][2] == "/Game/Maps/Level-01"


@pytest.mark.parametrize("headless", [True, False])
def test_render_refuses_a_project_folder_on_a_share(
    tmp_path, no_editor_override, launches, headless
):
    bridge = _render_bridge(tmp_path, project_dir="\\/host\\share\\Demo")
    with pytest.raises(Exception, match="project folder"):
        _call(bridge, "ue_render_sequence", {"sequence_path": "/Game/Seq", "headless": headless})
    assert len(bridge.bodies) == 1  # only the question, no render was started
    assert launches == []


def test_render_output_dir_outside_saved_is_refused(tmp_path, monkeypatch, launches):
    monkeypatch.delenv("UEMCP_RENDER_ROOTS", raising=False)
    bridge = _render_bridge(tmp_path)
    args = {
        "sequence_path": "/Game/Seq",
        "output_dir": str(tmp_path / "elsewhere"),
        "headless": True,
    }
    with pytest.raises(Exception, match="outside"):
        _call(bridge, "ue_render_sequence", args)
    assert len(bridge.bodies) == 1
    assert launches == []


# -------------------------------------------------------------- screenshot ----


def test_screenshot_rejects_unexpected_folder(tmp_path):
    bridge = FakeBridge(handler=lambda body: {"dir": str(tmp_path / "Elsewhere")})
    with pytest.raises(Exception, match="Unexpected screenshot folder"):
        _call(bridge, "ue_screenshot", {})


def test_screenshot_rejects_a_screenshots_folder_outside_saved(tmp_path):
    folder = tmp_path / "Pictures" / "Screenshots"
    bridge = FakeBridge(handler=lambda body: {"dir": str(folder)})
    with pytest.raises(Exception, match="Unexpected screenshot folder"):
        _call(bridge, "ue_screenshot", {})


def test_screenshot_reads_from_the_screenshots_folder(tmp_path):
    folder = tmp_path / "Saved" / "Screenshots" / "WindowsEditor"
    folder.mkdir(parents=True)

    def handler(body):
        (folder / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        return {"dir": str(folder)}

    (image,) = _content(_call(FakeBridge(handler=handler), "ue_screenshot", {}))
    assert image["type"] == "image"
    assert image["mimeType"] == "image/png"
    assert base64.b64decode(image["data"]) == b"\x89PNG\r\n\x1a\nfake"


def test_screenshot_rejects_a_folder_that_walks_back_out(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "secret.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    inside = tmp_path / "Game" / "Saved" / "Screenshots"
    inside.mkdir(parents=True)
    reported = os.sep.join([str(inside), "..", "..", "..", "private"])
    bridge = FakeBridge(handler=lambda body: {"dir": reported})
    with pytest.raises(Exception, match="Unexpected screenshot folder"):
        _call(bridge, "ue_screenshot", {})


def _link_dir(link, target):
    """A directory link that needs no special rights: a junction on Windows."""
    try:
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
    except (OSError, AttributeError, ImportError) as exc:
        pytest.skip(f"cannot create a directory link here: {exc}")


def test_default_render_folder_is_confined_like_a_chosen_one(
    tmp_path, no_editor_override, launches, monkeypatch
):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    (project / "Saved").mkdir(parents=True)
    outside.mkdir()
    _link_dir(project / "Saved" / "MovieRenders", outside)
    monkeypatch.delenv("UEMCP_RENDER_ROOTS", raising=False)
    bridge = _render_bridge(tmp_path, project_dir=str(project))
    with pytest.raises(Exception, match="outside the project's Saved folder"):
        _call(bridge, "ue_render_sequence", {"sequence_path": "/Game/Seq", "headless": True})
    assert launches == []

    monkeypatch.setenv("UEMCP_RENDER_ROOTS", str(outside))
    _call(bridge, "ue_render_sequence", {"sequence_path": "/Game/Seq", "headless": True})
    assert len(launches) == 1


# ------------------------------------------------------------ render marker ----


def test_wait_for_marker_reads_the_marker_once_it_is_whole(tmp_path):
    marker = tmp_path / "_uemcp_render.json"
    marker.write_text('{"ok": true}')
    assert server_module._wait_for_marker(marker, time.time(), 5) == {"ok": True}


def test_wait_for_marker_times_out_on_a_missing_marker(tmp_path):
    with pytest.raises(RuntimeError, match="Render did not finish"):
        server_module._wait_for_marker(tmp_path / "missing.json", time.time(), 0.6)


def test_wait_for_marker_times_out_when_the_name_cannot_be_looked_up(monkeypatch, tmp_path):
    def unreadable(self, *args, **kwargs):
        raise OSError(36, "File name too long", str(self))

    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(Path, "exists", unreadable)
    with pytest.raises(RuntimeError, match="Render did not finish"):
        server_module._wait_for_marker(tmp_path / "marker.json", time.time(), 0.6)

