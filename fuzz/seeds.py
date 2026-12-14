"""Seed inputs for every target, built in code.

Nothing here is a file of unknown origin: each seed is written out below, so the
corpus is reproducible and anyone can read what it holds. Add a seed whenever a
finding is fixed, next to the unit test that carries the same input.
"""

from __future__ import annotations

import io
import json
import warnings
import zipfile

from fuzz.targets import PROVIDER_CALLS, SNIPPET_SPECS, good_zip

_SENTINEL = "__UEMCP_RESULT__"


def _packet(kind: str, data=None, **extra) -> bytes:
    body = {"version": 1, "magic": "ue_py", "source": "EDITOR-NODE", "type": kind, **extra}
    if data is not None:
        body["data"] = data
    return json.dumps(body).encode()


def _reply(payload: dict) -> bytes:
    line = _SENTINEL + json.dumps(payload)
    data = {"success": True, "result": "None", "output": [{"type": "Info", "output": line}]}
    return _packet("command_result", data)


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # two names that normalise to one
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in members.items():
                zf.writestr(zipfile.ZipInfo(name), content)
    return buffer.getvalue()


def _relabelled(blob: bytes, method: int | None = None, flags: int | None = None) -> bytes:
    """A zip with every member's compression method or flag bits overwritten."""
    data = bytearray(blob)
    for signature, flag_at, method_at in ((b"PK\x03\x04", 6, 8), (b"PK\x01\x02", 8, 10)):
        start = data.find(signature)
        while start >= 0:
            if flags is not None:
                data[start + flag_at : start + flag_at + 2] = flags.to_bytes(2, "little")
            if method is not None:
                data[start + method_at : start + method_at + 2] = method.to_bytes(2, "little")
            start = data.find(signature, start + 4)
    return bytes(data)


UNSUPPORTED_ZIP = _relabelled(good_zip(), method=99)  # a method zipfile does not have
ENCRYPTED_ZIP = _relabelled(good_zip(), flags=1)  # members marked as password protected


def _call(name: str, payload) -> bytes:
    return bytes([PROVIDER_CALLS.index(name)]) + json.dumps(payload).encode()


_PONG = _packet(
    "pong",
    {
        "engine_version": "5.8.4",
        "project_name": "Demo",
        "project_root": "C:/Projects/Demo/",
        "machine": "WORKSTATION",
        "user": "dev",
    },
)
_OK = _reply({"ok": True, "data": {"actors": ["Cube", "Light"], "count": 2}})
_FAILED = _reply({"ok": False, "error": "RuntimeError: No actor", "traceback": "Traceback..."})

_HOSTILE_TEXT = (
    "Cube",
    "/Game/Props/SM_Chair",
    "'); import os; os.system('calc') #",
    '"""\n__import__("os").system("calc")\n"""',
    "back\\slash\\",
    "line one\nline two\r\n\ttabbed",
    "{name} %s %(x)s {{}}",
    '{"op": "set_property", "property": "intensity", "value": [1, "two", null, true]}',
    '[{"op": "destroy"}, {"op": "set_material", "material": "/Game/M_Red"}]',
    "\ud800 lone surrogate \udfff".encode("utf-8", "surrogatepass").decode(
        "utf-8", "surrogateescape"
    ),
    "",
)


def _snippet_seeds() -> list[bytes]:
    texts = [text.encode("utf-8", "surrogateescape") for text in _HOSTILE_TEXT]
    seeds = []
    for index in range(len(SNIPPET_SPECS)):
        picks = bytes([1 + index, 2, 3, 5, 7, 11, 13])
        start = index % len(texts)
        pieces = texts[start:] + texts[:start]
        seeds.append(bytes([index]) + picks + b"\x1f" + b"\x1f".join(pieces))
    return seeds


