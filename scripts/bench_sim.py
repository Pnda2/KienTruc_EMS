"""Standalone bench Modbus TCP/RTU simulator. Linux PTY for RTU."""
from __future__ import annotations

import argparse
import errno
import os
import select
import socketserver
import struct
import threading
from pathlib import Path
from time import monotonic, sleep

from zoe_ems.modbus import crc, signed32, words32


def registers(values: tuple[int, ...]) -> bytes:
    return bytes((3, len(values) * 2)) + struct.pack(f">{len(values)}H", *values)


BMS_LIMIT_W = 30_000


def bms_charge_limit(soc_permille: int) -> int:
    """Like a real BMS: full charge power up to 85 %, then linear to 0 W at 100 %."""
    return BMS_LIMIT_W if soc_permille <= 850 else BMS_LIMIT_W * (1000 - soc_permille) // 150


def bms_discharge_limit(soc_permille: int) -> int:
    """Full discharge power down to 20 %, then linear to 0 W at 5 %."""
    return BMS_LIMIT_W if soc_permille >= 200 else max(0, BMS_LIMIT_W * (soc_permille - 50) // 150)


class Bench:
    def __init__(self):
        self.lock = threading.Lock()
        self.pcs_status, self.power, self.echo = 0, 0, 0
        self.last_keepalive = monotonic()
        self.l1_timeout = 1.2
        self.load_w = 80_000
        self.di_flags = 0
        self.bms_flags = 3
        self.meter_seq = 0
        self.freeze_meter = False
        self.sign_ok = True
        self.nmag_multiplier = 1
        self.do3_stop = False
        self.drop_next_ack: int | None = None
        self.offline: set[int] = set()
        self.commands: list[tuple[int, int]] = []
        # Stored energy follows PCS power: + discharge lowers SOC, - charge raises it.
        self.capacity_wh = 2000.0
        self.energy_wh = self.capacity_wh / 2
        self.integrated_at = monotonic()

    def soc_permille(self) -> int:
        return int(self.energy_wh * 1000 / self.capacity_wh)

    def set_soc(self, percent: float) -> None:
        with self.lock:
            self._integrate()
            self.energy_wh = self.capacity_wh * min(100.0, max(0.0, percent)) / 100

    def _integrate(self) -> None:
        now = monotonic()
        self.energy_wh -= self.power * (now - self.integrated_at) / 3600
        self.energy_wh = min(self.capacity_wh, max(0.0, self.energy_wh))
        self.integrated_at = now

    def _bms_words(self) -> tuple[int, ...]:
        soc = self.soc_permille()
        flags = self.bms_flags & ~(1 if soc >= 1000 else 0) & ~(2 if soc == 0 else 0)
        min_cell = 3000 + soc * 2 // 5
        return (flags, soc, min_cell, min_cell + 200, 250, *words32(bms_charge_limit(soc)),
                *words32(bms_discharge_limit(soc)), 230)

    def _tick(self) -> None:
        self._integrate()
        if self.do3_stop or self.pcs_status == 1 and monotonic() - self.last_keepalive >= self.l1_timeout:
            self.pcs_status = self.power = 0

    def tick(self) -> None:
        with self.lock:
            self._tick()

    def tcp(self, unit: int, pdu: bytes) -> bytes | None:
        with self.lock:
            self._tick()
            if unit in self.offline:
                return None
            if not pdu:
                return bytes((0x80, 1))
            if pdu == b"\x03\x00\x00\x00\x0c" and unit == 1:
                current_deciamp = round(self.power / 400 * 10) & 65535
                return registers((self.pcs_status, *words32(self.power), *words32(self.power),
                                  *words32(self.power), *words32(self.nmag_multiplier * self.power),
                                  4000, current_deciamp, self.echo))
            if pdu == b"\x03\x00\x00\x00\x0a" and unit == 2:
                return registers(self._bms_words())
            if pdu == b"\x03\x00\x00\x00\x01" and unit == 3:
                return registers((self.di_flags,))
            if len(pdu) == 14 and pdu[:6] == b"\x10\x00\x20\x00\x04\x08" and unit == 1:
                sequence, code, hi, lo = struct.unpack(">4H", pdu[6:])
                value = signed32((hi, lo), 0)
                if code > 3 or code != 2 and value != 0:
                    return bytes((0x90, 3))
                if code != 3:
                    self.commands.append((code, value))
                    if len(self.commands) > 1024:
                        del self.commands[:512]
                if code == 0:
                    self.pcs_status = self.power = 0
                elif code == 1 and not self.do3_stop and not self.di_flags:
                    self.pcs_status, self.power = 1, 0
                    self.last_keepalive = monotonic()
                elif code == 2 and self.pcs_status == 1:
                    self.power = value
                    self.last_keepalive = monotonic()
                elif code == 3 and self.pcs_status == 1:
                    self.last_keepalive = monotonic()
                self.echo = sequence
                if self.drop_next_ack == code:
                    self.drop_next_ack = None
                    return None
                return pdu[:5]
            return bytes((pdu[0] | 0x80, 2))

    def rtu(self, frame: bytes) -> bytes:
        if len(frame) != 8 or crc(frame[:6]) != frame[6:] or frame[1:6] != b"\x03\x00\x00\x00\x04":
            return b""
        with self.lock:
            self._tick()
            if not self.freeze_meter:
                self.meter_seq = (self.meter_seq + 1) & 65535
            response = frame[:1] + registers((*words32(self.load_w - self.power), self.meter_seq, int(self.sign_ok)))
            return response + crc(response)


class ModbusHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        # Like the ESP: many requests per connection, closed after 500 ms idle.
        self.connection.settimeout(.5)
        try:
            while True:
                header = self.rfile.read(7)
                if len(header) != 7:
                    return
                transaction, protocol, length, unit = struct.unpack(">HHHB", header)
                if protocol or not 2 <= length <= 254:
                    return
                pdu = self.rfile.read(length - 1)
                reply = self.server.bench.tcp(unit, pdu)
                if reply:
                    self.wfile.write(struct.pack(">HHHB", transaction, 0, len(reply) + 1, unit) + reply)
                    self.wfile.flush()
        except OSError:
            return


class ModbusServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], bench: Bench):
        self.bench = bench
        super().__init__(address, ModbusHandler)


