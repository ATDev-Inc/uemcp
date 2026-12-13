"""Client for Unreal Engine's built-in Python remote execution protocol.

Unreal's "Python Editor Script Plugin" ships with a remote execution feature:
the editor joins a UDP multicast group and answers discovery pings, then
connects back to a TCP command endpoint that the client hosts. Commands and
results are single JSON objects.

This module is a small, dependency-free implementation of that protocol, so
UEMCP can talk to a completely vanilla editor. Nothing has to be installed or
compiled inside Unreal.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
import time
import uuid
from dataclasses import dataclass, field

PROTOCOL_VERSION = 1
PROTOCOL_MAGIC = "ue_py"

TYPE_PING = "ping"
TYPE_PONG = "pong"
TYPE_OPEN_CONNECTION = "open_connection"
TYPE_CLOSE_CONNECTION = "close_connection"
TYPE_COMMAND = "command"
TYPE_COMMAND_RESULT = "command_result"

MODE_EXEC_FILE = "ExecuteFile"
MODE_EXEC_STATEMENT = "ExecuteStatement"
MODE_EVAL_STATEMENT = "EvaluateStatement"

_RECV_BUFFER = 65536
# Largest command result accepted from the editor. A peer that never completes
# its JSON object would otherwise grow the receive buffer without limit.
_MAX_RESULT_BYTES = 256 * 1024 * 1024


class RemoteExecutionError(RuntimeError):
    """Raised when the editor cannot be reached or a command fails to transport."""


class CommandOutcomeUnknown(RemoteExecutionError):
    """The command was sent in full but no usable result came back (a timeout, a
    reply that broke off, or a connection that died with no reply at all). It may
    have run, or still be running, so callers must not send it again."""


def is_loopback_host(host: str) -> bool:
    """True when `host` (an address or a name such as "localhost") is loopback."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        try:
            return ipaddress.ip_address(socket.gethostbyname(host)).is_loopback
        except (OSError, ValueError):
            return False


def is_local_address(address: str) -> bool:
    """True when `address` belongs to this machine (loopback or one of its own IPs).

    Connecting a UDP socket sends nothing; it only asks the OS which source
    address it would use. For one of our own addresses that is the address itself.
    """
    try:
        if ipaddress.ip_address(address).is_loopback:
            return True
    except ValueError:
        try:  # a host name such as "localhost"
            address = socket.gethostbyname(address)
        except OSError:
            return False
        if ipaddress.ip_address(address).is_loopback:
            return True
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((address, 9))
            return probe.getsockname()[0] == address
    except OSError:
        return False


@dataclass
class RemoteExecutionConfig:
    multicast_group: str = "239.0.0.1"
    multicast_port: int = 6766
    multicast_bind: str = "0.0.0.0"
    multicast_ttl: int = 0
    command_host: str = "127.0.0.1"
    command_port: int = 0  # 0 means let the OS pick a free port
    discovery_timeout: float = 2.0
    discovery_attempts: int = 3  # discovery is one UDP round-trip; retry before giving up
    command_timeout: float = 120.0
    project_name: str | None = None  # prefer this project when several editors run

    @classmethod
    def from_env(cls) -> RemoteExecutionConfig:
        cfg = cls()
        cfg.multicast_group = os.environ.get("UEMCP_MULTICAST_GROUP", cfg.multicast_group)
        cfg.multicast_port = int(os.environ.get("UEMCP_MULTICAST_PORT", cfg.multicast_port))
        cfg.multicast_bind = os.environ.get("UEMCP_MULTICAST_BIND", cfg.multicast_bind)
        cfg.command_host = os.environ.get("UEMCP_COMMAND_HOST", cfg.command_host)
        cfg.command_port = int(os.environ.get("UEMCP_COMMAND_PORT", cfg.command_port))
        cfg.discovery_timeout = float(
            os.environ.get("UEMCP_DISCOVERY_TIMEOUT", cfg.discovery_timeout)
        )
        try:
            cfg.discovery_attempts = int(
                os.environ.get("UEMCP_DISCOVERY_ATTEMPTS", cfg.discovery_attempts)
            )
        except ValueError:
            pass  # keep the default on a malformed value instead of crashing startup
        cfg.command_timeout = float(os.environ.get("UEMCP_COMMAND_TIMEOUT", cfg.command_timeout))
        cfg.project_name = os.environ.get("UEMCP_PROJECT", cfg.project_name)
        return cfg


