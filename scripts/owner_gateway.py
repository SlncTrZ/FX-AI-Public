#!/usr/bin/env python3
"""Authenticated loopback origin for the owner-approved Cloudflare hostname."""
from __future__ import annotations
import http.client
from http.cookies import SimpleCookie
import hmac
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import lan_gateway as auth
    from .owner_network import primary_ipv4
else:
    import lan_gateway as auth
    from owner_network import primary_ipv4

COOKIE_NAME = "__Host-forex_ai_owner"
OWNER_SETUP_READ = frozenset({"/api/owner/setup", "/api/owner/mt5-preview",
                              "/api/owner/execution-switch", "/api/owner/auto-update", "/api/owner/services",
                              "/api/owner/providers", "/api/owner/telegram-bot", "/api/preflight",
                              "/api/owner/close-all", "/api/owner/steward-config"})
OWNER_SETUP_WRITE = frozenset({"/api/owner/settings", "/api/owner/mt5-bind",
                               "/api/owner/mt5-switch", "/api/owner/mt5-login",
                               "/api/owner/mt5-algo-trading",
                               "/api/owner/service-control",
                               "/api/owner/service-active-all",
                               "/api/owner/telegram-test", "/api/owner/telegram-bot",
                               "/api/owner/providers", "/api/owner/providers/test",
                               "/api/owner/instance-config",
                               "/api/owner/execution-switch",
                               "/api/owner/auto-update", "/api/owner/close-all"})
CONTROL_ROUTES = frozenset("/api/control/" + action for action in ("arm", "disarm", "kill", "unkill", "reset_session")) | {"/api/strategy-mode", "/api/visual-receipts"} | OWNER_SETUP_WRITE
READ_ROUTES = auth.READ_API | {"/api/release", "/api/strategies", "/api/execution-readiness", "/api/visual-history", "/api/strategy-ranking", "/api/research-events","/api/condition-confluence", "/api/observation-health", "/api/equity-history", "/api/portfolio-compliance"}
TRANSPORT = "HTTPS_OWNER_TUNNEL"
OWNER_LOCK = threading.RLock()
OWNER_SESSIONS: set[bytes] = set()



def endpoint():
    host = os.environ.get('FOREX_AI_OWNER_BIND', '127.0.0.1')
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        raise SystemExit('OWNER_BIND_INVALID') from None
    port = int(os.environ.get('FOREX_AI_OWNER_PORT', '8765'))
    origin = os.environ.get('FOREX_AI_OWNER_ORIGIN')
    if not origin:
        origin = f'http://{primary_ipv4() if host == "0.0.0.0" else host}:{port}'
    return (host, port), origin


def session_cookie(headers: str | None, name=COOKIE_NAME) -> str | None:
    if not headers or len(headers) > 2048:
        return None
    try:
        cookie = SimpleCookie()
        cookie.load(headers)
        value = cookie.get(name)
        if value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value.value):
            return f"{auth.COOKIE_NAME}={value.value}"
    except Exception:
        pass
    return None


