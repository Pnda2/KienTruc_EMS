"""Verify the Phase 1 ESP simulator over USB Serial and Modbus TCP."""
from __future__ import annotations

import argparse
import getpass
import os
import socket
import struct
import time


def exact(connection: socket.socket, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        block = connection.recv(count - len(data))
        if not block:
            raise EOFError("ESP closed connection")
        data.extend(block)
    return bytes(data)


def adu(transaction: int, unit: int, pdu: bytes) -> bytes:
    return struct.pack(">HHHB", transaction, 0, len(pdu) + 1, unit) + pdu


def reply(connection: socket.socket, transaction: int, unit: int) -> bytes:
    received_id, protocol, length, received_unit = struct.unpack(">HHHB", exact(connection, 7))
    if (received_id, protocol, received_unit) != (transaction, 0, unit) or not 2 <= length <= 254:
        raise AssertionError("invalid MBAP")
    return exact(connection, length - 1)


def request(ip: str, unit: int, pdu: bytes) -> bytes:
    with socket.create_connection((ip, 502), timeout=1) as connection:
        connection.sendall(adu(0x7F31, unit, pdu))
        return reply(connection, 0x7F31, unit)


def read_pdu(count: int) -> bytes:
    return struct.pack(">BHH", 3, 0, count)


def words(pdu: bytes, count: int) -> tuple[int, ...]:
    if pdu[:2] != bytes((3, count * 2)):
        raise AssertionError(f"unexpected FC03 reply {pdu.hex()}")
    return struct.unpack(f">{count}H", pdu[2:])


def write_pdu(sequence: int, opcode: int, watts: int = 0) -> bytes:
    return struct.pack(">BHHBHH i", 16, 32, 4, 8, sequence, opcode, watts)


def probe(ip: str) -> None:
    clients = []
    try:
        for unit in (1, 2, 3):
            clients.append(socket.create_connection((ip, 502), timeout=1))
        first = adu(101, 1, read_pdu(12))
        clients[0].sendall(first[:5])
        clients[1].sendall(adu(102, 2, read_pdu(10)))
        clients[2].sendall(adu(103, 3, read_pdu(1)))
        bms = words(reply(clients[1], 102, 2), 10)
        di = words(reply(clients[2], 103, 3), 1)
        clients[0].sendall(first[5:])
        pcs = words(reply(clients[0], 101, 1), 12)
    finally:
        for client in clients:
            client.close()
    # SOC is dynamic: run `soc 50` on Serial before probing to match the fixture baseline.
    if (pcs[0], pcs[9], bms[1:5], bms[5:], di[0] & ~15) != (
            0, 4000, (500, 3200, 3400, 250), (0, 30000, 0, 30000, 230), 0):
        raise AssertionError(f"unexpected baseline: PCS={pcs}, BMS={bms}, DI={di}")
    rejected = request(ip, 1, write_pdu(201, 1))
    after = words(request(ip, 1, read_pdu(12)), 12)
    if rejected != bytes((0x90, 3)) or after[0] != 0 or any(after[1:9]) or after[11] != pcs[11]:
        # If permit unexpectedly went HIGH during the test, put the simulator back in STOP.
        request(ip, 1, write_pdu(202, 0))
        raise AssertionError(f"START did not reject: reply={rejected.hex()}, PCS={after}")
    print(f"TCP {ip}:502: PCS/BMS/DI and fragmented/concurrent MBAP verified; START rejected")


def serial_status(port, timeout: float = 2) -> dict[str, str]:
    port.write(b"status\n")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = port.readline().decode(errors="replace").strip()
        if line.startswith("STATUS "):
            return dict(field.split("=", 1) for field in line.split()[1:])
        if line:
            print(line)
    raise TimeoutError("no STATUS reply from ESP")


def serial_cmd(port, command: bytes, label: str) -> None:
    port.write(command + b"\n")
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        line = port.readline().decode(errors="replace").strip()
        if line.startswith("OK "):
            print(line)
            return
        if line.startswith("ERR "):
            raise RuntimeError(f"{label}: {line}")
    raise TimeoutError(f"no Serial response to {label}")


def power(registers: tuple[int, ...], offset: int) -> int:
    return struct.unpack(">i", struct.pack(">HH", *registers[offset:offset + 2]))[0]


def exercise(ip: str, port) -> None:
    # This test is for an isolated ESP bench and restores bypass on exit.
    try:
        serial_cmd(port, b"do3_bypass 1", "enable temporary bypass")
        ack = bytes.fromhex("10 00 20 00 04")
        if request(ip, 1, write_pdu(301, 1)) != ack:
            raise AssertionError("START rejected during bench bypass")
        for sequence, target in ((302, 30000), (303, -30000)):
            if request(ip, 1, write_pdu(sequence, 2, target)) != ack:
                raise AssertionError("SET_P rejected")
            sample = words(request(ip, 1, read_pdu(12)), 12)
            current = struct.unpack(">h", struct.pack(">H", sample[10]))[0]
            if sample[0] != 1 or sample[11] != sequence or current * 40 != target or any(
                    power(sample, index) != target for index in (1, 3, 5, 7)):
                raise AssertionError(f"unexpected signed telemetry {sample}")

        serial_cmd(port, b"drop_ack 2", "drop acknowledgment")
        try:
            request(ip, 1, write_pdu(304, 2, 16000))
        except EOFError:
            pass
        else:
            raise AssertionError("ESP unexpectedly returned a dropped ACK")
        sample = words(request(ip, 1, read_pdu(12)), 12)
        if sample[11] != 304 or power(sample, 3) != 16000:
            raise AssertionError("SET_P was not applied before dropping the ACK")

        start = time.monotonic()
        while True:
            sample = words(request(ip, 1, read_pdu(12)), 12)
            elapsed = time.monotonic() - start
            if sample[0] == 0:
                if any(sample[1:9]) or not .8 < elapsed < 1.6:
                    raise AssertionError(f"unexpected L1 result after {elapsed:.3f} s: {sample}")
                print(f"L1 stopped during FC03 polling after {elapsed:.3f} s from first read")
                break
            if elapsed >= 1.6:
                raise AssertionError("FC03 traffic prevented L1 stop")
            time.sleep(.06)
    finally:
        try:
            request(ip, 1, write_pdu(305, 0))
        finally:
            serial_cmd(port, b"do3_bypass 0", "restore physical DO3")
    status = serial_status(port)
    if status["bypass"] != "0" or status["pcs_status"] != "0":
        raise AssertionError("bench bypass was not restored")
    print("Signed power, lost ACK and L1 verified; bench ended stopped with bypass=0")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip")
    parser.add_argument("--serial")
    parser.add_argument("--reset", action="store_true")
    parser.add_argument("--ssid")
    parser.add_argument("--selftest", action="store_true", help="test the ESP internally over Serial")
    parser.add_argument("--exercise", action="store_true", help="isolated ESP only, temporarily enable bench bypass")
    args = parser.parse_args()
    if not args.serial:
        if not args.ip or args.ssid or args.reset or args.exercise or args.selftest:
            parser.error("supply --ip or --serial; provisioning and exercise require --serial")
        probe(args.ip)
        return

    import serial

    port = serial.Serial(baudrate=115200, timeout=.15, write_timeout=1)
    port.port = args.serial
    port.dtr = port.rts = False
    with port:
        if args.reset:
            port.rts = True
            time.sleep(.12)
            port.rts = False
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                line = port.readline().decode(errors="replace").strip()
                if line:
                    print(line)
        if args.ssid:
            password = os.environ.get("ZOE_ESP_WIFI_PASSWORD")
            if password is None:
                password = getpass.getpass("ESP Wi-Fi password: ")
            if any(char in args.ssid for char in '\r\n"') or any(char in password for char in "\r\n"):
                raise ValueError("unsupported credential characters")
            command = f'wifi "{args.ssid}" {password}'.encode()
            serial_cmd(port, command, "configure Wi-Fi")

        deadline = time.monotonic() + 25
        while True:
            status = serial_status(port)
            if args.ip or status["ip"] != "0.0.0.0":
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no DHCP address; latest status {status}")
            time.sleep(.4)
        print(f"Serial status: {status}")
        if status["do3"] != "LOW" or status["bypass"] != "0":
            raise SystemExit("DO3 must be LOW and bypass=0 before START rejection test.")
        time.sleep(.5)
        second = serial_status(port)
        if status["sample_seq"] == second["sample_seq"] or status["p_grid"] != second["p_grid"]:
            raise AssertionError("expected advancing meter sequence with unchanged P_GRID")
        print(f"Meter sequence advanced {status['sample_seq']} -> {second['sample_seq']} at steady load")
        if args.selftest:
            port.write(b"selftest\n")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                line = port.readline().decode(errors="replace").strip()
                if line.startswith("ERR "):
                    raise RuntimeError(line)
                if line.startswith("SELFTEST "):
                    print(line)
                    if line != "SELFTEST tcp_loopback=PASS rtu_codec=PASS":
                        raise RuntimeError("ESP selftest failed")
                    return
            raise TimeoutError("no SELFTEST reply from ESP")
        ip = args.ip or status["ip"]
        probe(ip)
        if args.exercise:
            exercise(ip, port)


if __name__ == "__main__":
    try:
        main()
    except (OSError, EOFError, AssertionError, RuntimeError, ValueError) as exc:
        raise SystemExit(f"Probe failed: {exc}") from exc
