"""Pure-function tests for the headless Movie Render Queue helper."""

import os
import sys
from pathlib import Path

import pytest

from uemcp import render


def test_resolve_output_classes_known():
    assert render.resolve_output_classes("png") == ["MoviePipelineImageSequenceOutput_PNG"]
    assert render.resolve_output_classes(".PNG") == ["MoviePipelineImageSequenceOutput_PNG"]
    assert render.resolve_output_classes("prores") == ["MoviePipelineAppleProResOutput"]


def test_resolve_output_classes_mp4_adds_encoder():
    classes = render.resolve_output_classes("mp4")
    assert "MoviePipelineCommandLineEncoder" in classes
    assert any("ImageSequence" in c for c in classes)


def test_resolve_output_classes_unknown():
    with pytest.raises(ValueError):
        render.resolve_output_classes("gif")


def test_to_object_path():
    assert render.to_object_path("/Game/Cine/Cfg") == "/Game/Cine/Cfg.Cfg"
    assert render.to_object_path("/Game/Cine/Cfg.Cfg") == "/Game/Cine/Cfg.Cfg"


def test_validate_object_path_accepts_content_paths():
    assert render.validate_object_path("/Game/Cine/Seq", "x") == "/Game/Cine/Seq"
    assert render.validate_object_path("/Game/Maps/Main.Main", "x") == "/Game/Maps/Main.Main"


@pytest.mark.parametrize(
    "bad",
    [
        '/Game/Cfg -ExecCmds="py x"',  # the injection payload
        "/Game/Cfg -windowed",
        "/Game/a b",  # any whitespace
        "Game/NoLeadingSlash",
        "-Game/LeadingDash",
        "/Game/Cfg=1",
        '/Game/Cfg"x',
        "",
    ],
)
def test_validate_object_path_rejects_injection(bad):
    with pytest.raises(ValueError):
        render.validate_object_path(bad, "x")


def test_build_headless_command():
    cmd = render.build_headless_command(
        "UnrealEditor-Cmd.exe",
        "C:/p/My.uproject",
        "/Game/Maps/Main",
        "/Game/Cine/Seq.Seq",
        "/Game/Cine/Cfg.Cfg",
        [1280, 720],
    )
    assert cmd[0] == "UnrealEditor-Cmd.exe"
    assert "C:/p/My.uproject" in cmd
    assert "/Game/Maps/Main" in cmd
    for flag in ("-game", "-RenderOffscreen", "-resx=1280", "-resy=720"):
        assert flag in cmd
    assert "-LevelSequence=/Game/Cine/Seq.Seq" in cmd
    assert "-MoviePipelineConfig=/Game/Cine/Cfg.Cfg" in cmd


def test_build_headless_command_default_resolution():
    cmd = render.build_headless_command("e", "p", "m", "s", "c", None)
    assert "-resx=1920" in cmd
    assert "-resy=1080" in cmd


def test_resolve_editor_cmd_env_override(monkeypatch):
    monkeypatch.setenv("UEMCP_EDITOR_CMD", "X-Cmd.exe")
    assert render.resolve_editor_cmd("whatever.exe") == "X-Cmd.exe"


def test_resolve_editor_cmd_requires_exe(monkeypatch):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)
    with pytest.raises(RuntimeError):
        render.resolve_editor_cmd(None)


def test_resolve_editor_cmd_prefers_cmd_variant(monkeypatch, tmp_path):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)
    editor = tmp_path / "UnrealEditor.exe"
    editor.write_text("")
    cmd = tmp_path / "UnrealEditor-Cmd.exe"
    cmd.write_text("")
    assert render.resolve_editor_cmd(str(editor)) == str(cmd)


def test_resolve_editor_cmd_falls_back_without_cmd_variant(monkeypatch, tmp_path):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)
    editor = tmp_path / "UnrealEditor.exe"
    editor.write_text("")
    assert render.resolve_editor_cmd(str(editor)) == str(editor)


def test_collect_output_files(tmp_path):
    (tmp_path / "a.png").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.png").write_text("y")
    assert len(render.collect_output_files(str(tmp_path))) == 2


def test_collect_output_files_missing_or_none():
    assert render.collect_output_files("/no/such/dir") == []
    assert render.collect_output_files(None) == []


# ------------------------------------------------------------ hardening ----


