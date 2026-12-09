"""HTTP integration and LocalApi framing. Linux uses a real Unix socket."""
from __future__ import annotations

import http.client
import hashlib
import json
import socket
import socketserver
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread
import shutil
import ssl
import subprocess
from time import monotonic

TOKEN = "0123456789abcdef0123456789abcdef"
SESSION = {"Cookie": f"zoe_session={TOKEN}"}

from zoe_ems.web.server import BenchServer, CoreClient


class LocalApiStub(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        request = json.loads(self.rfile.readline(4096))
        self.server.requests.append(request)
        action = request["action"]
        if action == "status" and self.server.pause_status:
            self.server.status_entered.set()
            self.server.release_status.wait(2)
        response = {"ok": True}
        if action not in ("stop", "login") and request.get("token") != TOKEN:
            response = {"ok": False, "error": "login required"}
        elif action == "login":
            response = {"ok": request["password"] == "olga-pass"} | (
                {"token": TOKEN, "user": "olga", "role": "operator", "expires_s": 600}
                if request["password"] == "olga-pass" else {"error": "invalid user or password"})
        elif action == "status":
            response.update(mode="LOCAL", lease_source="LOCAL", enabled=False,
                            channels={"meter.p_grid": {"value": 50000, "quality": "GOOD", "age_ms": 8}},
                            last_result={"action": "SET_P", "requested_w": 50000, "sent_w": 30000})
        elif action == "grant":
            response.update(lease="local-lease", expires_monotonic=monotonic() + request["seconds"])
        elif action == "set" and request["lease"] != "local-lease":
            response = {"ok": False, "error": "command locked, invalid, or lease denied"}
        elif action == "enable" and self.server.fault:
            response = {"ok": False, "error": "clear FAULT, choose operating mode and check guard"}
        elif action == "reset":
            self.server.fault = False
        elif action == "update_begin" and self.server.fault:
            response = {"ok": False, "error": "update only while the PCS is stopped and not enabled (STOP, MAINTENANCE)"}
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except OSError:
            pass


def serve(server: socketserver.BaseServer) -> Thread:
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
    thread.start()
    return thread


def listener(path: Path, client: CoreClient):
    if hasattr(socketserver, "ThreadingUnixStreamServer"):
        core = socketserver.ThreadingUnixStreamServer(str(path), LocalApiStub)
    else:
        core = socketserver.ThreadingTCPServer(("127.0.0.1", 0), LocalApiStub)
        # This test-only replacement exercises the same LocalApi frames on Python without AF_UNIX.
        client._connect = lambda timeout: socket.create_connection(core.server_address, timeout)
    core.daemon_threads = True
    core.requests = []
    core.fault = True
    core.pause_status = False
    core.status_entered = Event()
    core.release_status = Event()
    return core


class WebTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="zweb-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "core.sock"
        self.client = CoreClient(self.path, status_timeout=.25)
        self.web = BenchServer(("127.0.0.1", 0), self.client)
        self._start(self.web)

    def _start(self, server: socketserver.BaseServer) -> None:
        thread = serve(server)
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

    def _stub(self):
        core = listener(self.path, self.client)
        self._start(core)
        self.addCleanup(core.release_status.set)
        return core

    def http(self, method: str, route: str, payload=None, headers=None, session=True, raw=False):
        connection = http.client.HTTPConnection(*self.web.server_address, timeout=2)
        headers = dict(headers or {})
        if session:
            headers.setdefault("Cookie", SESSION["Cookie"])
        body = None
        if payload is not None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload)
            headers.setdefault("Content-Type", "application/json")
        try:
            connection.request(method, route, body, headers)
            response = connection.getresponse()
            data = response.read()
            if response.getheader("Content-Type").startswith("application/json"):
                data = json.loads(data)
            if raw:
                return response.status, data, response
            return response.status, data
        finally:
            connection.close()

    def test_status_and_local_assets(self):
        core = self._stub()
        status, body = self.http("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertTrue(body["core_connected"])
        self.assertEqual(body["channels"]["meter.p_grid"]["value"], 50000)
        self.assertEqual(body["last_result"]["sent_w"], 30000)
        self.assertEqual(core.requests, [{"action": "status", "token": TOKEN}])
        for asset in ("/", "/app.css", "/app.js"):
            code, contents = self.http("GET", asset)
            self.assertEqual(code, 200)
            self.assertTrue(contents)
        self.assertIn(b"STOP", self.http("GET", "/")[1])

    def test_mode_grant_set_stop_reset_enable_and_revoke(self):
        core = self._stub()
        self.assertEqual(self.http("POST", "/api/mode", {"mode": "LOCAL"})[0], 200)
        code, granted = self.http("POST", "/api/grant", {"source": "LOCAL", "seconds": 15, "lease": None})
        self.assertEqual(code, 200)
        self.assertEqual(granted["lease"], "local-lease")
        self.assertGreater(granted["remaining_s"], 14)
        self.assertLessEqual(granted["remaining_s"], 15)
        power = {"source": "LOCAL", "lease": granted["lease"], "ttl": 5, "power_w": 50000}
        self.assertEqual(self.http("POST", "/api/set", power)[0], 200)
        self.assertEqual(self.http("POST", "/api/stop", {})[0], 200)
        code, denied = self.http("POST", "/api/enable", {})
        self.assertEqual(code, 409)
        self.assertIn("clear FAULT", denied["error"])
        self.assertEqual(self.http("POST", "/api/reset", {})[0], 200)
        self.assertEqual(self.http("POST", "/api/enable", {})[0], 200)
        self.assertEqual(self.http("POST", "/api/revoke", {})[0], 200)
        expected = [
            {"action": "mode", "mode": "LOCAL"}, {"action": "grant", "source": "LOCAL", "seconds": 15, "lease": None},
            {"action": "set", **power}, {"action": "stop"}, {"action": "enable"}, {"action": "reset"},
            {"action": "enable"}, {"action": "revoke"},
        ]
        self.assertEqual(core.requests, [item if item["action"] == "stop" else item | {"token": TOKEN} for item in expected])

    def test_login_cookie_and_unauthenticated_access(self):
        core = self._stub()
        code, body = self.http("GET", "/api/status", session=False)
        self.assertEqual((code, body["code"]), (401, "login_required"))
        self.assertEqual(self.http("POST", "/api/mode", {"mode": "AUTO"}, session=False)[0], 401)
        self.assertEqual(core.requests, [])
        # STOP never needs a session (fail-safe).
        self.assertEqual(self.http("POST", "/api/stop", {}, session=False)[0], 200)
        self.assertEqual(core.requests, [{"action": "stop"}])
        code, body = self.http("POST", "/api/login", {"user": "olga", "password": "bad"}, session=False)
        self.assertEqual(code, 409)
        code, body, response = self.http("POST", "/api/login", {"user": "olga", "password": "olga-pass"},
                                         session=False, raw=True)
        self.assertEqual((code, body["role"]), (200, "operator"))
        self.assertNotIn("token", body)
        cookie = response.getheader("Set-Cookie")
        self.assertIn(f"zoe_session={TOKEN}", cookie)
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Secure", cookie)  # plain HTTP test server; TLS adds Secure
        code, body, response = self.http("GET", "/api/status", None, {"Cookie": "zoe_session=" + "e" * 32},
                                         session=False, raw=True)
        self.assertEqual(code, 401)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))
        code, _, response = self.http("POST", "/api/logout", {}, raw=True)
        self.assertEqual(code, 200)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))

    def test_config_routes_forward_exact_fields(self):
        core = self._stub()
        self.assertEqual(self.http("POST", "/api/config_approve", {"version": 3})[0], 200)
        self.assertEqual(self.http("POST", "/api/config_approve", {"version": 3, "token": "x"})[0], 400)
        draft = {"changes": [["site", "strategy.peak_target_w", 50000]], "note": "peak"}
        self.assertEqual(self.http("POST", "/api/config_draft", draft)[0], 200)
        self.assertEqual(core.requests, [{"action": "config_approve", "version": 3, "token": TOKEN},
                                         {"action": "config_draft", **draft, "token": TOKEN}])

    def test_update_upload_streams_to_state_dir_then_stages(self):
        upload = Path(tempfile.mkdtemp(prefix="zup-"))
        self.addCleanup(shutil.rmtree, upload, True)
        self.web = BenchServer(("127.0.0.1", 0), self.client, upload_dir=upload)
        self._start(self.web)
        core = self._stub()
        package = b"zpkg" * 50000
        octet = {"Content-Type": "application/octet-stream"}
        # PCS not idle (stub fault flag): Core refuses before the body is stored
        code, body = self.http("POST", "/api/update_upload", package, octet)
        self.assertEqual(code, 409)
        self.assertFalse((upload / "upload.zpkg").exists())
        core.fault = False
        self.assertEqual(self.http("POST", "/api/update_upload", package, octet, session=False)[0], 401)
        self.assertEqual(self.http("POST", "/api/update_upload", b"{}")[0], 415)
        code, body = self.http("POST", "/api/update_upload", package, octet)
        self.assertEqual(code, 200)
        self.assertEqual((upload / "upload.zpkg").read_bytes(), package)
        stage = core.requests[-1]
        self.assertEqual(stage, {"action": "update_stage", "sha256": hashlib.sha256(package).hexdigest(),
                                 "size": len(package), "token": TOKEN})
        self.assertEqual(self.http("GET", "/api/update_status")[0], 200)
        self.assertEqual(self.http("POST", "/api/update_rollback", {})[0], 200)
        self.assertEqual(core.requests[-1], {"action": "update_rollback", "token": TOKEN})

    def test_preserves_core_refusal(self):
        self._stub()
        code, result = self.http("POST", "/api/set", {"source": "REMOTE", "lease": "wrong",
                                                     "ttl": 5, "power_w": -50000})
        self.assertEqual(code, 409)
        self.assertTrue(result["core_connected"])
        self.assertEqual(result["error"], "command locked, invalid, or lease denied")

    def test_missing_core_socket_and_available_ui(self):
        for method, route, payload in (("GET", "/api/status", None), ("POST", "/api/stop", {})):
            code, result = self.http(method, route, payload)
            self.assertEqual(code, 503)
            self.assertFalse(result["core_connected"])
            self.assertEqual(result["code"], "core_unavailable")
        self.assertEqual(self.http("GET", "/")[0], 200)

    def test_hung_core_status_has_deadline_and_does_not_block_stop(self):
        core = self._stub()
        core.pause_status = True
        with ThreadPoolExecutor(max_workers=1) as executor:
            waiter = executor.submit(self.http, "GET", "/api/status")
            self.assertTrue(core.status_entered.wait(1))
            self.assertEqual(self.http("POST", "/api/stop", {})[0], 200)
            code, result = waiter.result(timeout=1)
        self.assertEqual(code, 503)
        self.assertEqual(result["code"], "core_unavailable")
        core.release_status.set()

    def test_rejects_cross_origin_and_payload_override(self):
        core = self._stub()
        self.assertEqual(self.http("POST", "/api/stop", {}, {"Origin": "http://example.test"})[0], 403)
        self.assertEqual(self.http("POST", "/api/stop", {}, {"Host": "example.test:8080"})[0], 400)
        self.assertEqual(self.http("POST", "/api/stop", {}, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.http("POST", "/api/mode", {"mode": "AUTO", "action": "enable"})[0], 400)
        self.assertEqual(self.http("POST", "/api/grant", b'{"source":"LOCAL","seconds":1e400,"lease":null}')[0], 400)
        self.assertEqual(self.http("POST", "/api/unknown", {})[0], 404)
        self.assertEqual(core.requests, [])
        host, port = self.web.server_address
        self.assertEqual(self.http("POST", "/api/stop", {}, {"Origin": f"http://{host}:{port}"})[0], 200)


@unittest.skipUnless(shutil.which("openssl"), "openssl not installed")
class TlsTests(unittest.TestCase):
    def test_https_only_with_secure_cookie(self):
        temporary = tempfile.TemporaryDirectory(prefix="ztls-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                        "-days", "1", "-subj", "/CN=localhost", "-keyout", str(root / "k"), "-out", str(root / "c")],
                       check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(root / "c", root / "k")
        client = CoreClient(root / "core.sock", status_timeout=.25)
        web = BenchServer(("127.0.0.1", 0), client, context)
        thread = serve(web)
        self.addCleanup(web.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(web.shutdown)
        core = listener(root / "core.sock", client)
        core_thread = serve(core)
        self.addCleanup(core.server_close)
        self.addCleanup(core_thread.join, 2)
        self.addCleanup(core.shutdown)
        host, port = web.server_address
        # Plain HTTP on the TLS port gets no answer.
        plain = http.client.HTTPConnection(host, port, timeout=2)
        with self.assertRaises((OSError, http.client.HTTPException)):
            plain.request("GET", "/")
            plain.getresponse()
        plain.close()
        verify = ssl.create_default_context(cafile=str(root / "c"))
        verify.check_hostname = False
        secure = http.client.HTTPSConnection(host, port, timeout=2, context=verify)
        body = json.dumps({"user": "olga", "password": "olga-pass"})
        secure.request("POST", "/api/login", body, {"Content-Type": "application/json",
                                                     "Origin": f"https://{host}:{port}"})
        response = secure.getresponse()
        response.read()
        self.assertEqual(response.status, 200)
        self.assertIn("Secure", response.getheader("Set-Cookie"))
        self.assertIsNotNone(response.getheader("Strict-Transport-Security"))
        secure.close()
