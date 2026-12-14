"""Fuzz targets: one function per kind of input UEMCP did not write.

A target takes raw bytes and returns None when the code handled them as
documented. It raises when it did not: `OracleFailure` for a broken guarantee,
and anything else is an exception class the code under test does not promise.

The same functions are driven three ways: by Atheris (coverage-guided, nightly),
by Hypothesis (random bytes and structured values, in the test suite), and by a
replay of the committed seeds (every pull request). The `check_*` helpers hold
the oracles, so the structured tests can reuse them without going through bytes.
"""

from __future__ import annotations

import ast
import atexit
import contextlib
import http.client
import io
import json
import os
import shutil
import socket
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from pathlib import Path

from uemcp import assets, bridge, remote_exec, render, server, snippets


class OracleFailure(AssertionError):
    """The code returned, but what it returned breaks a guarantee."""


def _expect(condition, message: str) -> None:
    if not condition:
        raise OracleFailure(message)


def _text(raw: bytes) -> str:
    """Bytes as text, keeping every byte: invalid UTF-8 becomes lone surrogates,
    which is also what a JSON `\\ud800` escape turns into."""
    return raw.decode("utf-8", "surrogateescape")


_scratch_root: str | None = None


def scratch() -> Path:
    """A private folder for the targets that touch the file system."""
    global _scratch_root
    if _scratch_root is None:
        _scratch_root = tempfile.mkdtemp(prefix="uemcp-fuzz-")
        atexit.register(shutil.rmtree, _scratch_root, True)
    return Path(_scratch_root)


# ------------------------------------------------------------- protocol ----


def message(data: bytes) -> None:
    """A discovery packet from the network: parsed or dropped, never an error."""
    parsed = remote_exec.parse_message(data)
    if parsed is None:
        return
    _expect(isinstance(parsed, dict), "a parsed message is not a dict")
    _expect(
        parsed.get("version") == remote_exec.PROTOCOL_VERSION
        and parsed.get("magic") == remote_exec.PROTOCOL_MAGIC,
        "a message without the protocol envelope was accepted",
    )
    _expect("source" in parsed and "type" in parsed, "a message with no source or type")
    _expect(repr(remote_exec.parse_message(data)) == repr(parsed), "parsing is not repeatable")
    instance = remote_exec.UnrealInstance.from_pong(parsed, "127.0.0.1")
    for name in ("node_id", "engine_version", "project_name", "project_root", "machine", "user"):
        _expect(isinstance(getattr(instance, name), str), f"instance.{name} is not text")


class FakeSocket:
    """Hands a prepared byte stream to the command channel in chosen pieces."""

    def __init__(self, chunks):
        self._chunks = deque(chunk for chunk in chunks if chunk)
        self.sent = b""

    def settimeout(self, _seconds) -> None:
        pass

    def sendall(self, payload: bytes) -> None:
        self.sent += payload

    def recv(self, size: int, flags: int = 0) -> bytes:
        if flags & socket.MSG_PEEK:
            raise BlockingIOError  # nothing waiting yet: the peer is still there
        if not self._chunks:
            return b""  # the peer closed the connection
        chunk = self._chunks.popleft()
        if len(chunk) > size:
            self._chunks.appendleft(chunk[size:])
        return chunk[:size]

    def close(self) -> None:
        pass


def check_command_result(result) -> None:
    _expect(isinstance(result, remote_exec.CommandResult), "not a CommandResult")
    _expect(type(result.success) is bool, "success is not a bool")
    _expect(isinstance(result.result, str), "result is not text")
    _expect(
        isinstance(result.output, list) and all(isinstance(e, dict) for e in result.output),
        "output is not a list of dicts",
    )
    _expect(isinstance(result.output_text(), str), "output_text is not text")


def run_channel(chunks):
    """Send one command over a fake connection that answers with `chunks`.

    Returns the CommandResult, or None when the channel refused the reply with
    its own error class.
    """
    channel = remote_exec.CommandChannel(FakeSocket(chunks), "node", "remote")
    try:
        result = channel.run_command("pass", timeout=30.0)
    except remote_exec.RemoteExecutionError:
        return None
    check_command_result(result)
    return result