def rtu_loop(fd: int, bench: Bench, stop: threading.Event) -> None:
    pending = bytearray()
    while not stop.is_set():
        if not select.select([fd], [], [], .1)[0]:
            pending.clear()
            continue
        try:
            part = os.read(fd, 256)
            if not part:
                return
            pending.extend(part)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            sleep(.05)
            continue
        while len(pending) >= 8:
            frame = bytes(pending[:8])
            del pending[:8]
            if response := bench.rtu(frame):
                os.write(fd, response)


def main() -> None:
    import pty
    import tty

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=15020)
    parser.add_argument("--endpoint-file", type=Path)
    args = parser.parse_args()
    bench = Bench()
    master, slave = pty.openpty()
    tty.setraw(slave)
    path = os.ttyname(slave)
    stop = threading.Event()
    thread = threading.Thread(target=rtu_loop, args=(master, bench, stop), daemon=True)

    def watchdog() -> None:
        while not stop.wait(.01):
            bench.tick()

    watchdog_thread = threading.Thread(target=watchdog, daemon=True)
    thread.start()
    watchdog_thread.start()
    try:
        with ModbusServer(("127.0.0.1", args.port), bench) as server:
            print(f"Modbus TCP 127.0.0.1:{server.server_address[1]} | RTU PTY {path}", flush=True)
            if args.endpoint_file:
                args.endpoint_file.write_text(path + "\n")
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        thread.join()
        watchdog_thread.join()
        os.close(slave)
        os.close(master)


if __name__ == "__main__":
    main()
