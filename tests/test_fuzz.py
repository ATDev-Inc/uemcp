"""The fuzz harness, run as tests.

Three layers, cheapest first. Every committed seed is replayed through its
target, so a target that stops loading or a regression on a known input fails
the pull request that caused it. Each target then takes random and mutated
bytes. Last, the oracles are driven with structured values that random bytes
would take a long time to reach. See docs/fuzzing.md.
"""

import json

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from fuzz import targets
from fuzz.seeds import SEEDS, _zip
from uemcp import bridge, remote_exec

NAMES = sorted(targets.TARGETS)

# ----------------------------------------------------------------- seeds ----


def test_every_target_has_seeds():
    assert set(SEEDS) == set(targets.TARGETS)
    assert all(SEEDS[name] for name in NAMES)


@pytest.mark.parametrize(
    ("name", "index"),
    [(name, index) for name in NAMES for index in range(len(SEEDS[name]))],
    ids=lambda value: str(value),
)
def test_seed_replays(name, index):
    targets.TARGETS[name](SEEDS[name][index])


# ----------------------------------------------------------------- bytes ----

_TOKENS = [
    b'"', b"'", b"\\", b"\n", b"\x00", b"\x1f", b"{", b"}", b"[", b"]", b"?", b"#", b"@",
    b"://", b"https://", b"http://", b"..", b"/", b"\\\\", b"//", b"null", b"NaN", b"1e999",
    b"__UEMCP_RESULT__", b"PK\x03\x04", b"PK\x01\x02", b"PK\x05\x06", b"\xff", b"\xed\xa0\x80",
]  # fmt: skip


@st.composite
def _mutated(draw, name):
    """A seed with a few bytes inserted, removed or swapped for a token."""
    data = bytearray(draw(st.sampled_from(SEEDS[name])))
    for _ in range(draw(st.integers(0, 4))):
        position = draw(st.integers(0, len(data)))
        kind = draw(st.integers(0, 2))
        if kind == 0:
            data[position:position] = draw(st.binary(max_size=8))
        elif kind == 1:
            del data[position : position + draw(st.integers(1, 8))]
        else:
            data[position:position] = draw(st.sampled_from(_TOKENS))
    return bytes(data)


@pytest.mark.parametrize("name", NAMES)
def test_target_takes_any_bytes(name):
    @given(st.one_of(st.binary(max_size=512), _mutated(name)))
    def run(data):
        targets.TARGETS[name](data)

    run()


# ------------------------------------------------------------- structured ----

# Any text at all, lone surrogates included: a JSON "\ud800" escape makes one.
_any_text = st.text(st.characters(exclude_categories=()), max_size=40)
_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=20),
    lambda children: st.lists(children, max_size=4)
    | st.dictionaries(st.text(max_size=8), children, max_size=4),
    max_leaves=12,
)  # fmt: skip


@given(payload=_json, cuts=st.lists(st.integers(1, 64), max_size=30))
def test_a_result_reads_the_same_however_it_arrives(payload, cuts):
    line = bridge.SENTINEL + json.dumps({"ok": True, "data": payload})
    data = {"success": True, "result": "None", "output": [{"type": "Info", "output": line}]}
    stream = remote_exec.make_message("command_result", "EDITOR", data=data)
    chunks, position = [], 0
    for size in cuts:
        chunks.append(stream[position : position + size])
        position += size
    chunks.append(stream[position:])

    whole = targets.run_channel([stream])
    pieces = targets.run_channel(chunks)
    assert whole is not None and pieces is not None
    assert (pieces.success, pieces.result, pieces.output) == (
        whole.success,
        whole.result,
        whole.output,
    )
    assert bridge.parse_result(pieces) == payload


@given(lines=st.lists(_any_text, max_size=6), payload=_json)
def test_text_without_the_marker_is_never_a_result(lines, payload):
    forged = bridge.SENTINEL + json.dumps({"ok": True, "data": payload})
    entries = [{"output": line} for line in [*lines, forged]]
    reply = remote_exec.CommandResult(success=True, result="", output=entries)
    with pytest.raises(bridge.UnrealToolError):
        bridge.parse_result(reply, bridge.new_marker())


_code_text = st.one_of(
    _any_text,
    st.sampled_from(["'", '"', '"""', "\\", "\n", "#", "{x}", "%s", "');x=1;('", "\\'"]),
    st.builds(json.dumps, _json),
)