def channel(data: bytes) -> None:
    """The editor's reply on the command channel, arriving in pieces.

    Byte 0 is the piece size (0 means all at once); the rest is the stream.
    Whatever comes back must also be safe to hand to the result parser.
    """
    size, stream = (data[0], data[1:]) if data else (0, b"")
    chunks = [stream] if size == 0 else [stream[i : i + size] for i in range(0, len(stream), size)]
    result = run_channel(chunks)
    if result is None:
        return
    with contextlib.suppress(bridge.UnrealToolError):
        bridge.parse_result(result)


def result(data: bytes) -> None:
    """Text the editor printed, read back as a tool result.

    Byte 0 picks the mode. Even: the text is parsed against the default marker,
    so the JSON path is reached. Odd: the call uses a fresh marker, as a real
    call does, and text that cannot know it must never count as a result.
    """
    mode, text = (data[0], _text(data[1:])) if data else (0, "")
    entries = [{"output": line} for line in text.split("\n")]
    reply = remote_exec.CommandResult(success=True, result="", output=entries)
    if mode % 2 == 0:
        with contextlib.suppress(bridge.UnrealToolError):
            bridge.parse_result(reply)
        return
    marker = bridge.new_marker()
    try:
        bridge.parse_result(reply, marker)
    except bridge.UnrealToolError:
        return
    raise OracleFailure("text without the call's marker was accepted as a result")


# -------------------------------------------------------------- vendors ----

_GOOD_ZIP: bytes | None = None


def good_zip() -> bytes:
    """A small, valid model archive, built in code."""
    global _GOOD_ZIP
    if _GOOD_ZIP is None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("scene.gltf", '{"asset": {"version": "2.0"}}')
            zf.writestr("scene.bin", b"\x00" * 16)
            zf.writestr("textures/base.png", b"\x89PNG\r\n\x1a\n")
        _GOOD_ZIP = buffer.getvalue()
    return _GOOD_ZIP


def _fake_download(url, dest_path):
    assets._require_https(url)
    if str(dest_path).endswith(".zip"):
        Path(dest_path).write_bytes(good_zip())
    else:
        Path(dest_path).write_bytes(b"glTF")
    return dest_path


@contextlib.contextmanager
def vendor_replies(payload: dict):
    """Make every API call answer with `payload`, and keep downloads off the network."""
    saved = (assets._get_json, assets._post_json, assets._download)
    assets._get_json = lambda _url, headers=None: payload
    assets._post_json = lambda _url, _body, headers=None: payload
    assets._download = _fake_download
    try:
        yield
    finally:
        assets._get_json, assets._post_json, assets._download = saved


def _inside(path: str, folder: Path) -> bool:
    real = os.path.realpath(path)
    root = os.path.realpath(folder)
    try:
        return os.path.commonpath([real, root]) == root
    except ValueError:  # on different drives
        return False


PROVIDER_CALLS = ("search", "sketchfab_download", "generate", "status", "meshy_download")


def check_provider(call: str, payload: dict) -> None:
    """Run one provider call against a vendor reply.

    The call returns the documented shape or raises AssetProviderError.
    """
    dest = scratch() / "provider"
    shutil.rmtree(dest, ignore_errors=True)
    try:
        with vendor_replies(payload):
            if call == "search":
                for hit in assets.SketchfabProvider(token="t").search("chair"):
                    row = hit.as_dict()
                    for name in ("uid", "name", "author", "license"):
                        _expect(isinstance(row[name], str), f"hit.{name} is not text")
                    count = row["face_count"]
                    _expect(
                        count is None or (isinstance(count, int) and not isinstance(count, bool)),
                        "hit.face_count is not an int",
                    )
                    _expect(type(row["downloadable"]) is bool, "hit.downloadable is not a bool")
                    json.dumps(row)
            elif call == "sketchfab_download":
                found = assets.SketchfabProvider(token="t").download("abc123", str(dest))
                _expect(_inside(found, dest), "the model file is outside the download folder")
            elif call == "generate":
                task = assets.MeshyProvider(api_key="k").generate("a chair")
                _expect(isinstance(task, str), "the task id is not text")
                _expect(
                    0 < len(task) <= 64 and all(c.isascii() and (c.isalnum() or c in "-_")
                                                for c in task),
                    "the task id is not a plain token",
                )
            elif call == "status":
                info = assets.MeshyProvider(api_key="k").status("abc123")
                _expect(isinstance(info["model_urls"], dict), "model_urls is not a mapping")
                json.dumps(info)
            elif call == "meshy_download":
                found = assets.MeshyProvider(api_key="k").download("abc123", str(dest))
                _expect(_inside(found, dest), "the model file is outside the download folder")
            else:
                raise ValueError(call)
    except assets.AssetProviderError:
        pass


