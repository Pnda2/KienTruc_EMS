"""M3: zoe-ems-cloud adapter rules, LocalApi origin limits and the MQTT client against a tiny broker."""
from __future__ import annotations

import asyncio
import json
import struct
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from zoe_ems.cloud import Adapter, DEFAULTS
from zoe_ems.core.local import LocalApi
from zoe_ems.mqtt import Client, _length, _string


class FakeClient:
    def __init__(self):
        self.published: list[tuple[str, dict]] = []

    async def publish(self, topic, payload, qos=0, retain=False, timeout=5):
        self.published.append((topic, json.loads(payload)))


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.adapter = Adapter({**DEFAULTS, "broker": dict(DEFAULTS["broker"])}, Path("/nonexistent"),
                               Path(self.temp.name))
        self.sent: list[dict] = []

        async def core(message, origin="cloud"):
            self.sent.append(message if origin == "cloud" else {**message, "origin": origin})
            return {"ok": True}
        self.adapter.core = core
        self.adapter.client = FakeClient()

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def command(self, **fields):
        message = {"v": 1, "id": fields.pop("id", "c1"), "ts": fields.pop("ts", time.time()), **fields}
        await self.adapter.on_message("zoe/bench/cmd", json.dumps(message).encode())
        return self.adapter.client.published[-1][1]["data"] if self.adapter.client.published else None

    async def test_set_forced_to_remote_and_extra_fields_dropped(self):
        reply = await self.command(action="set", power_w=10000, ttl=5, lease="abc", source="LOCAL", mode="AUTO")
        self.assertEqual(self.sent, [{"action": "set", "power_w": 10000, "ttl": 5, "lease": "abc", "source": "REMOTE"}])
        self.assertEqual(reply, {"id": "c1", "ok": True})

    async def test_duplicate_stale_and_unknown_commands(self):
        await self.command(action="stop")
        await self.command(action="stop")  # QoS 1 redelivery of the same id
        self.assertEqual(len(self.sent), 1)
        self.assertIn("stale", (await self.command(id="c2", action="stop", ts=time.time() - 120))["error"])
        self.assertIn("unknown action", (await self.command(id="c3", action="enable"))["error"])
        self.assertIn("unknown action", (await self.command(id="c4", action="mode"))["error"])
        self.assertEqual(len(self.sent), 1)
        await self.adapter.on_message("zoe/bench/cmd", b"not json")
        await self.adapter.on_message("zoe/other/cmd", json.dumps({"v": 1, "id": "x", "action": "stop"}).encode())
        self.assertEqual(len(self.sent), 1)

    async def test_station_channel_uses_station_origin_and_reply_topic(self):
        message = {"v": 1, "id": "s1", "ts": time.time(), "action": "set", "power_w": 5000, "ttl": 3, "lease": "L"}
        await self.adapter.on_message("zoe/bench/station/cmd", json.dumps(message).encode())
        self.assertEqual(self.sent[-1]["origin"], "station")
        self.assertEqual(self.adapter.client.published[-1][0], "zoe/bench/station/reply")

    async def test_grant_defaults_to_new_lease(self):
        await self.command(action="grant", seconds=60)
        self.assertEqual(self.sent, [{"action": "grant", "seconds": 60, "lease": None, "source": "REMOTE"}])


