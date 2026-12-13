# Troubleshooting

Start with `ue_status`. It reports what UEMCP can see and includes a hint when nothing answers.

## "No Unreal Editor instances found"

Checklist, in order of likelihood:

1. **Is the editor actually running with a project open?** The project browser screen does not answer discovery.
2. **Is the Python Editor Script Plugin enabled?** `Edit > Plugins`, search "Python". Restart the editor after enabling.
3. **Is remote execution on?** `Edit > Project Settings`, search "Python", check **Enable Remote Execution**. This is per project, not per engine install. No restart needed for this one, but it does not hurt.
4. **Firewall.** On Windows, the first time the editor binds the multicast socket, Windows Defender asks to allow `UnrealEditor.exe` network access. If that prompt was dismissed, allow it manually: Windows Security > Firewall > Allow an app. The MCP server process (python/uvx) may need the same.
5. **VPN or virtual adapters (the usual culprit on Windows).** Discovery binds `0.0.0.0` and sends the multicast ping out the OS's *default* interface. An active VPN (NordVPN, Tailscale) or virtual adapter (VirtualBox, Hyper-V, WSL) can become that default and swallow the ping, so it never reaches an editor that is bound to loopback. Find where the editor is actually listening:

   ```powershell
   Get-NetUDPEndpoint -LocalPort 6766          # Windows
   ```
   ```sh
   lsof -nP -iUDP:6766                          # macOS / Linux
   ```

   If it shows `127.0.0.1` (recent UE versions default the Python multicast bind to loopback), match it on the server side with `UEMCP_MULTICAST_BIND=127.0.0.1`. If it shows a specific LAN IP, use that IP instead. The editor's matching control is Project Settings > Plugins > Python > **Multicast Bind Address**. On a single machine drowning in virtual adapters, the reliable answer is to pin *both* sides to `127.0.0.1`.
6. **Changed defaults.** If the editor's multicast group or port were customized, mirror them with `UEMCP_MULTICAST_GROUP` / `UEMCP_MULTICAST_PORT`.

Discovery is a single UDP round-trip, so an occasional miss (especially on a loopback-only or busy setup) is normal; just retry. Raising `UEMCP_DISCOVERY_TIMEOUT` (for example to `5`) makes it more reliable.

Quick manual probe from a clone:

```sh
uv run python -c "from uemcp.remote_exec import RemoteExecutionClient; print(RemoteExecutionClient().discover(5.0))"
```

## "Did not connect back to the command endpoint"

Discovery worked, but the editor could not open the TCP connection back to UEMCP. Almost always a firewall blocking inbound TCP to the Python process. If you need a fixed port for a firewall rule, set `UEMCP_COMMAND_PORT=6776` and allow that.

## "No result from Unreal within Ns ... was not sent again"

The command reached the editor but no reply came back within `UEMCP_COMMAND_TIMEOUT` (default 120s). It may still be running, so UEMCP does not send it again. Check the editor before repeating the call, or a slow operation may run twice. A related message appears when the connection drops after the command was sent, or when a reply breaks off partway or is too large: in each case the command may have run, so it is not sent again.

- A **modal dialog** in the editor blocks the Python session. Dismiss it. Commands run unattended, which suppresses most dialogs, but not all (plugin update prompts, crash reporter).
- Heavy operations (importing a huge FBX, shader compiles triggered by a new material) can legitimately exceed the timeout. Raise `UEMCP_COMMAND_TIMEOUT` for slow operations.
- The editor may be frozen or compiling shaders at 100% CPU. Check it.

## "Several Unreal editors are running"

More than one editor answered discovery and nothing says which to use, so UEMCP refuses to guess. Pin one with `--project MyGame` or `UEMCP_PROJECT`. `ue_status` lists everything it can see.

## "The editor for '...' is no longer running"

A command failed in transit and UEMCP looked for the same editor to retry on, but it is gone (closed or restarted as a different project). The command was not sent again. Call the tool again to use whichever editor is running now.

## "Refusing to launch ... headless render"

A headless `ue_render_sequence` will only launch a local Unreal editor executable that exists and is named like one (`UnrealEditor`, `UnrealEditor-Cmd`, ...). The path the editor reported failed that check, for example because it is on a network share. Set `UEMCP_EDITOR_CMD` to the path of `UnrealEditor-Cmd`, or map a drive letter to the share. The same applies to a project that lives on a share: `ue_render_sequence` and `ue_screenshot` refuse a project folder given as a network path, and work once the share is mapped to a drive letter.

## "output_dir ... is outside the project's Saved folder"

`ue_render_sequence` only writes under `<project>/Saved` by default. Pick a folder there, or add the folder you want to `UEMCP_RENDER_ROOTS` (entries separated by `;` on Windows, `:` elsewhere). The default folder is checked too: if `Saved/MovieRenders` is a link or junction to another drive, add the folder it points to.

## Tool errors with a Python traceback

That traceback comes from inside the editor and names the exact `unreal` API call that failed. Common ones:

- `No actor found with label '...'`: labels are the World Outliner names, case-sensitive. `ue_list_actors` shows them.
- `Could not load class /Script/...`: typo in the module or class name, or the class lives in a different module (many gameplay classes are in `/Script/Engine`, UMG in `/Script/UMG`).
- `set_editor_property` type errors: the property may expect a struct or enum. Check spelling against the [Unreal Python API](https://docs.unrealengine.com/PythonAPI/), and remember properties are snake_case. Component-level properties need `ue_python`.
- `does it already exist?` when creating assets: Unreal will not overwrite an existing asset of the same name. Pick a new name or delete the old one.

## `ue_screenshot` times out

- The editor viewport must be visible. A minimized editor produces no frames.
- The MCP server must run on the same machine as the editor (it reads the PNG from the Saved/Screenshots folder).
- Very large resolutions can take longer than the 20 second polling window on weak GPUs. Try the default 1280x720 first.

## Output looks stale or the connection dropped

The bridge reconnects automatically once per command, but only when the command cannot have run: the connection was already closed before the send, or the send itself failed (see the timeout entry above). If the editor was closed and reopened, the first tool call after that pays a couple of seconds for rediscovery, then everything resumes. If it still fails twice in a row, you get the discovery error above; fix that and retry.

## Still stuck

Open an issue with the output of `ue_status`, your engine version, OS, and how the server is launched: https://github.com/ATDev-Inc/uemcp/issues