class Gateway(auth.Gateway):
    def __init__(self, address, *, origin, user, password, backend, ui_root=None, release_tag=None, market_db=None, viewer_user=None, viewer_password=None, running_bundle=None):
        parsed = urlsplit(origin)
        direct = origin.startswith('http://')
        if direct:
            ip = ipaddress.IPv4Address(parsed.hostname or '')
            if origin != f'http://{ip}:{address[1]}' or not 1 <= address[1] <= 65535:
                raise ValueError('EXACT_HTTP_IPV4_ORIGIN_REQUIRED')
            ipaddress.IPv4Address(address[0])
        elif (parsed.scheme != "https" or not parsed.hostname or parsed.path
                or parsed.query or parsed.fragment or parsed.username or parsed.password
                or parsed.netloc != parsed.hostname):
            raise ValueError("EXACT_HTTPS_PUBLIC_ORIGIN_REQUIRED")
        if not direct and address[0] != "127.0.0.1":
            raise ValueError("OWNER_GATEWAY_LOOPBACK_ONLY")
        if release_tag is not None and not re.fullmatch(r"v0\.[0-9]+\.[0-9]+", release_tag):
            raise ValueError("OWNER_RELEASE_TAG_INVALID")
        self.market_db = Path(market_db) if market_db else None
        if viewer_user and viewer_password and viewer_user == user:
            raise ValueError("VIEWER_USERNAME_MUST_DIFFER_FROM_OWNER")
        self.viewer_user = viewer_user if viewer_password else None
        self.viewer_password = viewer_password if viewer_user else None
        self.release_tag = release_tag
        self.running_bundle = running_bundle
        self.public_origin = origin
        self.public_host = parsed.netloc
        self.cookie_name = 'forex_ai_owner_lan' if direct else COOKIE_NAME
        self.cookie_flags = (' ' if direct else ' Secure; ') + 'HttpOnly; SameSite=Strict'
        self.transport = 'HTTP_OWNER_DIRECT' if direct else TRANSPORT
        self.ui_root = Path(ui_root) if ui_root is not None else None
        super().__init__(address, Handler, network=ipaddress.ip_network("0.0.0.0/0" if direct else "127.0.0.0/8"),
                         user=user, password=password, backend=backend)