def provider(data: bytes) -> None:
    """A vendor's API reply. Byte 0 picks the call; the rest is the response body."""
    call = PROVIDER_CALLS[data[0] % len(PROVIDER_CALLS)] if data else PROVIDER_CALLS[0]
    try:
        payload = assets._read_json(io.BytesIO(data[1:]), assets._TimeLimit(60.0))
    except assets.AssetProviderError:
        return
    _expect(isinstance(payload, dict), "an API reply that is not an object was accepted")
    check_provider(call, payload)


def check_archive(blob: bytes) -> None:
    """Unpack a downloaded archive.

    Returns a model file inside the destination, or raises AssetProviderError,
    and writes nothing outside the destination either way.
    """
    root = scratch() / "archive"
    box = root / "a" / "b" / "c"
    shutil.rmtree(root, ignore_errors=True)
    box.mkdir(parents=True)
    archive_path = box / "in.zip"
    archive_path.write_bytes(blob)
    dest = box / "out"
    try:
        found = assets._extract_model(str(archive_path), str(dest))
    except assets.AssetProviderError:
        found = None
    if found is not None:
        _expect(os.path.isfile(found), "the reported model file does not exist")
        _expect(_inside(found, dest / "model"), "the model file is outside the unpack folder")
        _expect(
            os.path.splitext(found)[1].lower() in assets._MODEL_EXTS,
            "the reported file is not a model",
        )
    # Four levels of folder that must each hold exactly what was put there.
    _expect(set(os.listdir(root)) == {"a"}, "the archive wrote above its folder")
    _expect(set(os.listdir(root / "a")) == {"b"}, "the archive wrote above its folder")
    _expect(set(os.listdir(root / "a" / "b")) == {"c"}, "the archive wrote above its folder")
    _expect(set(os.listdir(box)) <= {"in.zip", "out"}, "the archive wrote beside its folder")
    if dest.is_dir():
        _expect(set(os.listdir(dest)) <= {"model"}, "the archive wrote outside model/")


def archive(data: bytes) -> None:
    """A downloaded model archive: the bytes are the zip file."""
    check_archive(data)


SECRET = "s3cr3t-signature-value"


def check_url_text(text: str) -> None:
    """Text that may hold URLs, on its way into an error message."""
    cleaned = assets._safe_text(text)
    _expect(isinstance(cleaned, str), "cleaned text is not text")
    for match in assets._URL_IN_TEXT.finditer(cleaned):
        _expect(
            "?" not in match.group(0) and "#" not in match.group(0),
            "a URL kept its query string",
        )
    try:
        assets._require_https(text)
    except assets.AssetProviderError:
        pass
    else:
        _expect(_scheme(text) == "https", "a URL that is not https was accepted")
        _expect("?" not in assets._public_url(text), "the public form of a URL kept its query")
    try:
        accepted = assets._check_id(text, "id")
    except assets.AssetProviderError:
        pass
    else:
        _expect(
            accepted == text and 0 < len(text) <= 64
            and all(c.isascii() and (c.isalnum() or c in "-_") for c in text),
            "an id that is not a plain token was accepted",
        )


_C0_OR_SPACE = "".join(chr(code) for code in range(0x21))


