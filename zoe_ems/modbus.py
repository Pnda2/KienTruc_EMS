"""Bench Modbus transport for the function codes in the ESP contract."""
from __future__ import annotations

import asyncio
import itertools
import struct
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock
from typing import Protocol

import serial


class ModbusError(OSError):
    pass


class WriteCancelled(Exception):
    """The frame was discarded before any bytes were sent."""


class Reader(Protocol):
    async def read(self, address: int, count: int) -> tuple[int, ...]: ...


def words32(value: int) -> tuple[int, int]:
    return struct.unpack(">HH", struct.pack(">i", value))


def signed32(words: tuple[int, ...], offset: int) -> int:
    return struct.unpack(">i", struct.pack(">HH", *words[offset:offset + 2]))[0]


def signed16(value: int) -> int:
    return value - 65536 if value >= 32768 else value


def crc(frame: bytes) -> bytes:
    value = 0xFFFF
    for byte in frame:
        value ^= byte
        for _ in range(8):
            value = (value >> 1) ^ (0xA001 if value & 1 else 0)
    return struct.pack("<H", value)


def read_request(address: int, count: int) -> bytes:
    return struct.pack(">BHH", 3, address, count)


def read_response(reply: bytes, count: int) -> tuple[int, ...]:
    if len(reply) != count * 2 + 2 or reply[:2] != bytes((3, count * 2)):
        raise ModbusError("invalid register response")
    return struct.unpack(f">{count}H", reply[2:])


@dataclass(frozen=True, slots=True)
class Endpoint:
    host: str
    port: int
    unit: int


class Tcp:
    """One persistent connection per device; one request in flight on it at a time.

    Any error closes the connection so a late or partial reply can never be read as the answer
    to the next request; the next request reconnects. Waiting for the lock is not part of the
    request timeout, so a write queued behind a slow poll is not reported as a lost write.
    """

    _transactions = itertools.count(1)

    def __init__(self, endpoint: Endpoint, timeout: float):
        self.endpoint = endpoint
        self.timeout = timeout
        self.lock = asyncio.Lock()
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.connects = 0

    def close(self) -> None:
        if self.writer is not None:
            self.writer.close()
        self.reader = self.writer = None

    async def request(self, pdu: bytes, allow_send: Callable[[], bool] | None = None) -> bytes:
        endpoint = self.endpoint
        async with self.lock:
            transaction = next(self._transactions) & 65535
            try:
                async with asyncio.timeout(self.timeout):
                    if self.writer is None or self.writer.is_closing():
                        self.close()
                        self.reader, self.writer = await asyncio.open_connection(endpoint.host, endpoint.port)
                        self.connects += 1
                    reader, writer = self.reader, self.writer
                    if allow_send is not None and not allow_send():
                        raise WriteCancelled
                    writer.write(struct.pack(">HHHB", transaction, 0, len(pdu) + 1, endpoint.unit) + pdu)
                    await writer.drain()
                    tid, protocol, length, unit = struct.unpack(">HHHB", await reader.readexactly(7))
                    if (tid, protocol, unit) != (transaction, 0, endpoint.unit) or not 2 <= length <= 254:
                        raise ModbusError("invalid MBAP header")
                    return await reader.readexactly(length - 1)
            except WriteCancelled:
                raise
            except (TimeoutError, asyncio.IncompleteReadError, OSError) as exc:
                self.close()
                raise ModbusError(str(exc) or type(exc).__name__) from exc
            except BaseException:
                self.close()
                raise

    async def read(self, address: int, count: int) -> tuple[int, ...]:
        return read_response(await self.request(read_request(address, count)), count)

    async def write_multiple(self, address: int, words: tuple[int, ...], allow_send: Callable[[], bool] | None = None) -> None:
        header = struct.pack(">BHH", 16, address, len(words))
        reply = await self.request(header + bytes((len(words) * 2,)) + struct.pack(f">{len(words)}H", *words), allow_send)
        if reply != header:
            raise ModbusError("invalid FC16 acknowledgment")


class Rtu:
    """One owner and one bounded request at a time on the serial bus."""

    def __init__(self, port: str, baud: int, unit: int, timeout: float, parity: str = "E"):
        self.port = port
        self.baud = baud
        self.unit = unit
        self.timeout = timeout
        self.parity = parity
        self.connection: serial.Serial | None = None
        self.lock = RLock()

    def _read(self, address: int, count: int, unit: int | None = None) -> tuple[int, ...]:
        with self.lock:
            return self._read_locked(address, count, self.unit if unit is None else unit)

    def _open(self):
        if self.connection is None:
            self.connection = serial.Serial(self.port, self.baud, parity=self.parity,
                                            timeout=self.timeout, write_timeout=self.timeout)
        return self.connection

    def _write_single(self, address: int, value: int, unit: int) -> None:
        """Function 6 (M5: cabinet cooling/dehumidifier command). Shares the bus lock with reads."""
        with self.lock:
            try:
                connection = self._open()
                connection.reset_input_buffer()
                frame = bytes((unit, 6)) + address.to_bytes(2, "big") + value.to_bytes(2, "big")
                connection.write(frame + crc(frame))
                reply = connection.read(8)
                if reply != frame + crc(frame):
                    raise ModbusError("RTU write refused or timed out")
            except (OSError, serial.SerialException):
                self.close()
                raise

    async def write_single(self, address: int, value: int, unit: int) -> None:
        await asyncio.to_thread(self._write_single, address, value, unit)

    def _read_locked(self, address: int, count: int, unit: int | None = None) -> tuple[int, ...]:
        unit = self.unit if unit is None else unit
        try:
            connection = self._open()
            connection.reset_input_buffer()
            frame = bytes((unit,)) + read_request(address, count)
            if connection.write(frame + crc(frame)) != 8:
                raise ModbusError("short serial write")
            reply = connection.read(count * 2 + 5)
            if len(reply) != count * 2 + 5 or reply[0] != unit or crc(reply[:-2]) != reply[-2:]:
                raise ModbusError("RTU timeout, length, unit or CRC")
            return read_response(reply[1:-2], count)
        except (OSError, serial.SerialException):
            self.close()
            raise

    async def read(self, address: int, count: int) -> tuple[int, ...]:
        return await asyncio.to_thread(self._read, address, count)

    def unit_view(self, unit: int) -> "RtuUnit":
        return RtuUnit(self, unit)

    def close(self) -> None:
        with self.lock:
            if self.connection is not None:
                self.connection.close()
                self.connection = None


class RtuUnit:
    """Another slave on the same RS485 bus (one serial owner, one request at a time)."""

    def __init__(self, bus: Rtu, unit: int):
        self.bus, self.unit = bus, unit

    async def read(self, address: int, count: int) -> tuple[int, ...]:
        return await asyncio.to_thread(self.bus._read, address, count, self.unit)

    async def write_single(self, address: int, value: int) -> None:
        await self.bus.write_single(address, value, self.unit)