@dataclass
class UnrealInstance:
    node_id: str
    engine_version: str = ""
    project_name: str = ""
    project_root: str = ""
    machine: str = ""
    user: str = ""
    address: str = ""  # IP the discovery reply came from

    @classmethod
    def from_pong(cls, message: dict, address: str = "") -> UnrealInstance:
        data = message.get("data")
        data = data if isinstance(data, dict) else {}
        return cls(
            node_id=str(message["source"]),
            engine_version=str(data.get("engine_version", "")),
            project_name=str(data.get("project_name", "")),
            project_root=str(data.get("project_root", "")),
            machine=str(data.get("machine", "")),
            user=str(data.get("user", "")),
            address=address,
        )


@dataclass
class CommandResult:
    success: bool
    result: str = ""
    output: list[dict] = field(default_factory=list)

    def output_text(self) -> str:
        return "\n".join(str(entry.get("output", "")).rstrip("\n") for entry in self.output)


def make_message(
    msg_type: str, source: str, dest: str | None = None, data: dict | None = None
) -> bytes:
    message: dict = {
        "version": PROTOCOL_VERSION,
        "magic": PROTOCOL_MAGIC,
        "source": source,
        "type": msg_type,
    }
    if dest is not None:
        message["dest"] = dest
    if data is not None:
        message["data"] = data
    return json.dumps(message).encode("utf-8")


def parse_message(payload: bytes) -> dict | None:
    """Decode a protocol message, returning None for anything malformed or foreign."""
    try:
        message = json.loads(payload)
    except (ValueError, RecursionError):  # bad JSON, bad UTF-8, or nested too deep
        return None
    return _check_envelope(message)


def _check_envelope(message) -> dict | None:
    """Return a decoded message if it carries the protocol envelope, else None."""
    if not isinstance(message, dict):
        return None
    if message.get("version") != PROTOCOL_VERSION or message.get("magic") != PROTOCOL_MAGIC:
        return None
    if "source" not in message or "type" not in message:
        return None
    return message


class CommandChannel:
    """The TCP side of the protocol: one JSON command out, one JSON result back."""

    def __init__(self, sock: socket.socket, node_id: str, remote_node_id: str):
        self._sock = sock
        self._node_id = node_id
        self._remote_node_id = remote_node_id

    def run_command(
        self,
        command: str,
        exec_mode: str = MODE_EXEC_FILE,
        unattended: bool = True,
        timeout: float = 120.0,
    ) -> CommandResult:
        payload = make_message(
            TYPE_COMMAND,
            self._node_id,
            dest=self._remote_node_id,
            data={"command": command, "unattended": unattended, "exec_mode": exec_mode},
        )
        # Everything raised up to and including a failed send is a plain
        # RemoteExecutionError: the editor cannot have run a command it never
        # received in full, so the caller may reconnect and send it again. Once
        # the send has succeeded, any failure is CommandOutcomeUnknown.
        if self._peer_closed():
            raise RemoteExecutionError("Unreal closed the command connection")
        try:
            self._sock.settimeout(timeout)  # the last receive may have left a short one
            self._sock.sendall(payload)
        except OSError as exc:
            raise RemoteExecutionError(f"Could not send command to Unreal: {exc}") from exc
        message = self._receive(timeout)
        data = message.get("data")
        data = data if isinstance(data, dict) else {}
        output = data.get("output")
        return CommandResult(
            success=bool(data.get("success")),
            result=str(data.get("result", "")),
            output=[e for e in output if isinstance(e, dict)] if isinstance(output, list) else [],
        )

    def _peer_closed(self) -> bool:
        """Has the editor's end of the connection already gone away?

        Looked at before sending, without waiting and without consuming data. An
        editor that quit or restarted since the last command shows up here, which
        is the one case where sending the command afresh is known to be safe.
        """
        try:
            self._sock.settimeout(0)
            return self._sock.recv(1, socket.MSG_PEEK) == b""
        except (BlockingIOError, InterruptedError):
            return False  # nothing waiting to be read: the connection is open
        except OSError:
            return True  # reset, or our own socket is no longer usable

    def _receive(self, timeout: float) -> dict:
        """Accumulate bytes until a full command_result JSON object parses."""
        timed_out = (
            f"No result from Unreal within {timeout:.0f}s. The command may still be "
            "running in the editor, so it was not sent again."
        )
        buffer = bytearray()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandOutcomeUnknown(timed_out)
            self._sock.settimeout(remaining)
            try:
                chunk = self._sock.recv(_RECV_BUFFER)
            except TimeoutError as exc:
                raise CommandOutcomeUnknown(timed_out) from exc
            except OSError as exc:
                raise CommandOutcomeUnknown(
                    f"Command connection failed after the command was sent: {exc}. "
                    "The command was not sent again."
                ) from exc
            if not chunk:
                raise CommandOutcomeUnknown(
                    "Unreal closed the command connection after the command was sent, "
                    "before a complete result arrived. The command was not sent again."
                )
            buffer += chunk
            if len(buffer) > _MAX_RESULT_BYTES:
                raise CommandOutcomeUnknown(
                    f"Unreal sent more than {_MAX_RESULT_BYTES} bytes without completing "
                    "a result. The command was not sent again."
                )
            # A message is one JSON object, so it can only be complete when the data
            # so far ends with a closing brace. Skipping the parse otherwise keeps a
            # large result from being re-parsed once per TCP segment.
            if not bytes(buffer[-64:]).rstrip().endswith(b"}"):
                continue
            try:
                decoded = json.loads(buffer)
            except ValueError:
                continue  # partial message, keep reading
            except RecursionError as exc:
                raise CommandOutcomeUnknown(
                    "Unreal sent a result nested too deeply to read. The command was "
                    "not sent again."
                ) from exc
            message = _check_envelope(decoded)
            if message is not None and message["type"] == TYPE_COMMAND_RESULT:
                return message
            buffer.clear()  # unrelated or foreign message, discard and keep waiting

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()


