"""Minimal asyncio MQTT 3.1.1 client (no third-party package: the gateway installs offline).

Enough for the northbound adapter and the bench cloud simulator: CONNECT with user/password and a
retained will, PUBLISH QoS 0/1 (QoS 1 waits for PUBACK), SUBSCRIBE QoS 0/1, PINGREQ keep-alive.
Incoming QoS 1 messages are acknowledged on receipt; each handler call runs in its own task. QoS 2 is not supported.
"""
from __future__ import annotations

import asyncio
import ssl
import struct
from typing import Awaitable, Callable

MAX_PACKET = 64 * 1024
Handler = Callable[[str, bytes], Awaitable[None]]


class MqttError(Exception):
    pass


def _string(text: str | bytes) -> bytes:
    data = text.encode() if isinstance(text, str) else text
    return struct.pack("!H", len(data)) + data


def _length(value: int) -> bytes:
    out = bytearray()
    while True:
        value, digit = divmod(value, 128)
        out.append(digit | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _packet(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + _length(len(body)) + body


class Client:
    def __init__(self, client_id: str, *, user: str | None = None, password: str | None = None,
                 keepalive: int = 30, will: tuple[str, bytes, bool] | None = None):
        self.client_id, self.user, self.password = client_id, user, password
        self.keepalive, self.will = keepalive, will
        self.handler: Handler | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ids = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self._handlers: set[asyncio.Task] = set()
        self.closed = asyncio.Event()

    # -- connection ----------------------------------------------------------------------------
    async def connect(self, host: str, port: int, tls: ssl.SSLContext | None = None, timeout: float = 5) -> None:
        async with asyncio.timeout(timeout):
            self._reader, self._writer = await asyncio.open_connection(host, port, ssl=tls)
            flags = 0x02  # clean session: the adapter re-subscribes and the outbox re-sends
            payload = _string(self.client_id)
            if self.will:
                topic, message, retain = self.will
                flags |= 0x04 | 0x08 | (0x20 if retain else 0)  # will, will QoS 1, retain
                payload += _string(topic) + _string(message)
            if self.user is not None:
                flags |= 0x80
                payload += _string(self.user)
            if self.password is not None:
                flags |= 0x40
                payload += _string(self.password)
            body = _string("MQTT") + bytes([4, flags]) + struct.pack("!H", self.keepalive) + payload
            self._writer.write(_packet(0x10, body))
            await self._writer.drain()
            kind, body = await self._read()
        if kind >> 4 != 2 or len(body) != 2 or body[1] != 0:
            codes = {1: "protocol", 2: "client id", 3: "server unavailable", 4: "bad user or password",
                     5: "not authorized"}
            raise MqttError(f"connect refused: {codes.get(body[1] if len(body) > 1 else -1, 'invalid CONNACK')}")
        self.closed.clear()
        self._tasks = [asyncio.create_task(self._receive()), asyncio.create_task(self._ping())]

    async def close(self) -> None:
        if self._writer is not None and not self._writer.is_closing():
            try:
                self._writer.write(b"\xe0\x00")  # DISCONNECT: the broker drops the will
                await asyncio.wait_for(self._writer.drain(), 1)
            except (OSError, TimeoutError):
                pass
        self._shutdown()

    def _shutdown(self) -> None:
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        if self._writer is not None:
            self._writer.close()
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(MqttError("connection closed"))
        self._waiting.clear()
        self.closed.set()

    # -- packets -------------------------------------------------------------------------------
    async def _read(self) -> tuple[int, bytes]:
        header = await self._reader.readexactly(1)
        size, shift = 0, 0
        while True:
            digit = (await self._reader.readexactly(1))[0]
            size |= (digit & 0x7F) << shift
            if not digit & 0x80:
                break
            shift += 7
            if shift > 21:
                raise MqttError("bad length")
        if size > MAX_PACKET:
            raise MqttError("packet too large")
        return header[0], await self._reader.readexactly(size)

    async def _send(self, data: bytes) -> None:
        if self._writer is None or self.closed.is_set():
            raise MqttError("not connected")
        self._writer.write(data)
        await asyncio.wait_for(self._writer.drain(), 5)

    def _next_id(self) -> int:
        self._ids = self._ids % 65535 + 1
        return self._ids

    async def _ping(self) -> None:
        try:
            while True:
                await asyncio.sleep(self.keepalive / 2)
                await self._send(b"\xc0\x00")
        except (OSError, MqttError, TimeoutError):
            self._shutdown()

    async def _receive(self) -> None:
        try:
            while True:
                header, body = await asyncio.wait_for(self._read(), self.keepalive * 1.5)
                kind = header >> 4
                if kind == 3:  # PUBLISH
                    qos = (header >> 1) & 3
                    length = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + length].decode()
                    rest = body[2 + length:]
                    packet_id = None
                    if qos:
                        packet_id, rest = struct.unpack("!H", rest[:2])[0], rest[2:]
                    if qos == 1:  # at-least-once: receivers dedupe by message id
                        await self._send(b"\x40\x02" + struct.pack("!H", packet_id))
                    if self.handler is not None:
                        # Own task: a handler that publishes QoS 1 needs this loop to read its PUBACK.
                        task = asyncio.create_task(self._handle(topic, rest))
                        self._handlers.add(task)
                        task.add_done_callback(self._handlers.discard)
                elif kind in (4, 9):  # PUBACK, SUBACK
                    packet_id = struct.unpack("!H", body[:2])[0]
                    future = self._waiting.pop(packet_id, None)
                    if future is not None and not future.done():
                        future.set_result(body[2:])
        except (OSError, asyncio.IncompleteReadError, MqttError, TimeoutError, UnicodeDecodeError, struct.error):
            pass
        finally:
            self._shutdown()

    async def _handle(self, topic: str, payload: bytes) -> None:
        try:
            await self.handler(topic, payload)
        except Exception:  # a bad message must not drop the connection
            pass

    async def _acknowledged(self, packet_id: int, data: bytes, timeout: float) -> bytes:
        future = asyncio.get_running_loop().create_future()
        self._waiting[packet_id] = future
        await self._send(data)
        try:
            return await asyncio.wait_for(future, timeout)
        finally:
            self._waiting.pop(packet_id, None)

    # -- API -----------------------------------------------------------------------------------
    async def publish(self, topic: str, payload: bytes, qos: int = 0, retain: bool = False,
                      timeout: float = 5) -> None:
        header = 0x30 | (qos << 1) | (1 if retain else 0)
        if qos == 0:
            await self._send(_packet(header, _string(topic) + payload))
            return
        packet_id = self._next_id()
        await self._acknowledged(packet_id, _packet(header, _string(topic) + struct.pack("!H", packet_id) + payload),
                                 timeout)

    async def subscribe(self, topic: str, qos: int = 1, timeout: float = 5) -> None:
        packet_id = self._next_id()
        granted = await self._acknowledged(
            packet_id, _packet(0x82, struct.pack("!H", packet_id) + _string(topic) + bytes([qos])), timeout)
        if not granted or granted[0] == 0x80:
            raise MqttError(f"subscribe refused: {topic}")