def test_validate_object_path_rejects_trailing_newline():
    with pytest.raises(ValueError):
        render.validate_object_path("/Game/Seq\n", "x")


@pytest.mark.parametrize(
    "name", ["UnrealEditor.exe", "UnrealEditor-Cmd.exe", "UnrealEditor-Win64-DebugGame-Cmd.exe"]
)
def test_check_editor_exe_accepts_editor_names(tmp_path, name):
    exe = tmp_path / name
    exe.write_text("")
    assert render.check_editor_exe(str(exe)) == str(exe)


def test_check_editor_exe_rejects_other_names_and_missing(tmp_path):
    other = tmp_path / "python.exe"
    other.write_text("")
    bad = [
        str(other),
        str(tmp_path / "UnrealEditor.exe"),  # does not exist
        "UnrealEditor.exe",
        "\\\\host\\share\\UnrealEditor.exe",
        "//host/share/UnrealEditor.exe",
    ]
    for value in bad:
        with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
            render.check_editor_exe(value)


def test_resolve_editor_cmd_checks_reported_path(monkeypatch, tmp_path):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)
    with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
        render.resolve_editor_cmd(sys.executable)
    with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
        render.resolve_editor_cmd(str(tmp_path / "Missing-Cmd.exe"))


def test_check_project_file(tmp_path):
    project = tmp_path / "Demo.uproject"
    project.write_text("{}")
    assert render.check_project_file(str(project)) == str(project)
    text = tmp_path / "notes.txt"
    text.write_text("")
    for value in (
        str(text),
        str(tmp_path / "Missing.uproject"),
        "Demo.uproject",
        "//host/share/Demo.uproject",
    ):
        with pytest.raises(RuntimeError, match="uproject"):
            render.check_project_file(value)


def test_check_output_dir_inside_saved(tmp_path):
    project = tmp_path / "proj"
    target = project / "Saved" / "MovieRenders" / "Seq"
    assert render.check_output_dir(str(target), str(project)) == str(target.resolve())


def test_check_output_dir_rejects_outside(tmp_path, monkeypatch):
    monkeypatch.delenv("UEMCP_RENDER_ROOTS", raising=False)
    project = tmp_path / "proj"
    with pytest.raises(ValueError, match="outside"):
        render.check_output_dir(str(tmp_path / "elsewhere"), str(project))
    with pytest.raises(ValueError, match="outside"):
        render.check_output_dir(str(project / "Saved" / ".." / ".." / "x"), str(project))
    with pytest.raises(ValueError):
        render.check_output_dir("relative/dir", str(project))


def test_check_output_dir_allows_configured_roots(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    first, second = tmp_path / "one", tmp_path / "two"
    monkeypatch.setenv("UEMCP_RENDER_ROOTS", str(first))
    assert render.check_output_dir(str(first / "a"), str(project)) == str((first / "a").resolve())
    monkeypatch.setenv("UEMCP_RENDER_ROOTS", os.pathsep.join([str(first), str(second)]))
    assert render.check_output_dir(str(second / "b"), str(project)) == str((second / "b").resolve())


# --- follow-up: slash variants, check-before-touch, reported paths -----------


@pytest.mark.parametrize(
    "value",
    ["\\\\host\\share\\x", "//host/share/x", "\\/host\\share\\x", "/\\host\\share\\x"],
)
def test_is_network_path_covers_every_slash_combination(value):
    assert render.is_network_path(value) is True


@pytest.mark.parametrize("value", ["C:\\Proj\\x", "C:/Proj/x", "/home/u/x", "x", ""])
def test_is_network_path_leaves_local_paths_alone(value):
    assert render.is_network_path(value) is False


@pytest.mark.parametrize("prefix", ["\\/", "/\\"])
def test_mixed_slash_share_is_refused(prefix):
    with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
        render.check_editor_exe(prefix + "host\\share\\UnrealEditor.exe")
    with pytest.raises(RuntimeError, match="uproject"):
        render.check_project_file(prefix + "host\\share\\Demo.uproject")
    with pytest.raises(RuntimeError, match="project folder"):
        render.check_project_dir(prefix + "host\\share\\Demo")


def test_resolve_editor_cmd_refuses_a_share_without_touching_it(monkeypatch):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)

    def touched(self, *args, **kwargs):
        raise AssertionError(f"filesystem touched for {self}")

    monkeypatch.setattr(Path, "exists", touched)
    monkeypatch.setattr(Path, "is_file", touched)
    with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
        render.resolve_editor_cmd("\\\\host\\share\\UnrealEditor.exe")