class RemoteExecutionClient:
    """Discovers running editors over multicast and runs Python in one of them."""

    def __init__(self, config: RemoteExecutionConfig | None = None):
        self.config = config or RemoteExecutionConfig()
        self.node_id = str(uuid.uuid4())
        self._channel: CommandChannel | None = None
        self._instance: UnrealInstance | None = None

    @property
    def is_connected(self) -> bool:
        return self._channel is not None

    @property
    def instance(self) -> UnrealInstance | None:
        return self._instance

    def _open_multicast_socket(self) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind((self.config.multicast_bind, self.config.multicast_port))
        membership = socket.inet_aton(self.config.multicast_group) + socket.inet_aton(
            self.config.multicast_bind
        )
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, self.config.multicast_ttl)
        return sock

    def discover(self, timeout: float | None = None) -> list[UnrealInstance]:
        """Ping the multicast group and collect every editor that answers."""
        timeout = timeout if timeout is not None else self.config.discovery_timeout
        group = (self.config.multicast_group, self.config.multicast_port)
        sock = self._open_multicast_socket()
        instances: dict[str, UnrealInstance] = {}
        local_only = is_loopback_host(self.config.command_host)
        try:
            sock.sendto(make_message(TYPE_PING, self.node_id), group)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sock.settimeout(remaining)
                try:
                    payload, addr = sock.recvfrom(_RECV_BUFFER)
                except TimeoutError:
                    break
                # The editor has to connect back to command_host. When that is a
                # loopback address, an editor on another machine could never do so,
                # which makes a reply from another host noise at best and a forgery
                # at worst. Checked before the payload is even parsed.
                if local_only and not is_local_address(addr[0]):
                    continue
                message = parse_message(payload)
                if message is None or message["type"] != TYPE_PONG:
                    continue
                if message.get("dest") not in (None, self.node_id):
                    continue
                instance = UnrealInstance.from_pong(message, addr[0])
                instances.setdefault(instance.node_id, instance)
        finally:
            sock.close()
        return list(instances.values())

    def discover_with_retries(self) -> list[UnrealInstance]:
        """Discovery is a single UDP round-trip that can be dropped (loopback-only
        setups, busy networks, VPN adapters). Retry a few times before giving up."""
        instances: list[UnrealInstance] = []
        for _ in range(max(1, self.config.discovery_attempts)):
            instances = self.discover()
            if instances:
                break
        return instances

    def connect(
        self, node_id: str | None = None, same_as: UnrealInstance | None = None
    ) -> UnrealInstance:
        """Open a command channel to one editor, discovering it first if needed.

        `same_as` is the editor a previous channel was talking to. When given, the
        new channel goes to that editor (or to a restarted editor on the same
        project) and to nothing else, so a retried command cannot land in a
        different project.
        """
        self.close()
        instances = self.discover_with_retries()
        if not instances:
            raise RemoteExecutionError(
                "No Unreal Editor instances found on the network. Make sure the editor is "
                "running, the 'Python Editor Script Plugin' is enabled, and 'Enable Remote "
                "Execution' is checked under Project Settings > Plugins > Python."
            )
        target = self._pick_instance(instances, node_id, same_as)

        listener = self._open_command_listener()
        host, port = listener.getsockname()[:2]

        group = (self.config.multicast_group, self.config.multicast_port)
        mcast = self._open_multicast_socket()
        try:
            mcast.sendto(
                make_message(
                    TYPE_OPEN_CONNECTION,
                    self.node_id,
                    dest=target.node_id,
                    data={"command_ip": host, "command_port": port},
                ),
                group,
            )
            conn = self._accept_from(listener, target)
        finally:
            mcast.close()
            listener.close()

        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._channel = CommandChannel(conn, self.node_id, target.node_id)
        self._instance = target
        return target

    def _open_command_listener(self) -> socket.socket:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform == "win32":
            # On Windows SO_REUSEADDR lets a second process bind the same port and
            # take the editor's connection. Ask for exclusive use instead.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        endpoint = (self.config.command_host, self.config.command_port)
        for attempt in range(5):
            try:
                listener.bind(endpoint)
                break
            except OSError:
                # A fixed command port can stay busy for a moment after the previous
                # channel closes. Port 0 never collides.
                if self.config.command_port == 0 or attempt == 4:
                    listener.close()
                    raise
                time.sleep(0.2)
        listener.listen(1)
        return listener

    def _accept_from(self, listener: socket.socket, target: UnrealInstance) -> socket.socket:
        """Accept the editor's connection, turning away any other host that calls first."""
        deadline = time.monotonic() + self.config.discovery_timeout + 3.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            listener.settimeout(remaining)
            try:
                conn, addr = listener.accept()
            except TimeoutError:
                break
            if self._same_host(addr[0], target.address):
                return conn
            conn.close()
        raise RemoteExecutionError(
            f"Unreal ({target.project_name or target.node_id}) did not connect back "
            "to the command endpoint. Check firewall rules for the editor process."
        )

    @staticmethod
    def _same_host(peer: str, expected: str) -> bool:
        if not expected:
            return True  # instance built without a discovery address
        if is_local_address(expected):
            return is_local_address(peer)
        return peer == expected

    def _pick_instance(
        self,
        instances: list[UnrealInstance],
        node_id: str | None,
        same_as: UnrealInstance | None = None,
    ) -> UnrealInstance:
        found = ", ".join(sorted(i.project_name or i.node_id for i in instances))
        if node_id:
            for instance in instances:
                if instance.node_id == node_id:
                    return instance
            raise RemoteExecutionError(f"No Unreal instance with node id {node_id}")
        if same_as is not None:
            for instance in instances:
                if instance.node_id == same_as.node_id:
                    return instance
            # The same project after an editor restart: same folder, same machine.
            # Another machine can have a project at the identical path.
            for instance in instances:
                if (
                    same_as.project_root
                    and instance.project_root == same_as.project_root
                    and self._same_host(instance.address, same_as.address)
                ):
                    return instance
            raise RemoteExecutionError(
                f"The editor for '{same_as.project_name or same_as.node_id}' is no longer "
                f"running, so the command was not sent again. Found: {found}. "
                "Call the tool again to use one of these."
            )
        if self.config.project_name:
            for instance in instances:
                if instance.project_name.lower() == self.config.project_name.lower():
                    return instance
            raise RemoteExecutionError(
                f"No Unreal instance for project '{self.config.project_name}'. Found: {found}"
            )
        if len(instances) > 1:
            raise RemoteExecutionError(
                f"Several Unreal editors are running ({found}). Choose one by starting "
                "UEMCP with --project <name> or setting UEMCP_PROJECT."
            )
        return instances[0]

    def run_command(
        self,
        command: str,
        exec_mode: str = MODE_EXEC_FILE,
        unattended: bool = True,
        timeout: float | None = None,
    ) -> CommandResult:
        if self._channel is None:
            raise RemoteExecutionError("Not connected to an Unreal Editor instance")
        timeout = timeout if timeout is not None else self.config.command_timeout
        return self._channel.run_command(command, exec_mode, unattended, timeout)

    def close(self) -> None:
        if self._channel is not None:
            self._channel.close()
            self._channel = None
        self._instance = None
