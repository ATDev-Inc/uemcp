"""Headless Movie Render Queue: format mapping and the offscreen render process.

The in-editor render path lives in `snippets.build_render_sequence`. This module
owns the local-process side: choosing the editor command-line executable,
building the argument list, running it, and collecting the produced files. The
command builder and format mapping are pure functions so they can be unit-tested
without launching Unreal.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

# Unreal content/object paths: /Game/.../Asset(.Asset). Restricting to this shape
# keeps tool-supplied paths out of the UnrealEditor-Cmd switch space (the engine
# rebuilds and re-tokenizes its command line on whitespace, so a space plus a
# leading dash inside one argv element would become a new switch).
_OBJECT_PATH = re.compile(r"/[A-Za-z0-9_./]+")

# What a real Unreal editor binary is called: UnrealEditor, UnrealEditor-Cmd, and
# the build-configuration variants such as UnrealEditor-Win64-DebugGame-Cmd.
_EDITOR_NAME = re.compile(r"UnrealEditor(-[A-Za-z0-9]+)*", re.IGNORECASE)

# File extensions an editor binary can have. On Windows only .exe: a .bat or .cmd
# named like the editor would be run through cmd.exe, which re-reads its arguments.
_EDITOR_SUFFIXES = (".exe",) if os.name == "nt" else ("", ".exe")

# Object paths the editor itself reports (the open level, a config it just saved).
# Asset names may legitimately hold '-' and non-ASCII letters, so this is wider
# than _OBJECT_PATH, but it still admits no whitespace and no quote, and the
# value must start with '/', so it cannot become a switch of its own.
_REPORTED_PATH = re.compile(r"/[\w./-]+")

# Kept out of the environment of the editor process a headless render starts. The
# project it loads can run its own startup scripts, and they have no use for these.
_SECRET_ENV = ("SKETCHFAB_API_TOKEN", "MESHY_API_KEY")

# output_format -> the unreal output-setting class(es) added to a Movie Pipeline
# config. mp4 has no built-in output node: it renders PNG frames and runs the
# project's configured command-line (ffmpeg) encoder over them.
FORMAT_SETTINGS = {
    "png": ["MoviePipelineImageSequenceOutput_PNG"],
    "jpg": ["MoviePipelineImageSequenceOutput_JPG"],
    "jpeg": ["MoviePipelineImageSequenceOutput_JPG"],
    "bmp": ["MoviePipelineImageSequenceOutput_BMP"],
    "exr": ["MoviePipelineImageSequenceOutput_EXR"],
    "prores": ["MoviePipelineAppleProResOutput"],
    "mp4": ["MoviePipelineImageSequenceOutput_PNG", "MoviePipelineCommandLineEncoder"],
}

VIDEO_FORMATS = {"prores", "mp4"}


def resolve_output_classes(output_format: str) -> list[str]:
    """Map an output_format to the unreal output-setting class names to add."""
    key = output_format.lower().lstrip(".")
    try:
        return list(FORMAT_SETTINGS[key])
    except KeyError:
        raise ValueError(
            f"Unknown output_format {output_format!r}; expected one of: "
            f"{', '.join(sorted(FORMAT_SETTINGS))}"
        ) from None


def resolve_editor_cmd(editor_exe: str | None) -> str:
    """Pick the editor command-line exe: UEMCP_EDITOR_CMD, else derive from editor_exe.

    `editor_exe` is the running editor's `sys.executable` (typically
    .../Binaries/Win64/UnrealEditor.exe); the headless renderer prefers the
    sibling UnrealEditor-Cmd variant when it exists.

    The editor-reported path is checked before use (see `check_editor_exe`);
    UEMCP_EDITOR_CMD is the operator's own setting and is used as given.
    """
    override = os.environ.get("UEMCP_EDITOR_CMD")
    if override:
        return override
    if not editor_exe:
        raise RuntimeError(
            "Cannot locate the Unreal editor executable for a headless render. "
            "Set UEMCP_EDITOR_CMD to the path of UnrealEditor-Cmd."
        )
    # Check the reported path before anything touches the filesystem with it: even
    # an existence test on a network share reaches out to the host it names.
    path = Path(check_editor_exe(editor_exe))
    if path.stem.endswith("-Cmd"):
        return str(path)
    cmd = path.with_name(path.stem + "-Cmd" + path.suffix)
    return check_editor_exe(str(cmd)) if _is_file(cmd) else str(path)


def is_network_path(value: str) -> bool:
    """True for a UNC-style path. Windows accepts either slash in either of the
    two leading positions, so all four combinations name a network share."""
    return len(value) >= 2 and value[0] in "\\/" and value[1] in "\\/"


def _is_file(path: Path) -> bool:
    """Whether the path is an existing file; a name the file system cannot look up is not.

    ``Path.is_file`` answers False for a missing file but raises for other
    failures, such as a name longer than the file system allows (Linux, macOS)
    or a folder that may not be read. The paths tested here come from the editor.
    """
    try:
        return path.is_file()
    except (OSError, ValueError):
        return False


def check_editor_exe(value: str) -> str:
    """Accept an editor-reported executable only if it is a local Unreal editor binary.

    The path comes back over the remote execution channel, which cannot prove the
    peer is a real editor, and it is about to be launched on this machine. So it
    must be an absolute path on a local drive, exist, and be named like an Unreal
    editor binary (not a script). Anything else has to be configured explicitly
    with UEMCP_EDITOR_CMD.
    """
    path = Path(value)
    if (
        is_network_path(value)
        or not path.is_absolute()
        or not _EDITOR_NAME.fullmatch(path.stem)
        or path.suffix.lower() not in _EDITOR_SUFFIXES
        or not _is_file(path)
    ):
        raise RuntimeError(
            f"Refusing to launch {value!r} for a headless render: it is not a local "
            "Unreal editor executable. Set UEMCP_EDITOR_CMD to the path of "
            "UnrealEditor-Cmd to choose one explicitly."
        )
    return str(path)


def check_project_file(value: str) -> str:
    """Accept an editor-reported project file only if it is a local .uproject.

    Launching the editor on a project runs that project's startup code, so a
    project on a network share named by an untrusted peer is as dangerous as an
    executable from one.
    """
    path = Path(value)
    if (
        is_network_path(value)
        or not path.is_absolute()
        or path.suffix.lower() != ".uproject"
        or not _is_file(path)
    ):
        raise RuntimeError(
            f"Refusing to render project {value!r}: expected an existing .uproject "
            "file on a local drive (map a drive letter for a project on a share)."
        )
    return str(path)


def check_project_dir(value: str) -> str:
    """Accept the editor-reported project folder only if it is a local absolute path.

    Render output, the completion marker and the file listing all hang off this
    folder, so a peer must not be able to point it at a network share.
    """
    if not isinstance(value, str) or is_network_path(value) or not Path(value).is_absolute():
        raise RuntimeError(
            f"Unexpected project folder reported by the editor: {value!r} (expected an "
            "absolute path on a local drive; map a drive letter for a project on a share)."
        )
    return value


def validate_reported_path(value: str, kind: str) -> str:
    """Check an object path the editor reported before it goes on a command line."""
    if not isinstance(value, str) or not _REPORTED_PATH.fullmatch(value):
        raise ValueError(
            f"Invalid {kind} {value!r}: expected an Unreal object path with no "
            "spaces or quotes."
        )
    return value


def check_output_dir(output_dir: str, project_dir: str) -> str:
    """Keep a caller-chosen render folder inside the project's Saved tree.

    Other folders are allowed only when listed in UEMCP_RENDER_ROOTS (separated by
    the OS path separator). Returns the folder as an absolute, normalised path.
    """
    if not Path(output_dir).is_absolute():
        raise ValueError(f"output_dir must be an absolute path, got {output_dir!r}")
    normalised = os.path.abspath(output_dir)
    extra = [r for r in os.environ.get("UEMCP_RENDER_ROOTS", "").split(os.pathsep) if r]
    outside = ValueError(
        f"output_dir {output_dir!r} is outside the project's Saved folder. Render there, "
        "or add the folder to UEMCP_RENDER_ROOTS to allow it."
    )
    # Resolving a path on a share makes Windows connect to that server, sign-in
    # included, and wait for it. So a share is refused on its name alone, before
    # anything looks at it, unless UEMCP_RENDER_ROOTS already names it.
    if is_network_path(output_dir) and not any(
        is_network_path(root) and _is_under(normalised, os.path.abspath(root)) for root in extra
    ):
        raise outside
    try:
        target = Path(normalised).resolve()
    except OSError as exc:  # a name the file system cannot represent
        raise ValueError(f"output_dir {output_dir!r} is not a usable path: {exc}") from exc
    roots = [Path(project_dir) / "Saved"] + [Path(r) for r in extra]
    for root in roots:
        try:
            target.relative_to(root.resolve())
        except (ValueError, OSError):
            continue
        return normalised
    raise outside


def _is_under(path: str, root: str) -> bool:
    """Is `path` the folder `root` or inside it, going by the names alone?"""
    path, root = os.path.normcase(path), os.path.normcase(root).rstrip("\\/")
    return path == root or path.startswith((root + "\\", root + "/"))


def validate_object_path(value: str, kind: str) -> str:
    """Reject content paths that could inject extra UnrealEditor-Cmd switches.

    Returns the value unchanged when it is a well-formed /Game/... content path;
    raises ValueError otherwise (which also catches typos early).
    """
    if not isinstance(value, str) or not _OBJECT_PATH.fullmatch(value):
        raise ValueError(
            f"Invalid {kind} {value!r}: expected a /Game/... content path "
            "(letters, digits, '_', '.', '/' only)."
        )
    return value


def to_object_path(asset_path: str) -> str:
    """Turn a content path (/Game/X/Cfg) into an object path (/Game/X/Cfg.Cfg)."""
    package = asset_path.split(".")[0]
    name = package.rstrip("/").rsplit("/", 1)[-1]
    return f"{package}.{name}"


def build_headless_command(
    editor_cmd: str,
    uproject: str,
    map_package: str,
    sequence_object: str,
    config_object: str,
    resolution,
) -> list[str]:
    """Build the UnrealEditor-Cmd argument list for an offscreen MRQ render.

    Uses the single-sequence form: the map is positional, the sequence is passed
    with -LevelSequence, and -MoviePipelineConfig points at a config preset.
    """
    res = [int(v) for v in (resolution or [1920, 1080])]
    return [
        editor_cmd,
        uproject,
        map_package,
        "-game",
        "-NoSplash",
        "-RenderOffscreen",
        "-Unattended",
        "-windowed",
        f"-resx={res[0]}",
        f"-resy={res[1]}",
        "-NoLoadingScreen",
        f"-LevelSequence={sequence_object}",
        f"-MoviePipelineConfig={config_object}",
    ]


def collect_output_files(output_dir: str | None, since: float | None = None) -> list[str]:
    """List files under output_dir, optionally only those modified since a time."""
    if not output_dir:
        return []
    base = Path(output_dir)
    files = []
    try:
        for path in base.rglob("*"):
            try:
                if path.is_file() and (since is None or path.stat().st_mtime >= since):
                    files.append(str(path))
            except (OSError, ValueError):
                continue  # removed since it was listed, or not readable
    except (OSError, ValueError):
        pass  # the folder is missing or cannot be listed: report what was found
    return sorted(files)


def run_headless(
    editor_cmd: str,
    uproject: str,
    map_package: str,
    sequence_object: str,
    config_object: str,
    resolution,
    output_dir: str | None,
    timeout: float,
) -> dict:
    """Run the offscreen render to completion and return its result."""
    command = build_headless_command(
        editor_cmd, uproject, map_package, sequence_object, config_object, resolution
    )
    env = {k: v for k, v in os.environ.items() if k.upper() not in _SECRET_ENV}
    proc = subprocess.run(
        command, capture_output=True, text=True, errors="replace", timeout=timeout, env=env
    )
    log = (proc.stdout or "") + (proc.stderr or "")
    return {
        "exit_code": proc.returncode,
        "command": command,
        "files": collect_output_files(output_dir),
        "log_tail": log[-4000:],
    }
