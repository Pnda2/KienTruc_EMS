"""Bounded HTTPS to LocalApi bridge. Core owns control and authorization rules.

M2: TLS (--cert/--key, or systemd credentials web.crt/web.key) and login. The session token lives in
an HttpOnly, SameSite=Strict cookie and is added to every request forwarded to Core, which checks
the role. Only STOP and login work without a session.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import signal
import socket
import ssl
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore
from time import monotonic
from typing import Any

from zoe_ems.ipc import FRAME_LIMIT

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
CORE_UNAVAILABLE = "MẤT KẾT NỐI CORE"
MAX_BODY = 3072
COOKIE = "zoe_session"
# Forwarded without a session: STOP is fail-safe, login creates the session.
PUBLIC = {"stop", "login"}
POST_FIELDS = {
    "login": {"user", "password"}, "logout": set(), "whoami": set(),
    "users": set(), "user_add": {"user", "role", "password"}, "user_disable": {"user"},
    "user_password": {"user", "password"},
    "config_list": set(), "config_show": {"version"}, "config_draft": {"changes", "note"},
    "config_rollback": {"version", "note"}, "config_approve": {"version"},
    "config_reject": {"version", "reason"}, "config_apply": {"version"},
    "stop": set(), "revoke": set(), "reset": set(), "enable": set(),
    "mode": {"mode"}, "grant": {"source", "seconds", "lease"},
    "set": {"source", "power_w", "lease", "ttl"},
    "schedule": {"windows"},
    "update_rollback": set(),
}
# Tab "Cập nhật": the .zpkg body is streamed to the Web's StateDirectory (systemd), never into memory.
UPLOAD_NAME = "upload.zpkg"
MAX_UPLOAD = 32 * 1024 * 1024
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


class CoreBusy(Exception):
    """All browser slots for this class of traffic are occupied."""


class CoreClient:
    def __init__(self, path: Path, status_timeout: float = .65, command_timeout: float = 4):
        self.path = path
        self.status_timeout = status_timeout
        self.command_timeout = command_timeout
        # Bound browser traffic below LocalApi's eight clients and reserve STOP capacity.
        self.status_slots = BoundedSemaphore(3)
        self.command_slots = BoundedSemaphore(2)
        self.stop_slots = BoundedSemaphore(1)

    def request(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action in ("status", "events", "whoami"):
            slots, timeout = self.status_slots, self.status_timeout
        elif action == "stop":
            slots, timeout = self.stop_slots, self.status_timeout
        else:
            slots, timeout = self.command_slots, self.command_timeout
        if not slots.acquire(blocking=False):
            raise CoreBusy
        try:
            return self._exchange({"action": action, **payload}, timeout)
        finally:
            slots.release()

    def _exchange(self, message: dict[str, Any], timeout: float) -> dict[str, Any]:
        frame = json.dumps(message, allow_nan=False, separators=(",", ":")).encode() + b"\n"
        if len(frame) > FRAME_LIMIT:
            raise ValueError("LocalApi request too large")
        deadline = monotonic() + timeout
        with self._connect(timeout) as client:
            client.settimeout(max(.001, deadline - monotonic()))
            client.sendall(frame)
            response = bytearray()
            while len(response) < FRAME_LIMIT:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("LocalApi deadline expired")
                client.settimeout(remaining)
                part = client.recv(FRAME_LIMIT - len(response))
                if not part:
                    raise EOFError("LocalApi closed before a complete response")
                response.extend(part)
                if response.endswith(b"\n"):
                    result = json.loads(response)
                    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                        raise ValueError("invalid LocalApi response")
                    return result
        raise ValueError("invalid LocalApi frame size")

    def _connect(self, timeout: float) -> socket.socket:
        if not hasattr(socket, "AF_UNIX"):
            raise OSError("This Python build does not support Unix sockets")
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.settimeout(timeout)
            client.connect(str(self.path))
        except BaseException:
            client.close()
            raise
        return client


class BenchServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address: tuple[str, int], client: CoreClient, tls: ssl.SSLContext | None = None,
                 upload_dir: Path | None = None):
        self.core = client
        self.tls = tls
        state = os.environ.get("STATE_DIRECTORY")
        self.upload_dir = upload_dir if upload_dir is not None else (Path(state) if state else None)
        self.upload_lock = BoundedSemaphore(1)
        self.workers = BoundedSemaphore(16)
        self.assets = {url: (STATIC.joinpath(name).read_bytes(), mime) for url, (name, mime) in ASSETS.items()}
        super().__init__(address, BenchHandler)

    def get_request(self) -> tuple[socket.socket, Any]:
        client, address = super().get_request()
        client.settimeout(2)
        if self.tls is not None:
            # Handshake happens on first read, in the handler thread, under the 2 s timeout.
            client = self.tls.wrap_socket(client, server_side=True, do_handshake_on_connect=False)
        return client, address

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        if self.workers.acquire(blocking=False):
            try:
                super().process_request(request, client_address)
            except BaseException:
                self.workers.release()
                raise
            return
        self.shutdown_request(request)

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.workers.release()


class BenchHandler(BaseHTTPRequestHandler):
    server: BenchServer
    server_version = "ZOE-Bench"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        LOG.debug(format, *args)

    def _body(self, status: HTTPStatus, body: bytes, mime: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for cookie in getattr(self, "cookies_out", ()):
            self.send_header("Set-Cookie", cookie)
        if self.server.tls is not None:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: HTTPStatus, value: dict[str, Any]) -> None:
        self._body(status, json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(),
                   "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, message: str, **details: Any) -> None:
        self._json(status, {"ok": False, "error": message, **details})

    def _valid_host(self) -> bool:
        ip, port = self.connection.getsockname()
        names = {ip}
        hostname = socket.gethostname().lower()
        if hostname:
            names.add(hostname if hostname.endswith(".local") else f"{hostname}.local")
        if ip.startswith("127."):
            names.add("localhost")
        authorities = {f"{name}:{port}" for name in names}
        if port in (80, 443):
            authorities.update(names)
        if self.headers.get_all("Host") and len(self.headers.get_all("Host")) == 1:
            if self.headers["Host"].lower() in authorities:
                return True
        self._error(HTTPStatus.BAD_REQUEST, "Truy cập qua địa chỉ IP hoặc tên .local của thiết bị.")
        return False

    def do_GET(self) -> None:
        if not self._valid_host():
            return
        if self.path in ("/api/status", "/api/events", "/api/whoami", "/api/update_status"):
            self._forward(self.path.rpartition("/")[2], {})
        elif asset := self.server.assets.get(self.path):
            self._body(HTTPStatus.OK, *asset)
        else:
            self._error(HTTPStatus.NOT_FOUND, "Đường dẫn không tồn tại.")

    def do_HEAD(self) -> None:
        if self.path in ASSETS:
            self.do_GET()
        else:
            self._error(HTTPStatus.NOT_FOUND, "Đường dẫn không tồn tại.")

    def do_POST(self) -> None:
        if not self._valid_host():
            return
        prefix, _, action = self.path.rpartition("/")
        if prefix != "/api" or (action not in POST_FIELDS and action != "update_upload"):
            self._error(HTTPStatus.NOT_FOUND, "Thao tác không tồn tại.")
            return
        origin = self.headers.get("Origin")
        scheme = "https" if self.server.tls is not None else "http"
        if (origin is not None and origin != f"{scheme}://{self.headers['Host']}"
                or self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}):
            self._error(HTTPStatus.FORBIDDEN, "Thao tác phải đến từ giao diện Bench.")
            return
        if action == "update_upload":
            self._upload()
            return
        if self.headers.get_content_type() != "application/json":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Yêu cầu application/json.")
            return
        try:
            if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                raise ValueError("invalid content framing")
            length = int(self.headers["Content-Length"])
            if not 1 <= length <= MAX_BODY:
                raise ValueError("invalid content length")
            payload = json.loads(self.rfile.read(length).decode("utf-8"),
                                 parse_constant=reject_constant, parse_float=finite_float)
        except (ValueError, OSError, RecursionError):
            self._error(HTTPStatus.BAD_REQUEST, "JSON không hợp lệ hoặc vượt kích thước cho phép.")
            return
        if not isinstance(payload, dict) or payload.keys() != POST_FIELDS[action]:
            self._error(HTTPStatus.BAD_REQUEST, "Trường dữ liệu của thao tác không hợp lệ.")
            return
        self._forward(action, payload)

    def _upload(self) -> None:
        """Stream a .zpkg to the upload directory, then ask Core (admin, PCS stopped) to stage the install."""
        token = self._token()
        if token is None:
            self._error(HTTPStatus.UNAUTHORIZED, "Cần đăng nhập.", code="login_required")
            return
        if self.server.upload_dir is None:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Web chưa có thư mục tải lên (StateDirectory).")
            return
        if self.headers.get_content_type() != "application/octet-stream" or self.headers.get("Transfer-Encoding"):
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Gửi gói .zpkg dạng application/octet-stream.")
            return
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            size = 0
        if not 0 < size <= MAX_UPLOAD:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"Gói phải từ 1 byte tới {MAX_UPLOAD // 1048576} MB.")
            return
        if not self.server.upload_lock.acquire(blocking=False):
            self._error(HTTPStatus.CONFLICT, "Đang có một lần tải lên khác.")
            return
        try:
            try:  # check role and PCS state before reading the body
                begin = self.server.core.request("update_begin", {"token": token})
            except (CoreBusy, OSError, EOFError, ValueError):
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, CORE_UNAVAILABLE, code="core_unavailable")
                return
            if not begin.get("ok"):
                # Read and discard the body so the browser receives the reason instead of a reset.
                remaining = size
                try:
                    while remaining:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                except OSError:
                    pass
                self.close_connection = True
                self._json(HTTPStatus.CONFLICT, {**begin, "core_connected": True})
                return
            target = self.server.upload_dir / UPLOAD_NAME
            temporary = self.server.upload_dir / (UPLOAD_NAME + ".part")
            digest, remaining = hashlib.sha256(), size
            try:
                with open(temporary, "wb") as handle:
                    while remaining:
                        chunk = self.rfile.read(min(65536, remaining))
                        if not chunk:
                            raise OSError("upload interrupted")
                        digest.update(chunk)
                        handle.write(chunk)
                        remaining -= len(chunk)
                os.replace(temporary, target)
            except OSError:
                temporary.unlink(missing_ok=True)
                self.close_connection = True
                self._error(HTTPStatus.BAD_REQUEST, "Tải lên bị gián đoạn.")
                return
        finally:
            self.server.upload_lock.release()
        self._forward("update_stage", {"sha256": digest.hexdigest(), "size": size})

    def _token(self) -> str | None:
        for header in self.headers.get_all("Cookie", []):
            for part in header.split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE and 16 <= len(value) <= 64 and value.isalnum():
                    return value
        return None

    def _cookie(self, token: str, max_age: int) -> str:
        secure = "; Secure" if self.server.tls is not None else ""
        return f"{COOKIE}={token}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Strict{secure}"

    def _forward(self, action: str, payload: dict[str, Any]) -> None:
        self.cookies_out = []
        token = self._token()
        if action not in PUBLIC:
            if token is None:
                self._error(HTTPStatus.UNAUTHORIZED, "Cần đăng nhập.", code="login_required")
                return
            payload = {**payload, "token": token}
        try:
            response = self.server.core.request(action, payload)
        except CoreBusy:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "Web đang xử lý nhiều yêu cầu.", code="web_busy")
            return
        except (OSError, EOFError, ValueError, RecursionError) as exc:
            LOG.debug("LocalApi %s unavailable: %s", action, exc)
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, CORE_UNAVAILABLE, code="core_unavailable", core_connected=False)
            return
        response["core_connected"] = True
        if action == "login" and response["ok"]:
            self.cookies_out = [self._cookie(response.pop("token"), int(response.get("expires_s", 28800)))]
        elif action == "logout" or (not response["ok"] and response.get("error") == "login required"):
            self.cookies_out = [self._cookie("", 0)]
            if action != "logout":
                self._json(HTTPStatus.UNAUTHORIZED, {**response, "code": "login_required"})
                return
        if action == "grant" and response["ok"]:
            expires = response.get("expires_monotonic")
            if type(expires) in (int, float):
                response["remaining_s"] = max(0, expires - monotonic())
        self._json(HTTPStatus.OK if response["ok"] else HTTPStatus.CONFLICT, response)


def reject_constant(value: str) -> None:
    raise ValueError(value)


def finite_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(value)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--socket", type=Path, default=Path("/run/zoe-ems/core.sock"))
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    parser.add_argument("--cert", type=Path, default=Path(credentials, "web.crt") if credentials else None)
    parser.add_argument("--key", type=Path, default=Path(credentials, "web.key") if credentials else None)
    parser.add_argument("--insecure-http", action="store_true", help="development only: no TLS")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    tls = None
    if not args.insecure_http:
        if args.cert is None or args.key is None:
            parser.error("--cert and --key are required (or --insecure-http for development)")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(args.cert, args.key)

    def terminate(_signum: int, _frame: Any) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    with BenchServer((args.host, args.port), CoreClient(args.socket), tls) as server:
        LOG.info("ZOE Bench Web listening on %s://%s:%d", "https" if tls else "http", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