@pytest.mark.parametrize(
    ("builder", "spec"), targets.SNIPPET_SPECS, ids=[b.__name__ for b, _ in targets.SNIPPET_SPECS]
)
def test_arguments_only_ever_fill_string_literals(builder, spec):
    @given(
        pieces=st.lists(_code_text, min_size=1, max_size=6),
        picks=st.binary(min_size=1, max_size=8),
    )
    def run(pieces, picks):
        targets.check_snippet(builder, targets.snippet_args(spec, pieces, picks))

    run()


@given(text=_any_text, prefix=_any_text, suffix=_any_text)
def test_error_text_never_keeps_a_query_string(text, prefix, suffix):
    targets.check_url_text(text)
    targets.check_url_secret(prefix, suffix)


_location = st.one_of(
    st.text(st.characters(max_codepoint=255, exclude_characters="\r\n"), max_size=60),
    st.builds(
        "{}{}{}{}".format,
        st.sampled_from(["https://", "http://", "ftp://", "file://", "HTTPS://", "//", "/", ""]),
        st.sampled_from(["api.example.com", "evil.example", "api.example.com@evil.example",
                         "[::1]", "[::1", "api.example.com:443", ""]),
        st.sampled_from(["", "/", "/x", "/x?sig=abc", "\\@evil.example/"]),
        st.text(st.characters(max_codepoint=255, exclude_characters="\r\n"), max_size=10),
    ),
)  # fmt: skip


@given(location=_location)
def test_a_redirect_is_https_and_keeps_the_token_at_home(location):
    targets.check_redirect(location)


_VENDOR_KEYS = [
    "results", "uid", "name", "user", "displayName", "username", "license", "label", "faceCount",
    "isDownloadable", "gltf", "url", "result", "id", "status", "progress", "model_urls", "glb",
]  # fmt: skip
_vendor_value = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=12)
    | st.sampled_from(["SUCCEEDED", "https://cdn.example/m.zip?sig=abc", "http://x/m.glb",
                       "abc123", "../x"]),
    lambda children: st.lists(children, max_size=3)
    | st.dictionaries(st.sampled_from(_VENDOR_KEYS), children, max_size=5),
    max_leaves=10,
)  # fmt: skip


@given(
    call=st.sampled_from(targets.PROVIDER_CALLS),
    payload=st.dictionaries(st.sampled_from(_VENDOR_KEYS), _vendor_value, max_size=6),
)
def test_a_vendor_reply_gives_the_documented_shape_or_a_provider_error(call, payload):
    targets.check_provider(call, payload)


_member = st.one_of(
    st.text(st.characters(exclude_categories=("Cs",)), min_size=1, max_size=30),
    st.sampled_from(["../x.gltf", "..\\x.gltf", "/abs/x.gltf", "C:\\x.gltf", "a/../../x.obj",
                     "model.glb", "CON.gltf", "dir/", "a:b.fbx", "x.GLTF", " .obj"]),
)  # fmt: skip


@given(names=st.lists(_member, max_size=5, unique=True))
def test_an_archive_never_writes_outside_its_folder(names):
    try:
        blob = _zip({name: b"data" for name in names})
    except (UnicodeEncodeError, ValueError):
        assume(False)
    targets.check_archive(blob)


_segment = st.sampled_from(
    ["..", ".", "Saved", "Screenshots", "saved", "SCREENSHOTS", "Movies", "C:", "c:", "x y",
     "Demo.uproject", "UnrealEditor-Cmd.exe", "Game", "", "a\x00b", "\ud800"]
)  # fmt: skip
_path = st.one_of(
    _any_text,
    st.builds(
        lambda lead, parts, sep: lead + sep.join(parts),
        st.sampled_from(["", "/", "\\", "//", "\\\\", "\\/", "/\\", "C:\\", "C:/", "C:"]),
        st.lists(_segment, max_size=6),
        st.sampled_from(["/", "\\"]),
    ),
)


@given(text=_path, inside=_path)
def test_a_reported_or_chosen_path_is_refused_or_safe(text, inside):
    targets.check_reported_paths(text)
    project = targets.scratch() / "project"
    (project / "Saved").mkdir(parents=True, exist_ok=True)
    targets.check_output_dir(text, str(project))
    targets.check_output_dir(str(project / "Saved") + "/" + inside, str(project))
