"""Bench "EMS Cloud" simulator: the other end of zoe-ems-cloud over MQTT (ZOE protocol v1).

  python scripts/cloud_sim.py --host 192.168.4.108 --password-file cloud.pass watch
  python scripts/cloud_sim.py ... status
  python scripts/cloud_sim.py ... run --power 10000 --ttl 5 --seconds 60   # grant REMOTE, hold SET_P, revoke
  python scripts/cloud_sim.py ... stop

TLS on 8883 with the gateway's self-signed certificate pinned (--cafile web.crt), user "cloud".
Mode REMOTE and Enable are set by the operator on the site (Web/CLI); the cloud cannot do that.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zoe_ems.mqtt import Client  # noqa: E402


class Cloud:
    def __init__(self, args):
        self.args, self.prefix = args, f"zoe/{args.site}/"
        self.replies: dict[str, asyncio.Future] = {}
        self.client = Client(f"ems-cloud-sim-{uuid.uuid4().hex[:6]}", user=args.user,
                             password=Path(args.password_file).read_text().strip())
        self.client.handler = self.on_message
        self.verbose = False

    async def on_message(self, topic: str, payload: bytes) -> None:
        name = topic[len(self.prefix):]
        if name == "status":
            print(f"[status] {payload.decode()}")
            return
        message = json.loads(payload)
        data = message.get("data", {})
        if name == "reply" and data.get("id") in self.replies:
            self.replies.pop(data["id"]).set_result(data)
        elif name == "event":
            details = {k: v for k, v in data.items() if k not in ("id", "utc", "kind")}
            print(f"[event] {time.strftime('%H:%M:%S', time.localtime(data.get('utc', 0)))} {data.get('kind')} {details}")
        elif name == "telemetry" and self.verbose:
            keys = ("mode", "enabled", "started", "fault", "lease_source", "soc", "p_grid_w", "requested_w", "sent_w",
                    "rule", "core_connected")
            print("[telemetry] " + " ".join(f"{k}={data.get(k)}" for k in keys))

    async def command(self, action: str, **fields) -> dict:
        command_id = uuid.uuid4().hex[:12]
        future = asyncio.get_running_loop().create_future()
        self.replies[command_id] = future
        sent = time.monotonic()
        await self.client.publish(self.prefix + "cmd", json.dumps(
            {"v": 1, "id": command_id, "ts": time.time(), "action": action, **fields}).encode(), qos=1)
        reply = await asyncio.wait_for(future, 5)
        reply["rtt_ms"] = round((time.monotonic() - sent) * 1000)
        return reply

    async def main(self) -> None:
        tls = None
        if self.args.port == 8883:
            tls = ssl.create_default_context(cafile=self.args.cafile)
            tls.check_hostname = False
        await self.client.connect(self.args.host, self.args.port, tls)
        await self.client.subscribe(self.prefix + "#", qos=1)
        action = self.args.action
        if action == "watch":
            self.verbose = True
            await asyncio.sleep(self.args.seconds)
        elif action in ("status", "stop", "revoke"):
            print(json.dumps(await self.command(action), ensure_ascii=False))
        elif action == "run":
            granted = await self.command("grant", seconds=max(self.args.seconds + 30, 60), lease=None)
            print("grant", granted)
            if not granted.get("ok"):
                return
            lease, end = granted["lease"], time.monotonic() + self.args.seconds
            while time.monotonic() < end:
                try:
                    reply = await self.command("set", power_w=self.args.power, ttl=self.args.ttl, lease=lease)
                    status = await self.command("status")
                except TimeoutError:
                    print(time.strftime("%H:%M:%S"), "no reply: gateway adapter offline (PCS stops by TTL)")
                    continue
                s = status.get("status", {})
                print(time.strftime("%H:%M:%S"), f"set {self.args.power} W ok={reply.get('ok')} {reply.get('error') or ''} rtt={reply['rtt_ms']} ms"
                      f" | started={s.get('started')} sent={s.get('sent_w')} p_ac={s.get('p_ac_w')} soc={s.get('soc')}")
                await asyncio.sleep(self.args.ttl * .4)
            try:
                print("revoke", await self.command("revoke"))
            except TimeoutError:
                print("revoke: no reply")
        await self.client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="192.168.4.108")
    parser.add_argument("--port", type=int, default=8883)
    parser.add_argument("--cafile", default="web.crt")
    parser.add_argument("--user", default="cloud")
    parser.add_argument("--password-file", default="cloud.pass")
    parser.add_argument("--site", default="bench")
    parser.add_argument("action", choices=["watch", "status", "stop", "revoke", "run"])
    parser.add_argument("--power", type=int, default=10000)
    parser.add_argument("--ttl", type=float, default=5)
    parser.add_argument("--seconds", type=float, default=30)
    asyncio.run(Cloud(parser.parse_args()).main())


if __name__ == "__main__":
    main()
