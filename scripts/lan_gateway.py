#!/usr/bin/env python3
"""LAN-only HTTPS read-only gateway for the private Forex-AI local-transport dashboard.

Owner-approved plaintext LAN viewer credentials live only in a private, local env file.
No passwords or credentials are logged, printed or checked into Git; no trading mutations.
Operator commands remain on the existing owner SSH/Unix-socket transport.
The short-lived self-signed TLS identity is held in anonymous RAM-backed fds;
a trusted, persistent certificate is required for warning-free browser access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from html import escape
import http.client
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

# The packaged gateway may be launched directly from a sealed release tree.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from forex_ai.dashboard.error_messages import describe_error, with_error_message

DEFAULT_SOCKET = f"/run/user/{getattr(os, 'getuid', lambda: 1000)()}/forex-ai-dashboard.sock"
# Loopback defaults mirrored from forex_ai.runtime.local_transport (the
# single source of truth); the gateway has no trading runtime dependencies.
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_LOOPBACK_PORT = 18765
TOKEN_FILENAME = "forex-ai-dashboard.token"


def _default_runtime_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
        return Path(base) / "forex-ai" / "run"
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg)
    getuid = getattr(os, "getuid", None)
    if callable(getuid):
        return Path(f"/run/user/{getuid()}")
    return Path("/tmp")


def _read_dashboard_token() -> str | None:
    override = os.environ.get("FOREX_AI_DASHBOARD_TOKEN_FILE")
    path = Path(override) if override else _default_runtime_dir() / TOKEN_FILENAME
    try:
        token = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None
MAX_PATH = 2048
STATIC = {"/", "/app"}
READ_API = frozenset({
    "/api/ticks", "/api/stream/ticks", "/api/stream/orbital",
    "/api/status", "/api/release", "/api/graph", "/api/events", "/api/orders",
    "/api/regimes", "/api/confluence", "/api/condition-confluence", "/api/research-events", "/api/signal-matrix",
    "/api/signal-wall", "/api/shadow-scores", "/api/news",
    "/api/orbital", "/api/experience", "/api/strategies", "/api/execution-readiness", "/api/execution-workflow", "/api/visual-history", "/api/strategy-ranking",
    "/api/equity-history", "/api/portfolio-compliance", "/api/observation-health", "/api/economic-calendar",
})
STREAMS = frozenset({"/api/stream/ticks", "/api/stream/orbital"})
STREAM_SLOTS = threading.BoundedSemaphore(8)
ASSET = re.compile(r"^/assets/[A-Za-z0-9._-]{1,180}$")
COOKIE_NAME = "__Host-forex_ai_lan"
SESSION_IDLE = 30 * 60
SESSION_LIFETIME = 8 * 60 * 60
LOGIN_FORM_LIFETIME = 5 * 60
SESSION_LIMIT = 32
STATE_LOCK = threading.RLock()
STATE_KEY = os.urandom(32)
# Only keyed digests, source addresses, and timestamps are kept. No plaintext
# credentials or session identifiers are stored in process state or on disk.
SESSIONS: dict[bytes, tuple[str, float, float, float]] = {}
LOGIN_FORMS: dict[bytes, tuple[str, float]] = {}
ATTEMPTS: dict[str, list[float]] = {}

LOGIN_FAILURE = (
    f"<p>{escape(describe_error('LOGIN_NOT_ACCEPTED'))}</p>"
    "<details><summary>Chi tiết lỗi</summary><code>LOGIN_NOT_ACCEPTED</code></details>"
)
LOGIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>FOREX·AI | Secure LAN Viewer</title>
<link rel="stylesheet" href="/lan/login.css"></head>
<body><main class="frame"><section class="login">
<p class="eyebrow">FOREX·AI · COMMAND CENTER</p>
<div class="orb" aria-hidden="true"><i></i><i></i><i></i></div>
<h1>LAN VIEWER</h1>
<p class="desc">Authenticated market intelligence · Read-only terminal</p>
<form method="post" action="/lan/login" autocomplete="on">
<input type="hidden" name="challenge" value="__CHALLENGE__">
<label>LAN VIEWER ACCOUNT<input name="username" autocomplete="username" required maxlength="64"></label>
<label>PASSWORD<input type="password" name="password" autocomplete="current-password" required maxlength="256"></label>
<div class="error">__ERROR__</div>
<button type="submit">UNLOCK VIEWER</button>
</form>
<p class="notice">Before entering a password, verify this server's self-signed
HTTPS certificate fingerprint through trusted SSH. Never rely on a browser
warning override alone.</p>
<footer>LAN ACCESS · NO TRADE CONTROL · SESSION EXPIRES AUTOMATICALLY</footer>
</section></main></body></html>"""