def _scheme(url: str) -> str:
    """The scheme as a browser or urllib reads it: leading control characters and
    spaces dropped, and tab, CR and LF dropped wherever they are."""
    url = url.lstrip(_C0_OR_SPACE)
    for char in "\t\r\n":
        url = url.replace(char, "")
    return url.partition(":")[0].lower()


def check_url_secret(prefix: str, suffix: str) -> None:
    """A signed download link inside any surrounding text never keeps its signature."""
    link = f"https://cdn.example/file.zip?sig={SECRET}"
    _expect(
        SECRET not in assets._safe_text(f"{prefix}{link}{suffix}"),
        "a signed URL kept its signature in error text",
    )


def urls(data: bytes) -> None:
    """URLs and ids from vendor replies, and the error text that quotes them."""
    text = _text(data)
    check_url_text(text)
    half = len(text) // 2
    check_url_secret(text[:half], text[half:])


_API_URL = "https://api.example.com/v3/models/abc/download"
_API_HOST = "api.example.com"


class _CapturingOpener:
    """Stands in for the opener a redirect handler belongs to."""

    def __init__(self):
        self.request = None

    def open(self, request, timeout=None):
        self.request = request
        return None


def check_redirect(location: str) -> None:
    """Follow a redirect to `location`.

    The request that goes out is https, and keeps the API token only for the
    host that was asked. Otherwise the redirect is refused with an HTTP or
    provider error.
    """
    handler = assets._SafeRedirectHandler()
    opener = _CapturingOpener()
    handler.parent = opener
    request = urllib.request.Request(_API_URL, headers={"Authorization": "Token secret"})
    request.timeout = 5.0
    headers = http.client.HTTPMessage()
    headers["Location"] = location
    try:
        handler.http_error_302(request, io.BytesIO(b""), 302, "Found", headers)
    except (urllib.error.HTTPError, assets.AssetProviderError):
        return
    followed = opener.request
    _expect(followed is not None, "the redirect was neither followed nor refused")
    _expect(
        urllib.parse.urlsplit(followed.full_url).scheme.lower() == "https",
        "a redirect away from https was followed",
    )
    if urllib.parse.urlsplit(followed.full_url).netloc.lower() != _API_HOST:
        carried = [*followed.headers, *followed.unredirected_hdrs]
        _expect(
            not any(name.lower() == "authorization" for name in carried),
            "the API token was sent to another host",
        )


def redirect(data: bytes) -> None:
    """A Location header from a vendor: header bytes are Latin-1 and hold no line break."""
    location = data.decode("latin-1").replace("\r", "").replace("\n", "")
    check_redirect(location)


# ---------------------------------------------------------------- paths ----


def _is_share(text: str) -> bool:
    return len(text) >= 2 and text[0] in "\\/" and text[1] in "\\/"


def check_reported_paths(text: str) -> None:
    """A path the editor reported: refused with the documented error, or safe."""
    _expect(render.is_network_path(text) == _is_share(text), "network path test disagrees")
    for check in (
        render.check_editor_exe,
        render.check_project_file,
        render.check_project_dir,
        server._screenshot_dir,
    ):
        try:
            check(text)
        except RuntimeError:
            continue
        _expect(not _is_share(text), f"{check.__name__} accepted a network share")
        _expect(Path(text).is_absolute(), f"{check.__name__} accepted a relative path")
        if check is server._screenshot_dir:
            parts = [part.lower() for part in Path(text).parts]
            _expect(".." not in parts, "a screenshot folder with '..' was accepted")
            _expect(
                any(a == "saved" and b == "screenshots"
                    for a, b in zip(parts, parts[1:], strict=False)),
                "a screenshot folder outside Saved/Screenshots was accepted",
            )
    try:
        render.validate_reported_path(text, "map")
    except ValueError:
        pass
    else:
        _expect(
            text.startswith("/") and not any(c.isspace() or c in "\"'\x00" for c in text),
            "an object path that could split a command line was accepted",
        )
    try:
        render.validate_object_path(text, "sequence")
    except ValueError:
        pass
    else:
        _expect(
            text.startswith("/") and all(c.isascii() and (c.isalnum() or c in "_./")
                                         for c in text),
            "a content path with unexpected characters was accepted",
        )
        render.validate_reported_path(render.to_object_path(text), "sequence")
    try:
        classes = render.resolve_output_classes(text)
    except ValueError:
        pass
    else:
        _expect(all(isinstance(name, str) for name in classes), "an output class is not text")