def test_check_project_dir(tmp_path):
    assert render.check_project_dir(str(tmp_path)) == str(tmp_path)
    for bad in ("Proj", "//host/share/Proj", None):
        with pytest.raises(RuntimeError, match="project folder"):
            render.check_project_dir(bad)


@pytest.mark.parametrize(
    "value",
    ["/Game/Maps/Main", "/Game/Maps/Level-01", "/Game/Maps/Niveau_\u00e9", "/Temp/Untitled_1"],
)
def test_validate_reported_path_accepts_real_asset_names(value):
    assert render.validate_reported_path(value, "map") == value


@pytest.mark.parametrize(
    "value",
    ["/Game/M -log", "-ExecCmds=quit", "/Game/M\n", '/Game/"M"', "/Game/M\t-x", "", None],
)
def test_validate_reported_path_rejects_anything_that_could_split(value):
    with pytest.raises(ValueError, match="Invalid map"):
        render.validate_reported_path(value, "map")


def test_check_output_dir_returns_the_path_it_was_given_normalised(tmp_path):
    saved = tmp_path / "Proj" / "Saved"
    (saved / "Out").mkdir(parents=True)
    given = str(saved / "Other" / ".." / "Out")
    assert render.check_output_dir(given, str(tmp_path / "Proj")) == str(saved / "Out")


@pytest.mark.parametrize(
    "name", ["UnrealEditor-Cmd.bat", "UnrealEditor.cmd", "UnrealEditor-Cmd.com", "UnrealEditor.ps1"]
)
def test_check_editor_exe_refuses_a_script_named_like_the_editor(tmp_path, name):
    script = tmp_path / name
    script.write_text("")
    with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
        render.check_editor_exe(str(script))


def test_resolve_editor_cmd_refuses_a_batch_file(tmp_path, monkeypatch):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)
    (tmp_path / "UnrealEditor.bat").write_text("")
    (tmp_path / "UnrealEditor-Cmd.bat").write_text("")
    with pytest.raises(RuntimeError, match="UEMCP_EDITOR_CMD"):
        render.resolve_editor_cmd(str(tmp_path / "UnrealEditor.bat"))


def test_headless_render_keeps_api_tokens_out_of_the_editor_process(monkeypatch):
    seen = {}

    class Done:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(command, **kwargs):
        seen.update(kwargs)
        return Done()

    monkeypatch.setenv("SKETCHFAB_API_TOKEN", "sk-secret")
    monkeypatch.setenv("MESHY_API_KEY", "meshy-secret")
    monkeypatch.setenv("UEMCP_KEEP_ME", "kept")
    monkeypatch.setattr(render.subprocess, "run", fake_run)
    render.run_headless("UnrealEditor-Cmd.exe", "C:/p/My.uproject", "/Game/M", "/Game/S.S",
                        "/Game/C.C", [320, 180], None, 5)
    assert "SKETCHFAB_API_TOKEN" not in seen["env"]
    assert "MESHY_API_KEY" not in seen["env"]
    assert seen["env"]["UEMCP_KEEP_ME"] == "kept"
    assert seen["errors"] == "replace"


# ----------------------------------------------- found by the fuzz targets ----


@pytest.mark.parametrize(
    "share",
    ["\\\\192.0.2.1\\share\\renders", "//192.0.2.1/share/renders", "\\/192.0.2.1/share"],
)
def test_check_output_dir_refuses_a_share_without_looking_at_it(tmp_path, monkeypatch, share):
    """Resolving a share makes Windows connect to it, so the refusal has to come first."""
    monkeypatch.delenv("UEMCP_RENDER_ROOTS", raising=False)

    def no_lookups(self, *args, **kwargs):
        raise AssertionError(f"resolved {self}")

    monkeypatch.setattr(Path, "resolve", no_lookups)
    # "outside the project" on Windows; off Windows the backslash forms are not
    # absolute paths at all, and are refused for that.
    with pytest.raises(ValueError):
        render.check_output_dir(share, str(tmp_path))


