"""Tool surface tests: annotations and the checks around editor-reported values.

The bridge is a fake, so these run with no editor and no network.
"""

import asyncio
import os
import sys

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
    hints = _tools()[name].annotations
    assert hints.destructiveHint is True
    assert hints.openWorldHint is True
    assert hints.readOnlyHint is False


@needs_annotations
def test_read_and_web_hints():
    tools = _tools()
    assert tools["ue_list_actors"].annotations.readOnlyHint is True
    assert tools["ue_list_actors"].annotations.openWorldHint is False
    assert tools["ue_delete_asset"].annotations.destructiveHint is True
    assert tools["ue_search_sketchfab"].annotations.readOnlyHint is True
    assert tools["ue_search_sketchfab"].annotations.openWorldHint is True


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

    result = _call(FakeBridge(handler=handler), "ue_screenshot", {})
    assert result is not None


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
