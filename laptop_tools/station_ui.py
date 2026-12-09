"""Station UI: web trên laptop cho ems-station (M4). Tủ thật (Pi) qua MQTT TLS, tủ ảo chạy trong tiến trình.

Chạy:  python laptop_tools/station_ui.py [--config config/station.bench.yaml] [--http 9002]
Mở:    http://localhost:9002
Dùng lại allocate/Gateway/Virtual của zoe_ems.station. Khi "Dừng" station trả lease và không giữ tủ thật.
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from zoe_ems.mqtt import Client  # noqa: E402
from zoe_ems.station import Gateway, Virtual, allocate  # noqa: E402

MAX_TARGET_W = 200_000


class Station:
    def __init__(self, config: dict):
        self.config = config
        self.target_w = 0
        self.running = False
        self.cabinets: list = []
        self.client: Client | None = None
        self.online = False
        self.unmet = 0
        self.history: list[dict] = []  # 120 chu kỳ gần nhất
        self.lock = threading.Lock()

    # -- MQTT ----------------------------------------------------------------------------------
    async def connect(self) -> None:
        broker = self.config["broker"]
        tls = None
        if broker.get("port", 8883) == 8883:
            tls = ssl.create_default_context(cafile=str(HERE / "secrets" / "web.crt"))
            tls.check_hostname = False  # chứng chỉ tự ký của gateway, đã ghim CA
        self.client = Client(f"ems-station-ui-{uuid.uuid4().hex[:6]}", user=broker.get("user", "station"),
                             password=(HERE / "secrets" / "station.pass").read_text().strip())
        await self.client.connect(broker["host"], broker.get("port", 8883), tls)
        real = [c for c in self.cabinets if isinstance(c, Gateway)]
        for cabinet in real:
            cabinet.client = self.client

        async def dispatch(topic, payload):
            for cabinet in real:
                await cabinet.on_message(topic, payload)
        self.client.handler = dispatch
        for cabinet in real:
            await self.client.subscribe(f"zoe/{cabinet.site}/station/reply", qos=1)
        self.online = True

    async def peek(self, gw: Gateway) -> None:
        """Đọc trạng thái tủ thật mà không xin lease (khi station đang dừng)."""
        reply = await gw.command("status")
        gw.status = reply.get("status", {}) if reply.get("ok") else {}
        gw.status["_fresh"] = bool(reply.get("ok"))
        gw.note = "" if gw.status["_fresh"] else reply.get("error", "")

    async def release(self) -> None:
        for cabinet in self.cabinets:
            if isinstance(cabinet, Gateway) and cabinet.lease is not None:
                await cabinet.command("revoke")
                cabinet.lease = None
            cabinet.power_w = 0

    # -- vòng điều khiển -----------------------------------------------------------------------
    async def loop(self) -> None:
        self.cabinets = [Gateway(**{k: v for k, v in c.items() if k != "kind"}) if c.get("kind") == "gateway"
                         else Virtual(**{k: v for k, v in c.items() if k != "kind"}) for c in self.config["cabinets"]]
        last, was_running = time.monotonic(), False
        while True:
            started = time.monotonic()
            running = self.running  # đọc một lần: nút Dừng có thể đổi cờ giữa chu kỳ
            real = [c for c in self.cabinets if isinstance(c, Gateway)]
            try:
                if real and not self.online:
                    await self.connect()
                if running:
                    await asyncio.gather(*(c.refresh() for c in real))
                    plan, unmet = allocate(self.target_w, [c.share() for c in self.cabinets])
                    await asyncio.gather(*(c.apply(plan[c.name], 3.0, started - last) for c in self.cabinets))
                else:
                    if was_running:
                        await self.release()
                    await asyncio.gather(*(self.peek(c) for c in real))
                    unmet = 0
                was_running = running
            except Exception as exc:  # broker mất: thử lại chu kỳ sau
                self.online = False
                for c in real:
                    c.status, c.note, c.lease = {"_fresh": False}, f"broker: {exc}", None
                unmet = 0
            last = started
            with self.lock:
                self.unmet = unmet
                self.history.append({"t": time.strftime("%H:%M:%S"), "target": self.target_w if running else 0,
                                     **{c.name: c.power_w for c in self.cabinets}})
                del self.history[:-120]
            await asyncio.sleep(max(0.0, 1.0 - (time.monotonic() - started)))

    def snapshot(self) -> dict:
        rows = []
        for c in self.cabinets:
            if isinstance(c, Gateway):
                s = c.status
                share = c.share()
                rows.append({"name": c.name, "kind": "thật", "online": bool(s.get("_fresh")), "soc": s.get("soc"),
                             "power_w": c.power_w, "p_ac_w": s.get("p_ac_w"), "mode": s.get("mode"),
                             "enabled": bool(s.get("enabled")), "fault": s.get("fault"), "lease": c.lease is not None,
                             "available": share.available, "limit_w": share.max_discharge_w, "note": c.note})
            else:
                rows.append({"name": c.name, "kind": "ảo", "online": True, "soc": round(c.soc, 1), "power_w": c.power_w,
                             "p_ac_w": c.power_w, "mode": "REMOTE", "enabled": True, "fault": None, "lease": True,
                             "available": True, "limit_w": c.max_w, "note": ""})
        with self.lock:
            return {"running": self.running, "target_w": self.target_w, "unmet_w": self.unmet, "broker": self.online,
                    "total_w": sum(c.power_w for c in self.cabinets), "cabinets": rows, "history": self.history[-60:]}


def make_handler(station: Station, page: Path):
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
                self._json(200, station.snapshot())
            else:
                self._json(404, {})

        def do_POST(self):
            if self.path != "/api/control" or self.headers.get("Content-Type") != "application/json":
                return self._json(400, {"ok": False})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                target = int(req.get("target_w", station.target_w))
                if abs(target) > MAX_TARGET_W:
                    raise ValueError
                station.target_w, station.running = target, bool(req.get("running", station.running))
            except (ValueError, TypeError, json.JSONDecodeError):
                return self._json(400, {"ok": False, "error": f"Mục tiêu phải trong ±{MAX_TARGET_W} W"})
            self._json(200, {"ok": True})

    return H


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", type=Path, default=HERE.parent / "config" / "station.bench.yaml")
    ap.add_argument("--http", type=int, default=9002)
    a = ap.parse_args()
    station = Station(yaml.safe_load(a.config.read_text(encoding="utf-8")))
    srv = ThreadingHTTPServer(("127.0.0.1", a.http), make_handler(station, HERE / "station.html"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"Station UI: http://localhost:{a.http}")

    async def runner():
        task = asyncio.create_task(station.loop())
        try:
            await task
        finally:
            station.running = False
            await station.release()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