class Handler(auth.Handler):
    server_version = "ForexAIOwnerGateway"
    timeout = 15

    def send_header(self, keyword, value):
        # A no-referrer document makes real browser form POSTs send Origin:null.
        # Apply consistently to inherited login/redirect helpers as well as UI.
        # Referrals stay inside this origin; strict Origin validation stays intact.
        if keyword.lower() == "referrer-policy":
            value = "same-origin"
        super().send_header(keyword, value)

    def _address(self):
        # Never derive security/session/rate-limit identity from forwarded headers
        # unless explicitly behind a trusted Cloudflare loopback tunnel.
        if os.environ.get("FOREX_AI_TRUSTED_CLOUDFLARE_TUNNEL") == "1" and self.client_address[0] == "127.0.0.1":
            cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
            if cf_ip:
                try:
                    return str(ipaddress.ip_address(cf_ip))
                except ValueError:
                    pass
        return self.client_address[0]

    def _route(self):
        if (not auth.source_allowed(self.client_address[0], self.server.network)
                or len(self.headers.get_all("Host", [])) != 1
                or self.headers.get("Host") != self.server.public_host
                or len(self.path) > auth.MAX_PATH):
            return None
        try:
            parsed = urlsplit(self.path)
            if parsed.scheme or parsed.netloc or parsed.fragment:
                return None
            return parsed.path
        except ValueError:
            return None

    def origin_allowed(self):
        return (self.headers.get("Origin") == self.server.public_origin
                and self.headers.get("Sec-Fetch-Site", "same-origin") in ("same-origin", "none"))

    def _authenticated(self, touch_idle: bool = True):
        return auth.session_valid(self._address(), session_cookie(self.headers.get("Cookie"), self.server.cookie_name), touch_idle=touch_idle)

    def _role(self):
        cookie = session_cookie(self.headers.get("Cookie"), self.server.cookie_name)
        if not auth.session_valid(self._address(), cookie):
            return None
        token = auth.cookie_token(cookie)
        # A lost role record must never upgrade a viewer to Owner.
        with OWNER_LOCK:
            return "owner" if token and auth.digest_value(token) in OWNER_SESSIONS else "viewer"

    def html_login(self, *, incorrect=False):
        nonce = auth.issue_login_form(self._address())
        page = auth.LOGIN_PAGE.replace("__CHALLENGE__", nonce).replace(
            "__ERROR__", auth.LOGIN_FAILURE if incorrect else "")
        page = page.replace('<meta name="referrer" content="no-referrer">',
                            '<meta name="referrer" content="same-origin">')
        page = page.replace("Secure LAN Viewer", "Owner Command Center").replace(
            "LAN VIEWER ACCOUNT", "OWNER ACCOUNT").replace("LAN VIEWER", "OWNER ACCESS").replace(
            "Read-only terminal", "Owner controls").replace("UNLOCK VIEWER", "SIGN IN")
        start = page.index('<p class="notice">')
        end = page.index("</p>", start) + 4
        page = page[:start] + page[end:]
        page = page.replace("LAN ACCESS · NO TRADE CONTROL · SESSION EXPIRES AUTOMATICALLY",
                            "OWNER ACCESS · AUTHENTICATED SESSION")
        self.send_body(401 if incorrect else 200, page.encode(), "text/html; charset=utf-8")

    def do_GET(self):
        if (self.path == "/_release_probe" and self.client_address[0] == "127.0.0.1"
                and self.headers.get_all("Host", []) == [f"127.0.0.1:{self.server.server_port}"]
                and self.server.running_bundle is not None):
            return self.reply(200, {**self.server.running_bundle, "pid": os.getpid()})
        route = self._route()
        if route is None:
            return self.reply(403, {"error": "OWNER_HOST_OR_SOURCE_DENIED"})
        if route == "/lan/login.css":
            return self.send_body(200, Path(auth.__file__).with_name("lan_login.css").read_bytes(),
                                  "text/css; charset=utf-8")
        if route == "/lan/login":
            return self.redirect("/") if self._authenticated() else self.html_login()
        allowed = route in auth.STATIC or route in READ_ROUTES or route in OWNER_SETUP_READ or route == "/api/lan-capabilities" or auth.ASSET.fullmatch(route)
        if not allowed:
            return self.reply(404, {"error": "OWNER_ROUTE_DENIED"})
        if not self._authenticated(touch_idle=route not in auth.STREAMS):
            return self.html_login() if route in auth.STATIC else self.reply(401, {"error": "LOGIN_REQUIRED"})
        if route in OWNER_SETUP_READ and self._role() != "owner":
            return self.reply(403, {"error": "VIEWER_READ_ONLY"})
        if route == "/api/lan-capabilities":
            role = self._role()
            rel_tag = getattr(self.server, "release_tag", None)
            pkg_ver = None
            if isinstance(rel_tag, str) and rel_tag:
                try:
                    from forex_ai import __version__ as _pkg_ver
                    pkg_ver = _pkg_ver
                except Exception:
                    pkg_ver = rel_tag.removeprefix("v")
            return self.reply(200, {"scope": role, "control_actions": role == "owner",
                                   "authenticated": True, "transport": self.server.transport,
                                   "origin": self.server.public_origin,
                                   **({"release_tag": rel_tag} if rel_tag else {}),
                                   **({"package_version": pkg_ver} if pkg_ver else {})})
        if route in ("/api/regimes","/api/research-events","/api/condition-confluence") and self.server.market_db:
            try:
                # Pure stdlib module: independent of installed trading core.
                import importlib.util
                module_path = Path(__file__).resolve().parents[1] / "src/forex_ai/dashboard/market_projection.py"
                spec = importlib.util.spec_from_file_location("owner_market_projection", module_path)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                if route == "/api/condition-confluence":
                    return self.reply(200,module.read_condition_confluence(self.server.market_db))
                if route == "/api/research-events":
                    query=parse_qs(urlsplit(self.path).query)
                    value=query.get("since",["0"])[0]
                    if not value.isdigit() or len(value)>18:
                        return self.reply(400, {"error":"INVALID_CURSOR"})
                    threshold=.5
                    if self.server.ui_root:
                        config_path=self.server.ui_root / "assets/configUI.json"
                        if config_path.is_file():
                            config=json.loads(config_path.read_text())
                            threshold=config.get("news",{}).get("meteorThreshold",.5)
                    if type(threshold) not in (float,int) or not __import__("math").isfinite(threshold) or not 0<=threshold<=1:
                        return self.reply(503,{"error":"NEWS_POLICY_UNAVAILABLE"})
                    return self.reply(200,module.read_research_events(self.server.market_db,since=int(value),news_threshold=threshold))
                return self.reply(200, module.read_regimes(self.server.market_db))
            except (OSError, ValueError, __import__("sqlite3").Error):
                return self.reply(503, {"error": "MARKET_OBSERVATION_UNAVAILABLE"})
        if self.server.ui_root and (route in auth.STATIC or auth.ASSET.fullmatch(route)):
            file = self.server.ui_root / ("index.html" if route in auth.STATIC else route.lstrip("/"))
            if not file.is_file() or file.stat().st_size > 8_000_000:
                return self.reply(404, {"error": "ASSET_UNAVAILABLE"})
            return self._asset(file)
        return self._proxy("GET", route)

    def _asset(self, file):
        body = file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(file.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _security_headers(self, *, stream=False):
        self.send_header("Cache-Control", "no-cache, no-transform" if stream else "no-store")
        if stream:
            self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

    def _body(self, maximum):
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
            raise ValueError("INVALID_BODY_FRAMING")
        length = int(self.headers["Content-Length"])
        if not 1 <= length <= maximum:
            raise ValueError("INVALID_BODY_SIZE")
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("INCOMPLETE_BODY")
        return data

    def do_POST(self):
        self.close_connection = True
        route = self._route()
        if route is None:
            return self.reply(403, {"error": "OWNER_HOST_OR_SOURCE_DENIED"})
        if route == "/api/news/ingest":
            return self._news_ingest()
        if not self.origin_allowed():
            return self.reply(403, {"error": "ORIGIN_CHECK_FAILED"})
        if route == "/lan/logout":
            cookie = session_cookie(self.headers.get("Cookie"), self.server.cookie_name)
            token = auth.cookie_token(cookie)
            if token:
                with OWNER_LOCK:
                    OWNER_SESSIONS.discard(auth.digest_value(token))
            auth.revoke_session(cookie)
            return self.redirect("/lan/login", cookie=f"{self.server.cookie_name}=; Path=/;{self.server.cookie_flags}; Max-Age=0")
        if route == "/lan/login":
            return self._login()
        if route not in CONTROL_ROUTES:
            return self.reply(405, {"error": "OWNER_ROUTE_DENIED"})
        role = self._role()
        if role is None:
            return self.reply(401, {"error": "LOGIN_REQUIRED"})
        if role != "owner":
            return self.reply(403, {"error": "VIEWER_READ_ONLY"})
        if (self.headers.get("X-Forex-AI-Action") != "operator-v1"
                or self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"):
            return self.reply(403, {"error": "OWNER_ACTION_HEADER_REQUIRED"})
        try:
            max_bytes = 16384 if route in ("/api/owner/providers", "/api/owner/providers/test") else 2048
            body = self._body(max_bytes)
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            return self.reply(400, {"error": "INVALID_CONTROL_BODY"})
        return self._proxy("POST", route, body)

    def _news_ingest(self):
        """Server-to-server webhook authenticated by a shared Bearer key (no cookie)."""
        expected = os.environ.get("NEWS_INGEST_API_KEY", "")
        if not expected:
            return self.reply(503, {"error": "NEWS_INGEST_UNAVAILABLE"})
        if not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {expected}"):
            return self.reply(401, {"error": "NEWS_INGEST_UNAUTHORIZED"})
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self.reply(415, {"error": "INVALID_CONTENT_TYPE"})
        try:
            body = self._body(250 * 1024)
        except ValueError as exc:
            reason = str(exc)
            if "SIZE" in reason:
                return self.reply(413, {"error": "NEWS_INGEST_BODY_TOO_LARGE"})
            return self.reply(400, {"error": "INVALID_BODY_FRAMING"})
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            return self.reply(400, {"error": "INVALID_JSON"})
        return self._proxy("POST", "/api/news/ingest", body)

    def _login(self):
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
            return self.reply(415, {"error": "INVALID_CONTENT_TYPE"})
        if auth.login_rate_limited(self._address()):
            return self.reply(429, {"error": "LOGIN_RATE_LIMIT"})
        try:
            form = parse_qs(self._body(640).decode(), strict_parsing=True,
                            keep_blank_values=True, max_num_fields=3)
            if set(form) != {"username", "password", "challenge"} or any(len(v) != 1 for v in form.values()):
                raise ValueError()
        except (ValueError, UnicodeError):
            return self.reply(400, {"error": "INVALID_FORM"})
        if not auth.consume_login_form(self._address(), form["challenge"][0]):
            return self.reply(403, {"error": "LOGIN_CHALLENGE_REJECTED"})
        owner_ok = auth.credential_matches(form["username"][0], form["password"][0],
                                           self.server.owner_user, self.server.owner_password)
        viewer_ok = bool(self.server.viewer_user and self.server.viewer_password
                         and auth.credential_matches(form["username"][0], form["password"][0],
                             self.server.viewer_user, self.server.viewer_password))
        if not (owner_ok or viewer_ok):
            return self.html_login(incorrect=True)
        auth.clear_login_failures(self._address())
        token = auth.issue_session(self._address())
        if owner_ok:
            # Prune only sessions the authentication layer has already expired.
            # Do not clear live roles on overflow: that could elevate access.
            with auth.STATE_LOCK:
                active_sessions = set(auth.SESSIONS)
            with OWNER_LOCK:
                OWNER_SESSIONS.intersection_update(active_sessions)
                OWNER_SESSIONS.add(auth.digest_value(token))
        return self.redirect("/", cookie=f"{self.server.cookie_name}={token}; Path=/;{self.server.cookie_flags}")

    def _proxy(self, method, route, body=None):
        backend = auth.LocalBackend(self.server.backend)
        if route == "/api/owner/close-all":
            backend.timeout = 100  # Broker dispatch and evidence readback are synchronous.
        stream = method == "GET" and route in auth.STREAMS
        if stream and not auth.STREAM_SLOTS.acquire(blocking=False):
            return self.reply(429, {"error": "MAX_OWNER_STREAMS"})
        started = False
        try:
            headers = {"Host": backend.host_header, "Accept": self.headers.get("Accept", "*/*"),
                       "Connection": "close", "Accept-Encoding": "identity"}
            headers.update(backend.auth_headers())
            cursor = self.headers.get("Last-Event-ID", "")
            if stream and cursor.isascii() and cursor.isdecimal() and len(cursor) <= 20:
                headers["Last-Event-ID"] = cursor
            if method == "POST":
                # Rewrite only AFTER public-origin, session and action validation.
                headers.update({"Origin": f"http://{backend.host_header}", "X-Forex-AI-Action": "operator-v1",
                                "Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"})
                versions = self.headers.get_all("X-Forex-AI-Release", [])
                if len(versions) == 1 and versions[0].strip():
                    headers["X-Forex-AI-Release"] = versions[0].strip()
                elif route in {"/api/control/kill", "/api/control/disarm", "/api/news/ingest"}:
                    if self.server.running_bundle and self.server.running_bundle.get("release_id"):
                        headers["X-Forex-AI-Release"] = self.server.running_bundle["release_id"]
                else:
                    return self.reply(428, {"error": "RELEASE_HEADER_REQUIRED"})
            backend.request(method, self.path, body=body, headers=headers)
            response = backend.getresponse()
            streaming_response = stream and response.status < 400
            if not streaming_response:
                length = int(response.getheader("Content-Length", "-1"))
                if not 0 <= length <= 8_000_000:
                    raise ValueError("UNBOUNDED_BACKEND_RESPONSE")
                content = response.read(length + 1)
                if len(content) != length:
                    raise ValueError("INCOMPLETE_BACKEND_RESPONSE")
            self.send_response(response.status)
            self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
            if not streaming_response:
                self.send_header("Content-Length", str(len(content)))
            self._security_headers(stream=streaming_response)
            self.end_headers()
            started = True
            if streaming_response:
                while True:
                    line = response.fp.readline()
                    if not line or not self._authenticated(touch_idle=False):
                        break
                    self.wfile.write(line)
                    if line in (b"\n", b"\r\n"):
                        self.wfile.flush()
            else:
                self.wfile.write(content)
        except (OSError, ValueError, http.client.HTTPException):
            if not started:
                self.reply(502, {"error": "OWNER_BACKEND_UNAVAILABLE"})
        finally:
            backend.close()
            if stream:
                auth.STREAM_SLOTS.release()
                self.close_connection = True

    def _reject_method(self):
        self.close_connection = True
        self.reply(405, {"error": "METHOD_NOT_ALLOWED"})

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _reject_method


def _owner_ui_root(root: Path) -> Path:
    dashboard = root / "dashboard/ui/dist"
    configured = Path(os.environ.get("FOREX_AI_OWNER_UI_ROOT", dashboard)).resolve()
    if configured == root / "ui/dist" and not (configured / "build-integrity.json").exists():
        stamp = dashboard / "build-integrity.json"
        if stamp.is_file() and stamp.resolve() == stamp:
            return dashboard
    return configured


def main():
    address, origin = endpoint()
    user = os.environ.get("FOREX_AI_OWNER_USERNAME", "")
    password = os.environ.get("FOREX_AI_OWNER_PASSWORD", "")
    if not (1 <= len(user) <= 64 and 8 <= len(password) <= 256):
        raise SystemExit("OWNER_CREDENTIALS_REQUIRED")
    root = Path(__file__).resolve().parents[1]
    ui_root = _owner_ui_root(root)
    from forex_ai.release_identity import read_running_bundle
    running_bundle = read_running_bundle(root, ui_root)
    if not (ui_root / "index.html").is_file():
        raise SystemExit("OWNER_UI_BUILD_REQUIRED")
    if os.name == "nt":
        configured = os.environ.get("FOREX_AI_DASHBOARD_SOCKET", "")
        backend = configured if configured.startswith("127.0.0.1:") else (
            f"127.0.0.1:{os.environ.get('FOREX_AI_DASHBOARD_PORT', str(auth.DEFAULT_LOOPBACK_PORT))}")
        try:
            import socket as _socket
            with _socket.create_connection(("127.0.0.1", int(backend.split(":", 1)[1])), timeout=2) as probe:
                probe.close()
        except OSError:
            raise SystemExit("OWNER_SOCKET_UNAVAILABLE")
    else:
        backend = os.environ.get("FOREX_AI_DASHBOARD_SOCKET", auth.DEFAULT_SOCKET)
        if not Path(backend).is_socket():
            raise SystemExit("OWNER_SOCKET_UNAVAILABLE")
    manifest = json.loads(Path(__file__).resolve().parents[1].joinpath("owner_manifest.json").read_text())
    tag = manifest.get("release_tag")
    if not isinstance(tag, str) or not re.fullmatch(r"v0\.[0-9]+\.[0-9]+", tag):
        raise SystemExit("OWNER_TAGGED_MANIFEST_REQUIRED")
    if running_bundle is not None and tag != running_bundle["release_tag"]:
        raise SystemExit("OWNER_RELEASE_MANIFEST_MISMATCH")
    srv = Gateway(address,
                  origin=origin, user=user, password=password, backend=backend, ui_root=ui_root, release_tag=tag,
                  market_db=os.environ.get("FOREX_AI_OWNER_MARKET_DB"),
                  viewer_user=os.environ.get("FOREX_AI_VIEWER_USERNAME", "viewer"),
                  viewer_password=os.environ.get("FOREX_AI_VIEWER_PASSWORD"), running_bundle=running_bundle)
    srv.serve_forever(poll_interval=.35)


if __name__ == "__main__":
    main()