def test_check_output_dir_looks_at_a_share_only_when_it_is_an_allowed_root(tmp_path, monkeypatch):
    share = "//192.0.2.1/share/renders"
    looked_at = []

    def record(self, *args, **kwargs):
        looked_at.append(str(self))
        return self

    monkeypatch.setattr(Path, "resolve", record)
    monkeypatch.setenv("UEMCP_RENDER_ROOTS", "//192.0.2.1/other")
    with pytest.raises(ValueError, match="outside the project"):
        render.check_output_dir(share + "/shot", str(tmp_path))
    assert looked_at == []

    monkeypatch.setenv("UEMCP_RENDER_ROOTS", share)
    assert render.check_output_dir(share + "/shot", str(tmp_path))
    assert looked_at


def test_check_output_dir_reports_an_unusable_name_as_a_bad_path(tmp_path, monkeypatch):
    """Windows cannot resolve some names at all (this one came from the fuzzer). The
    caller hears a bad path, where it used to get a raw OSError. Elsewhere the name
    is merely odd, and the folder is accepted."""
    monkeypatch.delenv("UEMCP_RENDER_ROOTS", raising=False)
    (tmp_path / "Saved").mkdir()
    name = ':\udca2:\udca2""\udca2:\udca2""'
    try:
        render.check_output_dir(str(tmp_path / "Saved" / name), str(tmp_path))
    except ValueError:
        pass


# ------------------------------------- a name the file system cannot look up ----
# Found by the paths fuzz target on Linux: a reported path with a name longer
# than the file system allows made Path.is_file raise OSError (File name too
# long) where a refusal was due. Windows answers False for the same name, so
# the failure is also simulated to make these tests bite on every platform.

LONG_NAME = "a" * 300
ROOT = "C:\\" if os.name == "nt" else "/"


def _raise_name_too_long(self, *args, **kwargs):
    raise OSError(36, "File name too long", str(self))


def test_check_project_file_refuses_a_name_too_long_to_look_up():
    with pytest.raises(RuntimeError, match="Refusing to render project"):
        render.check_project_file(ROOT + LONG_NAME + ".uproject")


def test_check_editor_exe_refuses_a_folder_name_too_long_to_look_up():
    with pytest.raises(RuntimeError, match="Refusing to launch"):
        render.check_editor_exe(ROOT + LONG_NAME + os.sep + "UnrealEditor.exe")


@pytest.mark.parametrize("probe", ["is_file", "stat"])
def test_path_checks_refuse_when_the_lookup_itself_fails(monkeypatch, tmp_path, probe):
    project = tmp_path / "Demo.uproject"
    exe = tmp_path / "UnrealEditor.exe"
    project.write_text("{}")
    exe.write_text("")
    monkeypatch.setattr(Path, probe, _raise_name_too_long)
    with pytest.raises(RuntimeError, match="Refusing to render project"):
        render.check_project_file(str(project))
    with pytest.raises(RuntimeError, match="Refusing to launch"):
        render.check_editor_exe(str(exe))


def test_resolve_editor_cmd_keeps_the_editor_when_the_cmd_name_cannot_be_looked_up(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("UEMCP_EDITOR_CMD", raising=False)
    exe = tmp_path / "UnrealEditor.exe"
    exe.write_text("")
    real_is_file = Path.is_file

    def is_file(self, *args, **kwargs):
        if self.stem.endswith("-Cmd"):
            _raise_name_too_long(self)
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    monkeypatch.setattr(Path, "exists", is_file)
    assert render.resolve_editor_cmd(str(exe)) == str(exe)


def test_collect_output_files_skips_what_it_cannot_read(monkeypatch, tmp_path):
    (tmp_path / "frame.0001.png").write_text("x")
    (tmp_path / "frame.0002.png").write_text("x")
    real_is_file = Path.is_file

    def is_file(self, *args, **kwargs):
        if self.name == "frame.0001.png":
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)
    assert render.collect_output_files(str(tmp_path)) == [str(tmp_path / "frame.0002.png")]


def test_collect_output_files_survives_a_folder_it_cannot_list(monkeypatch, tmp_path):
    def rglob(self, pattern):
        raise OSError(36, "File name too long", str(self))

    monkeypatch.setattr(Path, "rglob", rglob)
    assert render.collect_output_files(str(tmp_path)) == []
