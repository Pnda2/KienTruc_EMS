"""DEMO: chạy cả 4 giao diện trên laptop với một tủ giả lập, không cần Pi và ESP.

  python laptop_tools/demo.py

  Web EMS   http://127.0.0.1:9000   (đăng nhập alice / alice-pass)
  Bench ESP http://127.0.0.1:9001
  Station   http://127.0.0.1:9002
  Cloud     http://127.0.0.1:9003

Dùng đúng code giao diện thật (zoe_ems/web, bench_ui, station_ui, cloud_ui); chỉ thay Core + ESP +
MQTT broker bằng sim_cabinet.Cabinet chạy trong tiến trình này. Để làm quen thao tác, không thay
cho kiểm thử an toàn trên Pi.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import bench_ui  # noqa: E402
import cloud_ui  # noqa: E402
import station_ui  # noqa: E402
from sim_cabinet import Cabinet  # noqa: E402
from zoe_ems.cloud import COMMAND_FIELDS, telemetry  # noqa: E402
from zoe_ems.web.server import BenchServer, CoreClient  # noqa: E402

SITE = "bench"
CAB: Cabinet | None = None


# -- MQTT giả: nối thẳng Station / Cloud vào tủ giả lập ------------------------------------------
class FakeClient:
    def __init__(self, client_id, user=None, password=None, will=None):
        self.handler = None
        self.closed = asyncio.Event()
        self.tasks: list[asyncio.Task] = []

    async def connect(self, host, port, tls=None):
        return None

    async def close(self):
        for task in self.tasks:
            task.cancel()
        self.closed.set()

    def _deliver(self, topic: str, payload: bytes) -> None:
        if self.handler is not None:
            asyncio.get_running_loop().create_task(self.handler(topic, payload))

    @staticmethod
    def envelope(kind: str, data) -> bytes:
        return json.dumps({"v": 1, "site": SITE, "ts": time.time(), "type": kind, "data": data}, default=str).encode()

    async def subscribe(self, topic, qos=0):
        if topic == f"zoe/{SITE}/#":  # cloud: đẩy status / telemetry / event như zoe-ems-cloud
            self.tasks.append(asyncio.get_running_loop().create_task(self._uplink()))

    async def _uplink(self):
        self._deliver(f"zoe/{SITE}/status", b"online")
        cursor, tick = time.time(), 0
        while True:
            if tick % 4 == 0:
                status = CAB.request({"action": "status"}, origin="cloud")
                self._deliver(f"zoe/{SITE}/telemetry", self.envelope("telemetry", {**telemetry(status), "core_connected": True}))
            events = CAB.request({"action": "events"}, origin="cloud").get("events", [])
            for event in sorted((e for e in events if e["utc"] > cursor), key=lambda e: e["utc"]):
                self._deliver(f"zoe/{SITE}/event", self.envelope("event", {"id": f"{event['utc']:.6f}", **event}))
                cursor = event["utc"]
            tick += 1
            await asyncio.sleep(.5)

    async def publish(self, topic, payload, qos=0, retain=False):
        prefix = f"zoe/{SITE}/"
        if topic not in (prefix + "cmd", prefix + "station/cmd"):
            return
        station = topic.endswith("station/cmd")
        message = json.loads(payload)
        action = message.get("action")
        if action in COMMAND_FIELDS:
            fields = {k: message[k] for k in COMMAND_FIELDS[action] if k in message}
            response = CAB.request({"action": action, **fields}, origin="station" if station else "cloud")
        else:
            response = {"ok": False, "error": "unknown action"}
        data = {"id": message.get("id"), **response}
        if action == "status" and response.get("ok"):
            data = {"id": message.get("id"), "ok": True, "status": telemetry(response)}
        await asyncio.sleep(.02)  # RTT giả
        self._deliver(prefix + ("station/reply" if station else "reply"), self.envelope("reply", data))


# -- ESP giả cho Bench ------------------------------------------------------------------------
class SimEsp:
    port = "DEMO"

    def send(self, line, expect):
        name, value = line.split()
        CAB.esp_command(name, int(value))
        return f"OK {name}"

    def status(self):
        return CAB.esp_status()


# -- Core giả cho Web EMS (giao thức LocalApi: một dòng JSON vào, một dòng JSON ra) ---------------
class CoreStub(socketserver.StreamRequestHandler):
    def handle(self):
        request = json.loads(self.rfile.readline())
        self.wfile.write(json.dumps(CAB.request(request), default=str).encode() + b"\n")


def serve(server) -> None:
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main() -> None:
    global CAB
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    CAB = Cabinet()

    core = socketserver.ThreadingTCPServer(("127.0.0.1", 0), CoreStub)
    core.daemon_threads = True
    serve(core)
    client = CoreClient(Path("demo"))
    client._connect = lambda timeout: socket.create_connection(core.server_address, timeout)
    upload = Path(tempfile.mkdtemp(prefix="zoe-demo-upload-"))
    CAB.upload_dir = upload
    serve(BenchServer(("127.0.0.1", 9000), client, upload_dir=upload))

    serve(ThreadingHTTPServer(("127.0.0.1", 9001), bench_ui.make_handler(SimEsp(), HERE / "bench.html")))

    station_ui.Client = FakeClient
    config = yaml.safe_load((HERE.parent / "config" / "station.bench.yaml").read_text(encoding="utf-8"))
    config["broker"]["port"] = 1883  # không TLS: broker giả
    station = station_ui.Station(config)
    station.connect = _station_connect(station)
    serve(ThreadingHTTPServer(("127.0.0.1", 9002), station_ui.make_handler(station, HERE / "station.html")))

    cloud_ui.Client = FakeClient
    cloud = cloud_ui.Cloud(argparse.Namespace(host="demo", port=1883, sites=[SITE], http=9003))
    serve(ThreadingHTTPServer(("127.0.0.1", 9003), cloud_ui.make_handler(cloud, HERE / "cloud.html")))

    print("ZOE DEMO (tủ giả lập, không cần Pi/ESP)")
    for name, port in (("Web EMS  ", 9000), ("Bench ESP", 9001), ("Station  ", 9002), ("Cloud    ", 9003)):
        print(f"  {name} http://127.0.0.1:{port}")
    print("  Đăng nhập Web EMS: alice / alice-pass   ·   Ctrl+C để tắt")
    if not args.no_browser:
        import webbrowser
        for port in (9000, 9001, 9002, 9003):
            webbrowser.open(f"http://127.0.0.1:{port}")

    async def run():
        await asyncio.gather(station.loop(), cloud.run())
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    os._exit(0)


def _station_connect(station):
    """Như Station.connect nhưng không đọc chứng chỉ / mật khẩu (broker giả)."""
    async def connect():
        station.client = FakeClient("demo-station")
        real = [c for c in station.cabinets if isinstance(c, station_ui.Gateway)]
        for cabinet in real:
            cabinet.client = station.client

        async def dispatch(topic, payload):
            for cabinet in real:
                await cabinet.on_message(topic, payload)
        station.client.handler = dispatch
        station.online = True
    return connect


if __name__ == "__main__":
    main()