def check_output_dir(output_dir: str, project_dir: str) -> None:
    """A render folder is refused with ValueError, or lies inside <project>/Saved."""
    try:
        accepted = render.check_output_dir(output_dir, project_dir)
    except ValueError:
        return
    if os.environ.get("UEMCP_RENDER_ROOTS"):
        return  # other roots are allowed here, so there is nothing to compare with
    _expect(not _is_share(output_dir), "a render folder on a network share was accepted")
    _expect(
        _inside(accepted, Path(project_dir) / "Saved"),
        "a render folder outside the project's Saved folder was accepted",
    )


def paths(data: bytes) -> None:
    """Paths reported by the editor or chosen by the caller.

    The whole text goes through every path check. The first line is also tried
    as a render folder: against a real project folder, and against the second
    line when that passes as a project folder.
    """
    text = _text(data)
    check_reported_paths(text)
    first, _, second = text.partition("\n")
    project = scratch() / "project"
    (project / "Saved").mkdir(parents=True, exist_ok=True)
    check_output_dir(first, str(project))
    check_output_dir(str(project / "Saved" / first), str(project))
    try:
        render.check_project_dir(second)
    except RuntimeError:
        return
    check_output_dir(first, second)


# ------------------------------------------------------------- snippets ----

# One letter per parameter:
#   s text            o text or None     i int         b bool
#   v 3 floats/None   V 3 floats         f float/None  n int or None
#   j any JSON value  J list of JSON values
#   l list of text or None               k list of text
#   d dict or None    r [w, h] or None
SNIPPET_SPECS = (
    (snippets.build_console_command, "s"),
    (snippets.build_list_actors, "ooi"),
    (snippets.build_spawn_actor, "sVVvo"),
    (snippets.build_destroy_actor, "s"),
    (snippets.build_set_actor_transform, "svvv"),
    (snippets.build_set_actor_property, "ssj"),
    (snippets.build_get_actor, "s"),
    (snippets.build_batch_edit, "Joolibb"),
    (snippets.build_search_assets, "sooi"),
    (snippets.build_asset_info, "s"),
    (snippets.build_import_asset, "ss"),
    (snippets.build_create_folder, "s"),
    (snippets.build_duplicate_asset, "ss"),
    (snippets.build_delete_asset, "s"),
    (snippets.build_create_material, "ssvffv"),
    (snippets.build_create_material_instance, "sssddd"),
    (snippets.build_assign_material, "ssi"),
    (snippets.build_create_blueprint, "sss"),
    (snippets.build_add_component, "sso"),
    (snippets.build_set_blueprint_default, "ssj"),
    (snippets.build_open_level, "s"),
    (snippets.build_new_level, "so"),
    (snippets.build_set_camera, "VV"),
    (snippets.build_focus_actor, "s"),
    (snippets.build_screenshot, "ii"),
    (snippets.build_render_sequence, "ssksrnnnoo"),
    (snippets.build_save_render_config, "sskrnnn"),
)


def _placeholders(value, names: dict):
    """The same value with every piece of text swapped for a harmless stand-in.

    Equal texts get equal stand-ins and the empty text stays empty, so dict sizes
    and the builders' own `if label:` tests come out the same.
    """
    if isinstance(value, str):
        if not value:
            return value
        return names.setdefault(value, f"x{len(names)}")
    if isinstance(value, list):
        return [_placeholders(item, names) for item in value]
    if isinstance(value, dict):
        return {_placeholders(k, names): _placeholders(v, names) for k, v in value.items()}
    return value


class _BlankText(ast.NodeTransformer):
    def visit_Constant(self, node):
        if isinstance(node.value, str):
            return ast.copy_location(ast.Constant(value=""), node)
        return node