def allowed_route(method: str, path: str) -> bool:
    if method != "GET" or len(path) > MAX_PATH:
        return False
    try:
        route = urlsplit(path).path
    except ValueError:
        return False
    if route in STATIC or route in READ_API or route in (
            "/api/lan-capabilities", "/lan/login", "/lan/login.css"):
        return True
    return bool(ASSET.fullmatch(route))


def source_allowed(address: str, network: ipaddress.IPv4Network) -> bool:
    try:
        return ipaddress.ip_address(address) in network
    except ValueError:
        return False


def digest_value(value: str) -> bytes:
    return hmac.new(STATE_KEY, value.encode("ascii"), hashlib.sha256).digest()


def login_rate_limited(address: str) -> bool:
    now = time.monotonic()
    with STATE_LOCK:
        recent = [x for x in ATTEMPTS.get(address, []) if now - x < 300]
        if len(ATTEMPTS) > 128:
            ATTEMPTS.clear()
        if len(recent) >= 5:
            ATTEMPTS[address] = recent
            return True
        recent.append(now)
        ATTEMPTS[address] = recent
        return False


def clear_login_failures(address: str) -> None:
    with STATE_LOCK:
        ATTEMPTS.pop(address, None)


def issue_login_form(address: str) -> str:
    nonce = secrets.token_urlsafe(32)
    now = time.monotonic()
    with STATE_LOCK:
        for key, (_, expiry) in list(LOGIN_FORMS.items()):
            if expiry < now:
                LOGIN_FORMS.pop(key, None)
        if len(LOGIN_FORMS) >= 128:
            LOGIN_FORMS.clear()
        LOGIN_FORMS[digest_value(nonce)] = (address, now + LOGIN_FORM_LIFETIME)
    return nonce


def consume_login_form(address: str, nonce: str) -> bool:
    if not isinstance(nonce, str) or len(nonce) != 43:
        return False
    try:
        key = digest_value(nonce)
    except UnicodeEncodeError:
        return False
    with STATE_LOCK:
        found = LOGIN_FORMS.pop(key, None)
    return found is not None and found[0] == address and found[1] >= time.monotonic()