SEEDS: dict[str, list[bytes]] = {
    "message": [
        _PONG,
        _packet("ping"),
        _packet("pong", dest="OTHER-NODE"),
        _packet("pong", "not a mapping"),
        json.dumps({"version": 2, "magic": "ue_py", "source": "x", "type": "pong"}).encode(),
        json.dumps({"version": 1, "magic": "ue_py", "source": {"a": 1}, "type": 7}).encode(),
        b"[1, 2, 3]",
        b"not json",
        b"\xff\xfe\x00",
        b"[" * 2000 + b"]" * 2000,
        b"",
    ],
    "channel": [
        b"\x00" + _OK,
        b"\x01" + _OK,
        b"\x07" + _FAILED,
        b"\x00" + _PONG + _OK,
        b"\x00" + _OK[:-9],
        b"\x00" + _packet("command_result", {"success": 1, "result": 5, "output": "text"}),
        b"\x00" + _packet("command_result", {"output": [1, None, {"output": 3}, {"x": "y"}]}),
        b"\x00" + _packet("command_result", [1, 2]),
        b"\x00" + b"{" * 3000 + b"}" * 3000,
        b"\x03}}}}}}",
        b"\x00",
    ],
    "result": [
        b"\x00" + _SENTINEL.encode() + b'{"ok": true, "data": {"a": [1, 2]}}',
        b"\x00" + _SENTINEL.encode() + b'{"ok": false, "error": "boom", "traceback": "tb"}',
        b"\x00log line\n" + _SENTINEL.encode() + b'{"ok": true, "data": null}\ntrailing',
        b"\x00" + _SENTINEL.encode() + b"[1, 2]",
        b"\x00" + _SENTINEL.encode() + b"{not json",
        b"\x00" + _SENTINEL.encode() + b"[" * 3000,
        b"\x00no marker here",
        b"\x01" + _SENTINEL.encode() + b'{"ok": true, "data": "forged"}',
        b"\x01" + _SENTINEL.encode() + b'0123456789abcdef__{"ok": true, "data": "forged"}',
        b"\x01",
    ],
    "provider": [
        _call(
            "search",
            {
                "results": [
                    {
                        "uid": "abc123",
                        "name": "Chair",
                        "user": {"displayName": "Artist", "username": "artist"},
                        "license": {"label": "CC Attribution"},
                        "faceCount": 1200,
                        "isDownloadable": True,
                    },
                    {"uid": "def456"},
                ]
            },
        ),
        _call("search", {"results": {"uid": "abc"}}),
        _call("search", {"results": [5, "text", None, ["list"]]}),
        _call("search", {"results": 7}),
        _call("search", {"results": [{"uid": {"a": 1}, "name": 5, "user": "x", "license": []}]}),
        _call("search", {"results": [{"faceCount": "many", "isDownloadable": "yes"}]}),
        _call("sketchfab_download", {"gltf": {"url": "https://cdn.example/m.zip?sig=abc"}}),
        _call("sketchfab_download", {"gltf": {"url": "file:///etc/passwd"}}),
        _call("sketchfab_download", {"gltf": {"url": ["https://cdn.example/m.zip"]}}),
        _call("sketchfab_download", {"gltf": "https://cdn.example/m.zip"}),
        _call("generate", {"result": "0190abcd-task_1"}),
        _call("generate", {"id": 12345}),
        _call("generate", {"result": "../../etc/passwd"}),
        _call("generate", {"result": {"id": "abc"}}),
        _call("generate", {"message": "quota exceeded"}),
        _call("status", {"status": "IN_PROGRESS", "progress": 40, "model_urls": None}),
        _call("status", {"status": ["x"], "progress": {"a": 1}, "model_urls": "text"}),
        _call(
            "meshy_download",
            {"status": "SUCCEEDED", "progress": 100,
             "model_urls": {"glb": "https://assets.example/model.glb?Expires=1"}},
        ),
        _call("meshy_download", {"status": "SUCCEEDED", "model_urls": {"glb": "http://x/m.glb"}}),
        _call("meshy_download", {"status": "SUCCEEDED", "model_urls": {"glb": 5}}),
        _call("meshy_download", {"status": "FAILED", "progress": "n/a"}),
        b"\x00[1, 2, 3]",
        b"\x00" + b"[" * 3000,
        b"\x00\xff\xfe",
    ],
    "archive": [
        good_zip(),
        good_zip()[:-12],
        good_zip()[:40],
        _zip({"../evil.gltf": b"{}", "model.glb": b"glTF"}),
        _zip({"../../../../evil.gltf": b"{}"}),
        _zip({"/abs/evil.gltf": b"{}"}),
        _zip({"C:\\abs\\evil.gltf": b"{}", "a\\..\\..\\b.obj": b"o"}),
        _zip({"readme.txt": b"no model here"}),
        _zip({"deep/er/still/Model.FBX": b"fbx", "CON.gltf": b"{}", "a:b.obj": b"o"}),
        _zip({}),
        UNSUPPORTED_ZIP,
        ENCRYPTED_ZIP,
        b"PK\x05\x06" + b"\x00" * 18,
        b"not a zip",
        b"",
    ],
    "urls": [
        b"https://cdn.example/file.zip?X-Amz-Signature=abc123&Expires=1",
        b"Download failed from https://cdn.example/a.zip?sig=abc: timed out",
        b"redirect to 'http://evil.example/x?token=1' refused <https://a.example/b?c=d#e>",
        b"http://plain.example/",
        b"file:///etc/passwd",
        b"HTTPS://UPPER.example/?q=1",
        b" \thttps://spaced.example/",
        b"ht\ttps://tabbed.example/",
        b"https://[::1",
        b"x://[y?z",
        b"abc_DEF-123",
        b"abc/def",
        b"a" * 65,
        b"",
    ],
    "redirect": [
        b"https://cdn.example/file.zip?sig=abc",
        b"https://api.example.com/v3/other",
        b"/v3/relative/path",
        b"//evil.example/x",
        b"http://evil.example/",
        b"ftp://evil.example/x",
        b"file:///etc/passwd",
        b"https://api.example.com@evil.example/",
        b"https://api.example.com:443/x",
        b"https://API.EXAMPLE.COM/x",
        b"https://[::1",
        b"https://\xe9vil.example/ space",
        b"",
    ],
    "paths": [
        b"C:\\Projects\\Demo\\Saved\\Screenshots\\Windows",
        b"/home/dev/Demo/Saved/Screenshots/Linux",
        b"C:\\Projects\\Demo\\Saved\\Screenshots\\..\\..\\..\\Windows",
        b"\\\\server\\share\\Demo\\Saved\\Screenshots",
        b"//server/share/Demo",
        b"\\/server/share",
        b"C:\\Program Files\\Epic Games\\UE_5.8\\Engine\\Binaries\\Win64\\UnrealEditor-Cmd.exe",
        b"C:\\Projects\\Demo\\Demo.uproject",
        b"/Game/Maps/Main",
        b"/Game/Cinematics/Shot.Shot",
        b"/Game/Maps/Main -ExecCmds=quit",
        b'/Game/Maps/"Main"',
        b"png",
        b".JPG",
        b"renders/out\nC:\\Projects\\Demo",
        b"..\\..\\outside\n/home/dev/Demo",
        # A name longer than the file system allows: Path.is_file raises on Linux.
        b"/" + b"\x9c" * 300 + b".uproject",
        b"/" + b"a" * 300 + b"/UnrealEditor",
        b"C:\\" + b"a" * 300 + b".uproject",
        b"Movies\\..\\..\\..\\outside",
        b"nul\x00byte",
        b':\xa2:\xa2""\xa2:\xa2""',
        b"\\\\192.0.2.1\\share\\renders",
        b"",
    ],
    "snippet": _snippet_seeds(),
}
