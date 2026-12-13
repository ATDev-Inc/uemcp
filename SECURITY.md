# Security policy

## The threat model, plainly

UEMCP executes Python inside your Unreal Editor process. That is its purpose, not a vulnerability. The things worth understanding:

- **`ue_python` runs unrestricted Python in the editor process, with your full access to the machine.** That includes every file and network resource your user account can reach, not only the project. `ue_console_command` is equivalent, because the Unreal console has a `py` command. `ue_import_asset` can read any file the editor can. `ue_render_sequence` writes under the project's `Saved` folder, under a folder listed in `UEMCP_RENDER_ROOTS`, or wherever a `config_path` preset saved in the project says to write. UEMCP does not sandbox or filter any of this; permissioning belongs in the MCP client.
- **Text nobody vetted reaches the model.** Sketchfab model names and authors, actor labels and asset names in third-party projects, and editor log output all end up in tool results, and any of it can be written to look like an instruction. Do not auto-approve `ue_python`, `ue_console_command`, or the import tools. Every tool carries MCP annotations (read-only, destructive, open-world) so a client can tell a harmless call from a risky one.
- **The remote execution protocol has no authentication.** While "Enable Remote Execution" is on, any process on the machine, under any OS account, can run Python in the editor, with or without UEMCP. Turn it off when you are not using UEMCP, and do not enable it on a shared machine. Raising the multicast TTL or binding non-loopback interfaces extends that trust to the whole network segment; do not do that on networks you do not control.
- **What UEMCP does to narrow this.** With the default loopback command host it ignores discovery replies from other hosts, and it accepts the connect-back only from the host that answered discovery. It also checks every path the editor reports (executable, project folder and file, map, config) before a headless render launches anything. What it cannot do is tell a real editor from another local process posing as one.

## Reporting a vulnerability

If you find a vulnerability in UEMCP itself (for example: the server can be made to execute code from an unexpected source, snippet interpolation can be escaped, or the protocol client mishandles hostile responses), please report it privately:

- GitHub: use [private vulnerability reporting](https://github.com/ATDev-Inc/uemcp/security/advisories/new)
- Email: owenpkent@gmail.com

Please include a reproduction. You can expect an acknowledgment within a week. Please do not open public issues for unpatched vulnerabilities.

## Supported versions

The latest release on PyPI. There is no backporting; fixes ship as new releases.

Release 0.1.0 is yanked on PyPI: it lacks the security fixes in 0.2.0. If you pinned it, upgrade.
