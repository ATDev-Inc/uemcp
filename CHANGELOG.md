# Changelog

All notable changes to UEMCP are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [semantic versioning](https://semver.org/).

## [Unreleased]

### Fixed

Found by the fuzz harness, on Linux:

- An editor-reported project file or editor path whose name is longer than the file system allows is refused like any other bad path. On Linux and macOS it used to raise a raw `OSError` (File name too long) from the existence test. The render file listing and the wait for a render's completion marker tolerate the same failure.

## [0.3.0] - 2026-12-13

### Changed

- UEMCP now runs on version 2 of the `mcp` SDK as well as version 1 (`mcp>=1.21.2,<3`). A fresh install picks up 2.x; an environment that already holds 1.x keeps working. The tools, their arguments and their replies are the same under both, and CI tests both ends of the range.
- Tools run one at a time, in the order the calls were sent, under either SDK. They share one connection to the editor, and `mcp` 2.x would otherwise run calls that arrive together side by side.
- A tool now runs on a worker thread, so the server keeps answering (a ping, a cancellation) while a long render or download is under way. On `mcp` 1.x it used to stop answering until the tool finished.
- On `mcp` 2.x the server reports UEMCP's own version to the client. On 1.x it reports the SDK's version, as before.

### Fixed

- A failing tool still says why under `mcp` 2.x ("No actor found with label X"). Left alone, 2.x reports only "Error executing tool" for anything but its own error type.

## [0.2.1] - 2026-12-13

### Security

- A render `output_dir` on a network share is now refused on its name alone. It used to be resolved first, which on Windows connects to the named server, sign-in included, and could stall the call for 20 seconds. A share is still allowed when `UEMCP_RENDER_ROOTS` names it. Found by the new fuzz harness.

### Added

- A fuzz harness in `fuzz/` for the input UEMCP does not write: discovery packets, editor replies, vendor replies, archives, URLs, redirects, reported paths, and tool arguments on their way into editor code. Nine targets, each with an oracle beyond "it did not crash". Seeds replay and Hypothesis property tests run on every pull request; a nightly `Fuzz` workflow runs the targets under Atheris with a saved corpus and opens an issue for a finding. See [docs/fuzzing.md](docs/fuzzing.md).

### Fixed

Found by the fuzz harness:

- A Sketchfab search reply whose `results` is not a list of objects no longer raises `AttributeError` or `TypeError`; entries and fields of the wrong type are dropped.
- A URL that `urllib` cannot parse (an unclosed IPv6 bracket) is refused with a provider error from the https check and the redirect handler, and still loses its query string in error text. All three used to raise a bare `ValueError`.
- An archive that Python's `zipfile` cannot read (an unsupported compression method or version, or encrypted members) is reported as a provider error, not a raw `NotImplementedError` or `RuntimeError`.
- A render `output_dir` whose name the file system cannot resolve is reported as a bad path, not a raw `OSError`.

### Changed

- Documentation now states support through Unreal Engine 5.8: release 0.2.0 was smoke-tested live on 5.8.4. The contributing guide describes the protected `main` branch and the current release steps.

## [0.2.0] - 2026-12-13

### Added

- Asset-library providers: `ue_search_sketchfab` and `ue_import_sketchfab` find and import downloadable Sketchfab models (search is public; download needs `SKETCHFAB_API_TOKEN`), plus `ue_asset_providers` to report which providers have credentials configured. Providers share a dependency-free interface (`src/uemcp/assets.py`) that further providers plug into.
- AI generation via Meshy: `ue_generate_model` starts a text-to-3D task, `ue_generation_status` polls it, and `ue_import_generated` imports the finished model (needs `MESHY_API_KEY`).
- `unreal_workflow_strategy` MCP prompt that guides the orient, place relative to the scene, then screenshot to verify loop.
- Movie Render Queue: `ue_render_sequence` renders a Level Sequence to an image sequence (`png`/`jpg`/`bmp`/`exr`), `prores` video, or `mp4` (renders frames then runs the project's command-line ffmpeg encoder). In-editor mode builds the Movie Pipeline config from the parameters and blocks until the render finishes; headless mode renders in a separate offscreen `UnrealEditor-Cmd` process, auto-authoring a config preset from the parameters when no `config_path` is given (`UEMCP_EDITOR_CMD` sets the executable). Needs the Movie Render Queue plugin enabled.
- `ue_batch_edit` applies an ordered list of operations (set_property, set_transform, set_material, destroy) to many actors selected by label or filter in a single editor round trip. Supports relative transforms (add to location/rotation, multiply scale), a dry-run mode, a match limit, and per-actor error collection.
- `ue_release_mouse` frees the cursor from a play session without stopping it: play mode can capture and lock the mouse to the viewport, and the built-in escapes (Esc, Shift+F1) are keyboard-only, which strands mouse-only users. Shows the cursor and switches the player controller to game-and-UI input with the viewport lock disabled. Handles the UE 5.7 rename of `WidgetBlueprintLibrary` to `WidgetLibrary`.

### Changed

- Discovery now retries (`UEMCP_DISCOVERY_ATTEMPTS`, default 3), so a single dropped multicast round-trip no longer fails a connect.
- Verified support through Unreal Engine 5.7.
- Screenshot wait raised to 30s to tolerate a cold first capture.
- When several editors answer discovery and nothing selects one (`--project` or `UEMCP_PROJECT`), connecting is now an error instead of using the first responder.
- A command that timed out, or whose reply broke off, is no longer sent again; the error says it may still be running. A command is still retried once, on the same editor, when it cannot have run: the connection was already closed before the send, or the send failed.
- `ue_render_sequence` `output_dir` must now be inside the project's `Saved` folder unless `UEMCP_RENDER_ROOTS` lists the folder. The default folder is held to the same rule, so a `Saved/MovieRenders` that is a link to another drive needs its target listed.
- Requires `mcp` 1.21.2 or newer (was 1.2.0). Older releases fail to import alongside current Pydantic.

### Fixed

- `ue_create_material_instance` failed on UE 5.8 with `Failed to find property 'initial_parent'`: `MaterialInstanceConstantFactoryNew` no longer exposes that property. The snippet now creates the instance with a bare factory and sets the parent with `MaterialEditingLibrary.set_material_instance_parent`, which exists across UE 5.x.
- `ue_stop_play` failed on UE 5.7 with `AttributeError: editor_request_end_play_map`: the entry point was renamed across engine releases. The snippet now tries `editor_request_end_play` (5.7), then `editor_request_end_play_map`, then falls back to `EditorLevelLibrary.editor_end_play`. This tool doubles as the keyboard-free escape from a play session that has captured the mouse, so its failure was an accessibility regression, not just an API break.

### Security

- Asset downloads are restricted to https (blocks `file://` and SSRF via URLs that arrive in third-party API responses), zip extraction is capped by size and entry count (zip-bomb guard), partial downloads are removed on failure, and upstream HTTP error bodies are no longer echoed back to the client.
- `ue_render_sequence` validates its `sequence_path`, `config_path`, and `map_path` arguments against a `/Game/...` content-path shape before building the headless `UnrealEditor-Cmd` command line. Unreal rebuilds and re-tokenizes its command line on whitespace, so this prevents a crafted path from injecting extra editor switches.
- Result lines carry a random per-call marker, so text passing through the editor (actor labels, asset names, log lines) cannot forge a tool result. Unreadable or non-object result payloads raise a clear error.
- Command results are bounded in size, the protocol envelope is validated on every reply, and malformed fields in editor replies no longer crash the client. JSON nested too deeply to parse, from the editor, a discovery packet or an asset API, is rejected like any other bad input, and with a loopback command host a discovery packet from another host is dropped before it is parsed.
- Discovery ignores replies from other hosts when the command host is local, and the command channel accepts a connect-back only from the host that answered discovery. The command listener uses exclusive binding on Windows.
- Retries after a transport failure go to the same editor (or the same project on the same machine after a restart), never to whichever editor answers first.
- Headless `ue_render_sequence` checks the editor-reported executable, project folder and file, map and config object before launching anything, launches only a binary (`.exe` on Windows, never a script named like the editor), and refuses network-share paths in any slash form without first touching them. The render folder, chosen or default, is limited to the project's `Saved` folder unless `UEMCP_RENDER_ROOTS` allows more (a `config_path` preset that names its own output directory still writes there). `validate_object_path` now rejects a trailing newline.
- `ue_screenshot` only reads from a folder the editor reports as `Saved/Screenshots`, with no `..` in the path.
- Sketchfab uids and Meshy task ids must be plain tokens, so an id can no longer alter a request URL or a local file path. A task id returned by Meshy is checked the same way before it is handed back.
- Asset API requests and downloads have an overall time limit (2 minutes and 1 hour) that covers the TLS handshake, the headers, redirects, the body and any trailers, so a server that sends a byte now and then cannot hold a tool call open. Replies cut short, corrupt archives and malformed API fields are reported as provider errors, and a Meshy error names the response fields without repeating the response.
- A headless render no longer passes `SKETCHFAB_API_TOKEN` or `MESHY_API_KEY` to the editor process it starts.
- `ue_create_material` rejects non-finite numbers, like the other builders.
- Asset HTTP requests refuse redirects to non-https, drop the `Authorization` header when a redirect changes host, never read the body of a redirect, cap API responses and downloads by size, and keep query strings (pre-signed links) out of error messages, including URLs quoted inside an error.
- Every tool now carries MCP annotations (read-only, destructive, open-world). `ue_python` and `ue_console_command` are marked destructive and open-world.
- `SECURITY.md` and the README security notes now state the threat model accurately: `ue_python` has the user's full machine access, `ue_console_command` is equivalent, and remote execution is unauthenticated for every local process.
- Snippet builders reject non-finite numbers (`inf`/`nan`) in vector and rotation inputs with a clear error instead of emitting bare `inf`/`nan` tokens that would raise `NameError` inside the editor.
- The release job refuses to build when the release tag does not match the package version in `pyproject.toml`.
- CI/release workflows hardened: GitHub Actions pinned to commit SHAs, `GITHUB_TOKEN` scoped to least privilege (`contents: read`), checkout credential persistence disabled, and a Dependabot config added to keep actions and dependencies current.

## [0.1.0] - 2026-06-12

Initial release.

### Added

- MCP server driving a live Unreal Engine 5 editor over the engine's built-in Python remote execution protocol. No Unreal-side plugin required.
- 31 tools: editor status and project info, arbitrary Python execution, console commands, actor lifecycle (list, spawn, destroy, transform, properties, inspect), asset management (search, info, import, folders, duplicate, delete, save), constant-based material creation, material instances, material assignment, Blueprint creation with components and class defaults, level open/new, viewport camera control, actor focus, viewport screenshots returned as images, and simulate start/stop.
- Self-healing connection: automatic rediscovery and reconnect when the editor restarts.
- In-editor harness that returns structured JSON with real Python tracebacks on failure.
- Configuration via environment variables and a `--project` flag for multi-editor setups.
- Test suite (87 tests) that runs without Unreal: socket-level protocol tests against a fake editor and compile checks for every in-editor snippet.
- CI on Ubuntu and Windows, Python 3.10 and 3.13.

[Unreleased]: https://github.com/ATDev-Inc/uemcp/compare/v0.2.1...HEAD
[0.2.1]: https://github.com/ATDev-Inc/uemcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/ATDev-Inc/uemcp/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/ATDev-Inc/uemcp/releases/tag/v0.1.0
