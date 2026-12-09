"""Cloud sim UI: web trên laptop đóng vai ZOE EMS Cloud (giao thức ZOE v1 qua MQTT TLS, user "cloud").

Chạy:  python laptop_tools/cloud_ui.py [--host 192.168.4.108] [--sites bench] [--http 9003]
Mở:    http://localhost:9003
Xem site online/offline, telemetry, sự kiện; gửi lệnh REMOTE (grant → giữ SET_P → revoke) và STOP.
Cloud không chọn được REMOTE hay Enable: người vận hành tại tủ làm việc đó.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
import sys
import threading
import time
import uuid
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from zoe_ems.mqtt import Client  # noqa: E402
from zoe_ems.station import lease_id  # noqa: E402

TTL_S = 5.0
MAX_POWER_W = 100_000


class Site:
    def __init__(self, name: str):
        self.name = name
        self.status = "?"          # online/offline (retained, MQTT will)
        self.telemetry: dict = {}
        self.telemetry_at = 0.0
        self.events: deque = deque(maxlen=50)
        self.job: dict | None = None  # lệnh REMOTE đang giữ
        self.last: str = ""
        self.rtt_ms: int | None = None


class Cloud:
    def __init__(self, args):
        self.args = args
        self.sites = {name: Site(name) for name in args.sites}
        self.replies: dict[str, asyncio.Future] = {}
        self.client: Client | None = None
        self.connected = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self.tasks: dict[str, asyncio.Task] = {}

    async def on_message(self, topic: str, payload: bytes) -> None:
        parts = topic.split("/")  # zoe/<site>/<name>
        site = self.sites.get(parts[1]) if len(parts) == 3 else None
        if site is None:
            return
        name = parts[2]
        if name == "status":
            site.status = payload.decode()
            return
        data = json.loads(payload).get("data", {})
        if name == "telemetry":
            site.telemetry, site.telemetry_at = data, time.time()
        elif name == "event":
            details = {k: v for k, v in data.items() if k not in ("id", "utc", "kind")}
            site.events.appendleft({"t": time.strftime("%H:%M:%S", time.localtime(data.get("utc", 0))),
                                    "kind": data.get("kind"), "detail": json.dumps(details, ensure_ascii=False)[:160]})
        elif name == "reply":
            future = self.replies.pop(data.get("id"), None)
            if future is not None and not future.done():
                future.set_result(data)

    async def command(self, site: Site, action: str, **fields) -> dict:
        command_id = uuid.uuid4().hex[:12]
        future = asyncio.get_running_loop().create_future()
        self.replies[command_id] = future
        sent = time.monotonic()
        try:
            await self.client.publish(f"zoe/{site.name}/cmd", json.dumps(
                {"v": 1, "id": command_id, "ts": time.time(), "action": action, **fields}).encode(), qos=1)
            reply = await asyncio.wait_for(future, 5)
        except Exception as exc:
            self.replies.pop(command_id, None)
            reply = {"ok": False, "error": "không có trả lời (gateway offline?)" if isinstance(exc, TimeoutError) else str(exc)}
        site.rtt_ms = round((time.monotonic() - sent) * 1000) if reply.get("ok") else site.rtt_ms
        site.last = f"{time.strftime('%H:%M:%S')} {action}: " + ("OK" if reply.get("ok") else reply.get("error", "lỗi"))
        return reply

    async def hold(self, site: Site, power_w: int, seconds: float) -> None:
        """grant REMOTE → gửi SET_P mỗi 0,4×TTL tới hết thời gian → revoke."""
        current = (await self.command(site, "status")).get("status", {})
        if current.get("lease_source") == "REMOTE":  # nguồn REMOTE khác (station) đang giữ: không giành
            site.job, site.last = None, f"{time.strftime('%H:%M:%S')} lease REMOTE đang thuộc nguồn khác (station?): không gửi"
            return
        granted = await self.command(site, "grant", seconds=max(seconds + 30, 60), lease=None)
        if not granted.get("ok"):
            site.job = None
            return
        lease, end = granted["lease"], time.monotonic() + seconds
        site.job = {"power_w": power_w, "end": time.time() + seconds}
        try:
            while time.monotonic() < end:
                reply = await self.command(site, "set", power_w=power_w, ttl=TTL_S, lease=lease)
                if not reply.get("ok"):
                    status = (await self.command(site, "status")).get("status", {})
                    if status.get("lease_id") != lease_id(lease):
                        site.last += " · mất lease, dừng giữ lệnh"
                        break  # người vận hành đổi mode / nguồn khác giữ lease: không giành lại
                    if not status.get("enabled"):
                        site.last = f"{time.strftime('%H:%M:%S')} đã có lease, chờ người vận hành Enable"
                await asyncio.sleep(TTL_S * .4)
        finally:
            site.job = None
            await self.command(site, "revoke")

    # -- gọi từ luồng HTTP ---------------------------------------------------------------------
    def submit(self, site_name: str, action: str, power_w: int = 0, seconds: float = 0) -> None:
        site = self.sites[site_name]

        def start():
            old = self.tasks.pop(site_name, None)
            if old:
                old.cancel()
            if action == "run":
                self.tasks[site_name] = asyncio.ensure_future(self.hold(site, power_w, seconds))
            else:  # stop / revoke / status
                asyncio.ensure_future(self.command(site, action))
        self.loop.call_soon_threadsafe(start)

    def snapshot(self) -> dict:
        now = time.time()
        out = []
        for s in self.sites.values():
            t = s.telemetry
            out.append({"name": s.name, "status": s.status, "fresh": now - s.telemetry_at < 15,
                        "t": {k: t.get(k) for k in ("mode", "enabled", "started", "fault", "lease_source", "soc",
                                                     "p_ac_w", "p_grid_w", "sent_w", "requested_w", "rule", "lease_id",
                                                     "core_connected")},
                        "events": list(s.events), "job": s.job and {**s.job, "left": max(0, round(s.job["end"] - now))},
                        "last": s.last, "rtt_ms": s.rtt_ms})
        return {"connected": self.connected, "sites": out}

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        while True:
            try:
                tls = None
                if self.args.port == 8883:
                    tls = ssl.create_default_context(cafile=str(HERE / "secrets" / "web.crt"))
                    tls.check_hostname = False
                self.client = Client(f"ems-cloud-ui-{uuid.uuid4().hex[:6]}", user="cloud",
                                     password=(HERE / "secrets" / "cloud.pass").read_text().strip())
                self.client.handler = self.on_message
                await self.client.connect(self.args.host, self.args.port, tls)
                for name in self.sites:
                    await self.client.subscribe(f"zoe/{name}/#", qos=1)
                self.connected = True
                await self.client.closed.wait()
            except Exception:
                pass
            self.connected = False
            await asyncio.sleep(3)


def make_handler(cloud: Cloud, page: Path):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(page.read_bytes())
            elif self.path == "/api/state":
                self._json(200, cloud.snapshot())
            else:
                self._json(404, {})

        def do_POST(self):
            if self.path != "/api/cmd" or self.headers.get("Content-Type") != "application/json":
                return self._json(400, {"ok": False})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                site, action = req["site"], req["action"]
                if site not in cloud.sites or action not in ("run", "stop", "revoke", "status"):
                    raise ValueError
                power, seconds = int(req.get("power_w", 0)), float(req.get("seconds", 0))
                if action == "run" and not (abs(power) <= MAX_POWER_W and 5 <= seconds <= 3600):
                    raise ValueError
            except (KeyError, ValueError, TypeError, json.JSONDecodeError):
                return self._json(400, {"ok": False, "error": f"Công suất ±{MAX_POWER_W} W, thời gian 5–3600 s"})
            cloud.submit(site, action, power, seconds)
            self._json(200, {"ok": True})

    return H


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="192.168.4.108")
    ap.add_argument("--port", type=int, default=8883)
    ap.add_argument("--sites", nargs="+", default=["bench"])
    ap.add_argument("--http", type=int, default=9003)
    args = ap.parse_args()
    cloud = Cloud(args)
    srv = ThreadingHTTPServer(("127.0.0.1", args.http), make_handler(cloud, HERE / "cloud.html"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Cloud UI: http://localhost:{args.http}")
    try:
        asyncio.run(cloud.run())
    except KeyboardInterrupt:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
