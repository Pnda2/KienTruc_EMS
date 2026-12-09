"""Bench ESP UI: web nhỏ trên laptop điều khiển ESP32 giả lập qua USB serial.

Chạy:  python laptop_tools/bench_ui.py [--port COM15] [--http 9001]
Mở:    http://localhost:9001
Chỉ nghe 127.0.0.1. Là công cụ thử nghiệm, không thuộc sản phẩm EMS.
"""
import argparse
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import serial

ALLOWED = {
    "di": (0, 15), "bms": (0, 7), "heat": (-20, 60), "humidity": (0, 100), "hvac_fault": (0, 1),
    "soc": (0, 100), "load": (-2000000, 2000000), "freeze": (0, 1), "sign": (0, 1),
}
STATUS_RE = re.compile(r"(\w+)=([^\s]+)")


class Esp:
    def __init__(self, port):
        self.port, self.lock, self.ser = port, threading.Lock(), None

    def _open(self):
        if self.ser is None or not self.ser.is_open:
            s = serial.Serial()
            s.port, s.baudrate, s.timeout, s.dtr, s.rts = self.port, 115200, 0.2, False, False
            s.open()  # dtr/rts False: không reset ESP khi mở cổng
            self.ser = s
        return self.ser

    def send(self, line, expect):
        with self.lock:
            try:
                s = self._open()
                s.reset_input_buffer()
                s.write((line + "\n").encode())
                end, buf = time.time() + 1.5, ""
                while time.time() < end:
                    buf += s.read(s.in_waiting or 1).decode(errors="replace")
                    for ln in buf.split("\n")[:-1]:  # chỉ xét dòng đã đủ '\n'
                        ln = ln.strip()
                        if ln.startswith(expect) or ln.startswith("ERR"):
                            return ln
                return None
            except serial.SerialException as e:
                if self.ser:
                    self.ser.close()
                self.ser = None
                raise RuntimeError(f"Không mở được {self.port}: {e}") from e

    def status(self):
        ln = self.send("status", "STATUS")
        if not ln or not ln.startswith("STATUS"):
            ln = self.send("status", "STATUS")  # thử lại một lần (ESP đôi khi trả chậm)
        if not ln or not ln.startswith("STATUS"):
            raise RuntimeError("ESP không trả lời status")
        return dict(STATUS_RE.findall(ln))


def make_handler(esp, page):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                body = page.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/api/status":
                try:
                    self._json(200, {"ok": True, "port": esp.port, "s": esp.status()})
                except RuntimeError as e:
                    self._json(503, {"ok": False, "error": str(e)})
            else:
                self._json(404, {"ok": False})

        def do_POST(self):
            if self.path != "/api/cmd":
                return self._json(404, {"ok": False})
            # chống CSRF từ trang khác: chỉ nhận JSON
            if self.headers.get("Content-Type") != "application/json":
                return self._json(415, {"ok": False, "error": "JSON only"})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                name, val = req["cmd"], int(req["value"])
                lo, hi = ALLOWED[name]
                if not lo <= val <= hi:
                    raise ValueError
            except (KeyError, ValueError, TypeError, json.JSONDecodeError):
                return self._json(400, {"ok": False, "error": "Lệnh hoặc giá trị không hợp lệ"})
            try:
                reply = esp.send(f"{name} {val}", "OK")
            except RuntimeError as e:
                return self._json(503, {"ok": False, "error": str(e)})
            ok = bool(reply and reply.startswith("OK"))
            self._json(200 if ok else 502, {"ok": ok, "reply": reply})

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM15")
    ap.add_argument("--http", type=int, default=9001)
    a = ap.parse_args()
    page = Path(__file__).with_name("bench.html")
    srv = ThreadingHTTPServer(("127.0.0.1", a.http), make_handler(Esp(a.port), page))
    print(f"Bench UI: http://localhost:{a.http}  (ESP {a.port})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