def _shape(source: str) -> str:
    """The syntax tree of a snippet with the contents of its string literals removed."""
    return ast.dump(_BlankText().visit(ast.parse(source)))


def check_snippet(builder, args: list) -> None:
    """Build a snippet from `args`.

    It compiles inside the harness, and its code is the same as with harmless
    text in place of every string: an argument can change what a string literal
    holds and nothing else.
    """
    body = bridge.wrap_body(builder(*args))
    compile(body, "<snippet>", "exec")
    harmless = bridge.wrap_body(builder(*_placeholders(args, {})))
    _expect(_shape(body) == _shape(harmless), f"{builder.__name__}: an argument changed the code")


_VECTORS = (None, [0.0, 0.0, 0.0], [1.5, -2.25, 1e6], [-0.0, 3.0, 1e-9])


def _json_or_text(piece: str):
    """A JSON value when the text is one a client could send, else the text itself."""
    try:
        value = json.loads(piece)
    except (ValueError, RecursionError):
        return piece
    return value if _plain_json(value, 8) else piece


def _plain_json(value, depth: int) -> bool:
    """Real JSON, nested no deeper than a tool argument is: Python's parser also
    lets inf and nan through, and they are not JSON."""
    if isinstance(value, float):
        return value == value and value not in (float("inf"), float("-inf"))
    if isinstance(value, (list, dict)):
        items = value.values() if isinstance(value, dict) else value
        return depth > 0 and all(_plain_json(item, depth - 1) for item in items)
    return True


def snippet_args(spec: str, pieces: list[str], picks: bytes) -> list:
    """Turn fuzz input into arguments for one builder.

    `pieces` supplies the text and `picks` the small choices (None or not,
    which vector, which number), each used in turn and repeated when short.
    """
    texts = iter(pieces * (len(spec) + 1) if pieces else [""] * (len(spec) + 1))
    picks = picks or b"\x00"
    args = []
    for position, kind in enumerate(spec):
        pick = picks[position % len(picks)]
        if kind == "s":
            args.append(next(texts))
        elif kind == "o":
            args.append(None if pick % 4 == 0 else next(texts))
        elif kind == "i":
            args.append(pick)
        elif kind == "n":
            args.append(None if pick % 2 == 0 else pick)
        elif kind == "b":
            args.append(pick % 2 == 1)
        elif kind == "v":
            args.append(_VECTORS[pick % len(_VECTORS)])
        elif kind == "V":
            args.append(_VECTORS[1 + pick % (len(_VECTORS) - 1)])
        elif kind == "f":
            args.append(None if pick % 3 == 0 else pick / 255.0)
        elif kind == "j":
            args.append(_json_or_text(next(texts)))
        elif kind == "J":
            value = _json_or_text(next(texts))
            args.append(value if isinstance(value, list) else [value])
        elif kind == "l":
            args.append(None if pick % 3 == 0 else [next(texts), next(texts)])
        elif kind == "k":
            args.append([next(texts)])
        elif kind == "d":
            args.append(None if pick % 3 == 0 else {next(texts): pick / 10.0})
        elif kind == "r":
            args.append(None if pick % 2 == 0 else [1 + pick, 1 + pick * 2])
        else:
            raise ValueError(kind)
    return args


def snippet(data: bytes) -> None:
    """Tool arguments on their way into editor code.

    Byte 0 picks the builder. The rest is split on 0x1F: the first piece holds
    the small choices and the others are the text arguments.
    """
    builder, spec = SNIPPET_SPECS[data[0] % len(SNIPPET_SPECS)] if data else SNIPPET_SPECS[0]
    picks, *pieces = data[1:].split(b"\x1f")
    check_snippet(builder, snippet_args(spec, [_text(p) for p in pieces], picks))


TARGETS = {
    "message": message,
    "channel": channel,
    "result": result,
    "provider": provider,
    "archive": archive,
    "urls": urls,
    "redirect": redirect,
    "paths": paths,
    "snippet": snippet,
}