def issue_session(address: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.monotonic()
    with STATE_LOCK:
        for key, (_, _, last, absolute) in list(SESSIONS.items()):
            if last + SESSION_IDLE <= now or absolute <= now:
                SESSIONS.pop(key, None)
        if len(SESSIONS) >= SESSION_LIMIT:
            # Drop the oldest session, never make a larger unbounded registry.
            oldest = min(SESSIONS, key=lambda k: SESSIONS[k][2])
            SESSIONS.pop(oldest, None)
        SESSIONS[digest_value(token)] = (
            address, now, now, now + SESSION_LIFETIME)
    return token


def cookie_token(header: str | None) -> str | None:
    if not header or len(header) > 2048:
        return None
    cookie = SimpleCookie()
    try:
        cookie.load(header)
    except CookieError:
        return None
    item = cookie.get(COOKIE_NAME)
    if item is None:
        return None
    token = item.value
    return token if len(token) == 43 and re.fullmatch(r"[A-Za-z0-9_-]+", token) else None


def session_valid(address: str, cookies: str | None, touch_idle: bool = True) -> bool:
    token = cookie_token(cookies)
    if not token:
        return False
    key = digest_value(token)
    now = time.monotonic()
    with STATE_LOCK:
        current = SESSIONS.get(key)
        if not current:
            return False
        source, issued, last, absolute = current
        if source != address or last + SESSION_IDLE <= now or absolute <= now:
            SESSIONS.pop(key, None)
            return False
        if touch_idle:
            SESSIONS[key] = (source, issued, now, absolute)
        return True


def revoke_session(cookies: str | None) -> None:
    token = cookie_token(cookies)
    if token:
        with STATE_LOCK:
            SESSIONS.pop(digest_value(token), None)


def credential_matches(user: str, password: str,
                       configured_user: str, configured_password: str) -> bool:
    """Constant-time comparison against owner-provided env plaintext credentials."""
    return (1 <= len(user) <= 64 and 1 <= len(password) <= 256
            and hmac.compare_digest(user.encode("utf-8"), configured_user.encode("utf-8"))
            and hmac.compare_digest(password.encode("utf-8"),
                                    configured_password.encode("utf-8")))


class LocalBackend(http.client.HTTPConnection):
    """Backend connection over the local control transport (PLAT-H03).

    Linux: AF_UNIX to the dashboard socket path. Windows: loopback TCP
    to 127.0.0.1:<FOREX_AI_DASHBOARD_PORT or 18765> with the per-boot
    bearer token from the owner-only token file. The backend string is
    a socket path, or "127.0.0.1:<port>" for loopback. Never a LAN address.
    """

    def __init__(self, backend: str):
        self.backend = backend
        self.loopback = backend.startswith("127.0.0.1:")
        if self.loopback:
            self.socket_path = None
            self.port = int(backend.split(":", 1)[1])
            super().__init__("127.0.0.1", self.port, timeout=15)
        else:
            self.socket_path = backend
            self.port = 8765
            super().__init__("localhost", 8765, timeout=15)

    @property
    def host_header(self) -> str:
        return f"127.0.0.1:{self.port}" if self.loopback else "localhost:8765"

    def auth_headers(self) -> dict[str, str]:
        """Bearer header for loopback clients; empty on Unix sockets."""
        if not self.loopback:
            return {}
        token = _read_dashboard_token()
        return {"Authorization": f"Bearer {token}"} if token else {}

    def connect(self):
        if self.loopback:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        else:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect((LOOPBACK_HOST, self.port) if self.loopback else self.socket_path)


UnixBackend = LocalBackend  # Backward-compatible alias.


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, network, user, password, backend):
        super().__init__(address, handler)
        self.network = network
        self.owner_user = user
        self.owner_password = password
        self.backend = backend


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ForexAILanViewer"
    sys_version = ""

    def log_message(self, *_):
        # Do not log URL paths, credentials, cookie contents, or client identity.
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        """Never reflect malformed HTTP method/requestline containing a POST body."""
        self.close_connection = True
        self.reply(code, {"error": "HTTP_REQUEST_REJECTED"})

    def send_body(self, status: int, body: bytes, content_type: str,
                  *, cookie: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'self'; "
                         "form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def reply(self, code: int, payload: dict) -> None:
        data = with_error_message(code, payload)
        self.send_body(code, json.dumps(data, separators=(",", ":")).encode(),
                       "application/json")

    def html_login(self, *, incorrect: bool = False) -> None:
        nonce = issue_login_form(self.client_address[0])
        page = LOGIN_PAGE.replace("__CHALLENGE__", nonce).replace(
            "__ERROR__", LOGIN_FAILURE if incorrect else "")
        self.send_body(200 if not incorrect else 401, page.encode(),
                       "text/html; charset=utf-8")

    def redirect(self, dest: str, *, cookie: str | None = None) -> None:
        self.send_response(303)
        self.send_header("Location", dest)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def origin_allowed(self) -> bool:
        # Always validate actual bound address, never X-Forwarded-* headers.
        expected = f"https://{self.server.server_address[0]}:{self.server.server_port}"
        if self.headers.get("Host") != (
                f"{self.server.server_address[0]}:{self.server.server_port}"):
            return False
        site = self.headers.get("Sec-Fetch-Site", "same-origin")
        origin = self.headers.get("Origin")
        # Some browsers send an opaque/null Origin after accepting a local
        # self-signed certificate. Never trust it by itself: require the
        # same-origin Fetch Metadata AND the one-use CSRF challenge below.
        return ((origin == expected and site in ("same-origin", "none"))
                or (origin in (None, "null") and site == "same-origin"))

    def do_POST(self) -> None:
        # Never parse unconsumed POST body bytes as a second HTTP request.
        self.close_connection = True
        address = self.client_address[0]
        route = urlsplit(self.path).path
        if not source_allowed(address, self.server.network):
            return self.reply(403, {"error": "LAN_SOURCE_DENIED"})
        if route not in ("/lan/login", "/lan/logout"):
            return self.reply(405, {"error": "LAN_READ_ONLY"})
        if not self.origin_allowed():
            return self.reply(403, {"error": "ORIGIN_CHECK_FAILED"})
        if route == "/lan/logout":
            revoke_session(self.headers.get("Cookie"))
            return self.redirect("/lan/login", cookie=(
                f"{COOKIE_NAME}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"))
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != (
                "application/x-www-form-urlencoded"):
            return self.reply(415, {"error": "INVALID_CONTENT_TYPE"})
        if len(self.headers.get_all("Content-Length", [])) > 1:
            return self.reply(400, {"error": "DUPLICATE_CONTENT_LENGTH"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.reply(400, {"error": "INVALID_CONTENT_LENGTH"})
        if not 1 <= length <= 640 or self.headers.get("Transfer-Encoding"):
            return self.reply(413, {"error": "INVALID_BODY_SIZE"})
        if login_rate_limited(address):
            # Consume the request body to preserve keep-alive framing.
            self.rfile.read(length)
            return self.reply(429, {"error": "LOGIN_RATE_LIMIT"})
        try:
            form = parse_qs(self.rfile.read(length).decode("utf-8"), strict_parsing=True,
                            keep_blank_values=True, max_num_fields=3)
        except (UnicodeError, ValueError):
            return self.reply(400, {"error": "INVALID_FORM"})
        if (set(form) != {"challenge", "username", "password"} or
                any(len(v) != 1 for v in form.values())):
            return self.reply(400, {"error": "INVALID_FORM"})
        nonce, user, password = (
            form["challenge"][0], form["username"][0], form["password"][0])
        if not consume_login_form(address, nonce):
            return self.reply(403, {"error": "LOGIN_CHALLENGE_REJECTED"})
        ok = credential_matches(user, password, self.server.owner_user,
                                self.server.owner_password)
        if not ok:
            return self.html_login(incorrect=True)
        clear_login_failures(address)
        token = issue_session(address)
        self.redirect("/", cookie=(
            f"{COOKIE_NAME}={token}; Path=/; Secure; HttpOnly; "
            "SameSite=Strict"))

    do_PUT = do_DELETE = do_PATCH = do_POST

    def do_GET(self) -> None:
        srv: Gateway = self.server
        address = self.client_address[0]
        if not source_allowed(address, srv.network):
            return self.reply(403, {"error": "LAN_SOURCE_DENIED"})
        if not allowed_route("GET", self.path):
            return self.reply(404, {"error": "LAN_ROUTE_DENIED"})
        path = urlsplit(self.path).path
        if path == "/lan/login.css":
            return self.send_body(
                200, (Path(__file__).with_name("lan_login.css")).read_bytes(),
                "text/css; charset=utf-8")
        is_stream = path in STREAMS
        logged_in = session_valid(address, self.headers.get("Cookie"), touch_idle=not is_stream)
        if path == "/lan/login":
            return self.redirect("/") if logged_in else self.html_login()
        if not logged_in:
            return self.html_login() if path in STATIC else self.reply(
                401, {"error": "LOGIN_REQUIRED"})
        if path == "/api/lan-capabilities":
            return self.reply(200, {"scope": "viewer", "control_actions": False,
                                    "transport": "HTTPS_LAN_READ_ONLY"})
        backend = LocalBackend(srv.backend)
        if is_stream and not STREAM_SLOTS.acquire(blocking=False):
            return self.reply(429, {"error": "MAX_VIEWER_STREAMS"})
        try:
            headers = {
                "Host": backend.host_header, "Accept": self.headers.get("Accept", "*/*"),
                "Connection": "keep-alive" if is_stream else "close"}
            headers.update(backend.auth_headers())
            cursor = self.headers.get("Last-Event-ID", "")
            if is_stream and cursor.isascii() and cursor.isdecimal() and len(cursor) <= 20:
                headers["Last-Event-ID"] = cursor
            backend.request("GET", self.path, headers=headers)
            response = backend.getresponse()
            mime = response.getheader("Content-Type", "application/octet-stream")
            streaming_response = is_stream and response.status < 400
            self.send_response(response.status)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-cache, no-transform" if streaming_response else "no-store")
            if streaming_response:
                self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'")
            if not streaming_response:
                size_raw = response.getheader("Content-Length")
                try:
                    size_int = int(size_raw) if size_raw is not None else -1
                except ValueError:
                    size_int = -1
                if not 0 <= size_int <= 8_000_000:
                    raise ValueError("UNBOUNDED_RESPONSE")
                body_bytes = response.read(size_int)
                if path in ("/api/status", "/api/equity-history") and "application/json" in mime.lower():
                    try:
                        payload_obj = json.loads(body_bytes.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        payload_obj = None
                    if isinstance(payload_obj, dict):
                        acct_obj = payload_obj.get("account")
                        if isinstance(acct_obj, dict):
                            ident = acct_obj.get("identity")
                            if isinstance(ident, dict):
                                ident.pop("login", None)
                                ident.pop("server", None)
                            acct_obj.pop("login", None)
                            acct_obj.pop("server", None)
                        body_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
            self.end_headers()
            if streaming_response:
                self.wfile.flush()
                while True:
                    line = response.fp.readline()
                    if not line or not session_valid(address, self.headers.get("Cookie"), touch_idle=False):
                        break
                    self.wfile.write(line)
                    if line in (b"\n", b"\r\n"):
                        self.wfile.flush()
            else:
                self.wfile.write(body_bytes)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError, ValueError):
            pass
        finally:
            backend.close()
            if is_stream:
                STREAM_SLOTS.release()


def ephemeral_tls_context(ip: str) -> ssl.SSLContext:
    """Create HTTPS identity entirely in memory; no private key file."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    certificate = (x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Forex-AI LAN Viewer")]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Forex-AI LAN Viewer")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=2))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), critical=False)
        .sign(key, hashes.SHA256()))
    cert_pem = certificate.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    cfd = os.memfd_create("forex-ai-lan-cert", flags=0)
    kfd = os.memfd_create("forex-ai-lan-key", flags=0)
    try:
        os.write(cfd, cert_pem)
        os.write(kfd, key_pem)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(f"/proc/self/fd/{cfd}", f"/proc/self/fd/{kfd}")
        return ctx
    finally:
        os.close(cfd)
        os.close(kfd)


def main() -> None:
    bind = os.getenv("FOREX_AI_LAN_BIND", "")
    if not bind or not ipaddress.ip_address(bind).is_private or bind.startswith("127."):
        raise SystemExit("LAN_BIND_REQUIRED")
    network = ipaddress.ip_network(os.getenv("FOREX_AI_LAN_CIDR", ""), strict=False)
    if network.version != 4 or network.prefixlen < 24 or ipaddress.ip_address(bind) not in network:
        raise SystemExit("LAN_CIDR_MUST_BE_NARROW_AND_INCLUDE_BIND")
    user = os.getenv("FOREX_AI_LAN_USERNAME", "")
    password = os.getenv("FOREX_AI_LAN_PASSWORD", "")
    if not (1 <= len(user) <= 64 and 16 <= len(password) <= 256 and
            re.fullmatch(r"[A-Za-z0-9_.-]+", user)):
        raise SystemExit("LAN_VIEWER_CREDENTIALS_REQUIRED")
    if os.name == "nt":
        configured = os.getenv("FOREX_AI_DASHBOARD_SOCKET", "")
        backend = configured if configured.startswith("127.0.0.1:") else (
            f"127.0.0.1:{os.getenv('FOREX_AI_DASHBOARD_PORT', str(DEFAULT_LOOPBACK_PORT))}")
        try:
            with socket.create_connection(("127.0.0.1", int(backend.split(":", 1)[1])), timeout=2) as probe:
                probe.close()
        except OSError:
            raise SystemExit("OWNER_SOCKET_UNAVAILABLE")
    else:
        backend = os.getenv("FOREX_AI_DASHBOARD_SOCKET", DEFAULT_SOCKET)
        if not os.path.exists(backend):
            raise SystemExit("OWNER_SOCKET_UNAVAILABLE")
    srv = Gateway((bind, 8443), Handler, network=network,
                  user=user, password=password, backend=backend)
    srv.socket = ephemeral_tls_context(bind).wrap_socket(srv.socket, server_side=True)
    srv.serve_forever(poll_interval=.35)


if __name__ == "__main__":
    main()
