"""Small, bounded local messages and systemd notification."""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import struct
from pathlib import Path

FRAME_LIMIT = 4096


async def receive(reader: asyncio.StreamReader, timeout: float) -> dict:
    async with asyncio.timeout(timeout):
        line = await reader.readline()
    if not line:
        raise EOFError("IPC disconnected")
    if len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
        raise ValueError("invalid IPC frame")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("IPC message must be an object")
    return value


async def send(writer: asyncio.StreamWriter, value: dict, timeout: float) -> None:
    data = json.dumps(value, allow_nan=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > FRAME_LIMIT:
        raise ValueError("response exceeds IPC limit")
    writer.write(data)
    async with asyncio.timeout(timeout):
        await writer.drain()


def peer_uid(writer: asyncio.StreamWriter) -> int:
    connection = writer.get_extra_info("socket")
    _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return uid


async def unix_server(path: Path, callback) -> asyncio.AbstractServer:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_socket():
        path.unlink()
    server = await asyncio.start_unix_server(callback, path, limit=FRAME_LIMIT)
    path.chmod(0o660)
    return server


def notify(message: str) -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
            client.sendto(message.encode(), "\0" + address[1:] if address.startswith("@") else address)


def shutdown_event() -> asyncio.Event:
    event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, event.set)
    return event