class OriginTests(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_origin_limits(self):
        arbiter = SimpleNamespace(lease=SimpleNamespace(source="LOCAL"))
        local = LocalApi(arbiter, lambda: {"mode": "REMOTE"})
        self.assertEqual(await local.dispatch({"action": "status", "origin": "cloud"}, 1), {"mode": "REMOTE"})
        for request, error in (
                ({"action": "mode", "mode": "REMOTE"}, "not allowed"),
                ({"action": "enable"}, "not allowed"),
                ({"action": "reset"}, "not allowed"),
                ({"action": "grant", "source": "LOCAL", "seconds": 10}, "source REMOTE"),
                ({"action": "set", "source": "LOCAL", "power_w": 1, "ttl": 1, "lease": "x"}, "source REMOTE"),
                ({"action": "revoke"}, "REMOTE lease"),
                ({"action": "status", "token": "x"}, "not allowed")):
            with self.subTest(request=request), self.assertRaisesRegex(ValueError, error):
                await local.dispatch({**request, "origin": "cloud"}, 1)
        with self.assertRaisesRegex(ValueError, "not allowed"):
            await local.dispatch({"action": "status", "origin": "evil"}, 1)


class TinyBroker:
    """MQTT 3.1.1 subset: CONNACK, SUBACK, QoS 0/1 fan-out (exact topics and trailing #), PUBACK, PINGRESP."""

    def __init__(self):
        self.subscribers: list[tuple[str, asyncio.StreamWriter]] = []

    async def handle(self, reader, writer):
        try:
            while True:
                header = (await reader.readexactly(1))[0]
                size, shift = 0, 0
                while True:
                    digit = (await reader.readexactly(1))[0]
                    size |= (digit & 0x7F) << shift
                    shift += 7
                    if not digit & 0x80:
                        break
                body = await reader.readexactly(size)
                kind = header >> 4
                if kind == 1:
                    writer.write(b"\x20\x02\x00\x00")
                elif kind == 8:
                    packet_id = body[:2]
                    length = struct.unpack("!H", body[2:4])[0]
                    self.subscribers.append((body[4:4 + length].decode(), writer))
                    writer.write(b"\x90\x03" + packet_id + b"\x01")
                elif kind == 3:
                    qos = (header >> 1) & 3
                    length = struct.unpack("!H", body[:2])[0]
                    topic = body[2:2 + length].decode()
                    payload = body[2 + length + (2 if qos else 0):]
                    if qos:
                        writer.write(b"\x40\x02" + body[2 + length:4 + length])
                    for pattern, target in self.subscribers:
                        if pattern == topic or (pattern.endswith("#") and topic.startswith(pattern[:-1])):
                            out = _string(topic) + payload
                            target.write(bytes([0x30]) + _length(len(out)) + out)
                elif kind == 12:
                    writer.write(b"\xd0\x00")
                elif kind == 14:
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


class MqttTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_subscribe_roundtrip(self):
        broker = TinyBroker()
        server = await asyncio.start_server(broker.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        received = asyncio.Queue()
        listener = Client("listener", user="cloud", password="x")

        async def handler(topic, payload):
            await received.put((topic, payload))
        listener.handler = handler
        speaker = Client("speaker", user="gateway", password="y", will=("zoe/bench/status", b"offline", True))
        await listener.connect("127.0.0.1", port)
        await speaker.connect("127.0.0.1", port)
        await listener.subscribe("zoe/bench/#")
        await speaker.publish("zoe/bench/event", b'{"a":1}', qos=1)
        await speaker.publish("zoe/bench/telemetry", b"t")
        self.assertEqual(await asyncio.wait_for(received.get(), 2), ("zoe/bench/event", b'{"a":1}'))
        self.assertEqual(await asyncio.wait_for(received.get(), 2), ("zoe/bench/telemetry", b"t"))
        # A handler that itself publishes QoS 1 (the adapter's reply) must not deadlock the receive loop.
        async def answer(topic, payload):
            await speaker.publish("zoe/bench/reply", b"r", qos=1, timeout=1)
        speaker.handler = answer
        await speaker.subscribe("zoe/bench/cmd")
        await listener.publish("zoe/bench/cmd", b"c", qos=1)
        self.assertEqual(await asyncio.wait_for(received.get(), 2), ("zoe/bench/cmd", b"c"))
        self.assertEqual(await asyncio.wait_for(received.get(), 2), ("zoe/bench/reply", b"r"))
        self.assertFalse(speaker.closed.is_set())
        await speaker.close()
        await listener.close()
        self.assertTrue(listener.closed.is_set())
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
