"""Local control transport (PLAT-H03): one local channel per platform.

Linux: Unix domain socket, 0600, private 0700 parent dir (as today).
Windows: loopback TCP on 127.0.0.1:<port> (default 18765, env
FOREX_AI_DASHBOARD_PORT) plus a per-boot bearer token. The token is
issued by the dashboard server into a file only the owner can read
(0600 on POSIX; user-profile dir on Windows, private by default ACL)
and must be presented as ``Authorization: Bearer`` on TCP connections.
A Unix-socket connection needs no bearer: the socket file itself is
the OS-principal binding. The transport NEVER binds a LAN address:
host is always 127.0.0.1.

Defaults mirrored here are the single source of truth; the stdlib-only
clients (scripts/lan_gateway.py, scripts/first_install.py verify())
repeat the port/token-file defaults because they cannot import this
module before the runtime venv exists.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import socket
import socketserver
from pathlib import Path

DEFAULT_LOOPBACK_HOST = '127.0.0.1'
DEFAULT_LOOPBACK_PORT = 18765
TOKEN_FILENAME = 'forex-ai-dashboard.token'
SOCKET_FILENAME = 'forex-ai-dashboard.sock'
WORKER_UDP_PORT_BASE = 19100
WORKER_UDP_PORT_COUNT = 800


def default_runtime_dir(*, os_name: str | None = None) -> Path:
    """Per-user runtime dir: XDG_RUNTIME_DIR or /run/user/<uid> on POSIX."""
    name = os_name if os_name is not None else os.name
    override = os.environ.get('FOREX_AI_RUNTIME_DIR')
    if override:
        return Path(override)
    if name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or os.environ.get('TEMP') or str(Path.home())
        return Path(base) / 'forex-ai' / 'run'
    xdg = os.environ.get('XDG_RUNTIME_DIR')
    if xdg:
        return Path(xdg)
    getuid = getattr(os, 'getuid', None)
    if callable(getuid):
        return Path(f'/run/user/{getuid()}')
    return Path('/tmp')


def default_socket_path(*, os_name: str | None = None, runtime_dir: Path | None = None) -> Path:
    return (runtime_dir or default_runtime_dir(os_name=os_name)) / SOCKET_FILENAME


def default_loopback_address(*, os_name: str | None = None) -> tuple[str, int]:
    port = int(os.environ.get('FOREX_AI_DASHBOARD_PORT', str(DEFAULT_LOOPBACK_PORT)))
    return (DEFAULT_LOOPBACK_HOST, port)


def token_path(runtime_dir: Path) -> Path:
    return Path(runtime_dir) / TOKEN_FILENAME


def issue_control_token(runtime_dir: Path) -> str:
    """Create a fresh per-boot bearer token in an owner-only file."""
    directory = Path(runtime_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = token_path(directory)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + '\n').encode('ascii'))
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


def read_control_token(runtime_dir: Path) -> str | None:
    try:
        token = token_path(runtime_dir).read_text(encoding='ascii').strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


def control_token_valid(presented: str | None, expected: str | None) -> bool:
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented, expected)


if hasattr(socketserver, "UnixStreamServer"):
    class ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        request_queue_size = 32
        allow_reuse_address = False
else:
    # Unix domain sockets do not exist on this platform (e.g. Windows):
    # keep the name defined so imports succeed, but make_server() refuses
    # the unix branch before ever touching it (UNIX_STREAM_SERVER_UNSUPPORTED).
    ThreadingUnixServer = None


class ThreadingLoopbackServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    request_queue_size = 32
    allow_reuse_address = False


class LocalControlTransport:
    """One local control channel: Unix socket on POSIX, loopback TCP on Windows."""

    def __init__(self, *, os_name: str | None = None, runtime_dir: Path | None = None,
                 socket_path: Path | None = None, port: int | None = None):
        # os_name exists only so tests can exercise the Windows branch on
        # Linux; production callers leave it unset.
        self._os_name = os_name if os_name is not None else os.name
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else default_runtime_dir(os_name=self._os_name)
        self.kind = 'loopback' if self._os_name == 'nt' else 'unix'
        if self.kind == 'unix':
            env_sock = os.environ.get('FOREX_AI_DASHBOARD_SOCKET')
            self.socket_path = Path(socket_path or env_sock) if (socket_path or env_sock) else default_socket_path(
                os_name=self._os_name, runtime_dir=self.runtime_dir)
            self.tcp_address = None
        else:
            self.socket_path = None
            self.tcp_address = (DEFAULT_LOOPBACK_HOST, port if port is not None else default_loopback_address()[1])

    @classmethod
    def for_dashboard(cls, *, os_name: str | None = None, runtime_dir: Path | None = None) -> 'LocalControlTransport':
        return cls(os_name=os_name, runtime_dir=runtime_dir)

    def with_socket_path(self, path: Path) -> 'LocalControlTransport':
        """Same transport pointed at an explicit Unix socket path."""
        return LocalControlTransport(os_name=self._os_name, runtime_dir=self.runtime_dir, socket_path=Path(path))

    @property
    def host_header(self) -> str:
        if self.kind == 'unix':
            return 'localhost:8765'
        return f'{self.tcp_address[0]}:{self.tcp_address[1]}'

    @property
    def server_address(self):
        """Address to pass to the server class: path (Unix) or (host, port) tuple (TCP)."""
        if self.kind == 'unix':
            return str(self.socket_path)
        return self.tcp_address

    def make_server(self, handler_class):
        if self.kind == 'unix':
            if not hasattr(socketserver, 'UnixStreamServer'):
                raise RuntimeError('UNIX_STREAM_SERVER_UNSUPPORTED')
            return ThreadingUnixServer(str(self.socket_path), handler_class)
        return ThreadingLoopbackServer(self.tcp_address, handler_class)

    def connect(self, timeout: float = 15.0) -> socket.socket:
        if self.kind == 'unix':
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(str(self.socket_path))
            return sock
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.tcp_address)
        return sock

    def probe(self, timeout: float = 0.4) -> bool:
        try:
            self.connect(timeout=timeout).close()
            return True
        except OSError:
            return False

    def auth_headers(self, token: str | None = None) -> dict[str, str]:
        """Bearer header for loopback clients; empty on Unix sockets."""
        if self.kind == 'unix':
            return {}
        value = token or read_control_token(self.runtime_dir)
        return {'Authorization': f'Bearer {value}'} if value else {}


def worker_udp_address(socket_path: Path) -> tuple[str, int]:
    """Deterministic loopback UDP port for one worker wake channel."""
    digest = hashlib.sha256(str(socket_path).encode()).hexdigest()
    return (DEFAULT_LOOPBACK_HOST, WORKER_UDP_PORT_BASE + int(digest[:4], 16) % WORKER_UDP_PORT_COUNT)


def worker_endpoint(*, socket_path: Path, os_name: str | None = None) -> tuple[str, object]:
    """Wake channel for one worker: ('unix', path) or ('udp', (host, port))."""
    name = os_name if os_name is not None else os.name
    if name == 'nt':
        return ('udp', worker_udp_address(socket_path))
    return ('unix', Path(socket_path))
