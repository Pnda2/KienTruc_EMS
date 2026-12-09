"""zoe-ems-cloud: northbound MQTT adapter, "ZOE protocol" (provisional v1, until the mentor's spec).

A separate process (like Guard): it only talks to Core through the LocalApi socket with
origin="cloud", so every cloud command passes Safety L3 and the Arbiter. If this process or the
broker dies, Core keeps running locally; a REMOTE setpoint then expires by its TTL.

Topics (prefix zoe/<site_id>/):
  status     retained  "online" / "offline" (MQTT will)                       gateway -> cloud
  telemetry  QoS 0     envelope type=telemetry, every telemetry_s           gateway -> cloud
  event      QoS 1     envelope type=event, one per audit record (id dedupe)   gateway -> cloud
  cmd        QoS 1     {"v":1,"id","ts","action",...}                          cloud -> gateway
  reply      QoS 1     envelope type=reply {"id","ok","error"|result}         gateway -> cloud
  station/cmd, station/reply: the same commands for ems-station (M4, origin="station"); cloud and
             station are both REMOTE masters and the single REMOTE lease decides who commands.
Command actions: status, stop, grant {seconds, lease?}, set {power_w, ttl, lease}, revoke.
Core refuses grant/set unless the operator put the site in mode REMOTE.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import ssl
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import yaml

from zoe_ems.cli import request as core_request
from zoe_ems.mqtt import Client, MqttError

LOG = logging.getLogger("zoe_ems.cloud")
VERSION = 1
COMMAND_FIELDS = {"status": set(), "stop": set(), "revoke": set(),
                  "grant": {"seconds", "lease"}, "set": {"power_w", "ttl", "lease"}}
DEFAULTS = {"broker": {"host": "127.0.0.1", "port": 1883, "tls": False, "cafile": None, "user": "gateway",
                       "password": ""},
            "site_id": "bench", "telemetry_s": 5.0, "event_s": 2.0, "max_command_age_s": 30.0}


def load_config(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    config = {**DEFAULTS, **{k: v for k, v in data.items() if k != "broker"}}
    config["broker"] = {**DEFAULTS["broker"], **(data.get("broker") or {})}
    if not isinstance(config["site_id"], str) or not config["site_id"].replace("-", "").isalnum():
        raise ValueError("site_id: letters, digits and -")
    return config


def telemetry(status: dict) -> dict:
    """Subset of Core status for the cloud (keeps one MQTT message small)."""
    channels = status.get("channels", {})
    value = lambda key: (channels.get(key) or {}).get("value")  # noqa: E731
    last = status.get("last_result") or {}
    return {"mode": status.get("mode"), "enabled": status.get("enabled"), "started": status.get("started"),
            "fault": status.get("fault"), "lease_source": status.get("lease_source"), "lease_id": status.get("lease_id"),
            "soc": value("bms.soc"), "limit_charge_w": value("bms.limit_charge"),
            "limit_discharge_w": value("bms.limit_discharge"), "p_grid_w": value("meter.p_grid"), "p_ac_w": value("pcs.p_ac"),
            "requested_w": last.get("requested_w"), "sent_w": last.get("sent_w"),
            "rule": (status.get("strategy") or {}).get("rule"), "config": status.get("config"),
            "configver": (status.get("configver") or {}).get("applied"),
            "reduced": status.get("reduced")}


class Adapter:
    def __init__(self, config: dict, socket_path: Path, state_dir: Path):
        self.config, self.socket_path, self.state_dir = config, socket_path, state_dir
        self.prefix = f"zoe/{config['site_id']}/"
        self.client: Client | None = None
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.cursor = self._load_cursor()
        self.stats = {"commands": 0, "refused": 0, "events": 0, "connects": 0}

    # -- helpers -------------------------------------------------------------------------------
    def _load_cursor(self) -> float:
        try:
            return float((self.state_dir / "event_cursor").read_text())
        except (OSError, ValueError):
            return time.time()  # first start: do not flood the cloud with old audit records

    def _save_cursor(self) -> None:
        temporary = self.state_dir / ".event_cursor"
        temporary.write_text(repr(self.cursor))
        temporary.replace(self.state_dir / "event_cursor")

    def envelope(self, kind: str, data: Any) -> bytes:
        return json.dumps({"v": VERSION, "site": self.config["site_id"], "ts": round(time.time(), 3),
                           "type": kind, "data": data}, separators=(",", ":"), default=str).encode()

    async def core(self, message: dict, origin: str = "cloud") -> dict:
        return await core_request(self.socket_path, {**message, "origin": origin})

    # -- commands ------------------------------------------------------------------------------
    async def on_message(self, topic: str, payload: bytes) -> None:
        channels = {self.prefix + "cmd": ("cloud", "reply"), self.prefix + "station/cmd": ("station", "station/reply")}
        if topic not in channels:
            return
        origin, reply_topic = channels[topic]
        command_id = action = None
        try:
            if len(payload) > 2048:
                raise ValueError("command too large")
            command = json.loads(payload)
            if not isinstance(command, dict):
                raise ValueError("command must be an object")
            command_id = command.get("id")
            if not isinstance(command_id, str) or not 0 < len(command_id) <= 64:
                command_id = None
                raise ValueError("id: 1..64 characters required")
            if command.get("v") != VERSION:
                raise ValueError(f"protocol version {VERSION} required")
            if command_id in self.seen:
                return  # QoS 1 duplicate: already executed and answered
            self.seen[command_id] = None
            while len(self.seen) > 512:
                self.seen.popitem(last=False)
            sent = command.get("ts")
            if type(sent) not in (int, float) or abs(time.time() - sent) > self.config["max_command_age_s"]:
                raise ValueError("stale or missing ts (check clocks)")
            action = command.get("action")
            if action not in COMMAND_FIELDS:
                raise ValueError("unknown action")
            fields = {key: command[key] for key in COMMAND_FIELDS[action] if key in command}
            if action == "grant":
                fields.setdefault("lease", None)
            if action in ("grant", "set"):
                fields["source"] = "REMOTE"
            response = await self.core({"action": action, **fields}, origin)
        except (ValueError, OSError, EOFError, TimeoutError) as exc:
            response = {"ok": False, "error": str(exc) or type(exc).__name__}
        self.stats["commands"] += 1
        if not response.get("ok"):
            self.stats["refused"] += 1
        if command_id is not None:
            data = {"id": command_id, **response}
            if action == "status" and response.get("ok"):
                data = {"id": command_id, "ok": True, "status": telemetry(response)}
            try:
                await self.client.publish(self.prefix + reply_topic, self.envelope("reply", data), qos=1)
            except (MqttError, OSError, TimeoutError):
                LOG.warning("reply %s not delivered", command_id)

    # -- uplink --------------------------------------------------------------------------------
    async def telemetry_loop(self) -> None:
        while True:
            try:
                status = await self.core({"action": "status"})
                data = {**telemetry(status), "core_connected": True, "adapter": self.stats}
            except (OSError, EOFError, ValueError, TimeoutError):
                data = {"core_connected": False, "adapter": self.stats}
            await self.client.publish(self.prefix + "telemetry", self.envelope("telemetry", data))
            await asyncio.sleep(self.config["telemetry_s"])

    async def event_loop(self) -> None:
        while True:
            try:
                recent = (await self.core({"action": "events"})).get("events", [])
            except (OSError, EOFError, ValueError, TimeoutError):
                recent = []
            for event in sorted((e for e in recent if e.get("utc", 0) > self.cursor), key=lambda e: e["utc"]):
                event_id = f"{event['utc']:.6f}-{event.get('kind')}"
                await self.client.publish(self.prefix + "event", self.envelope("event", {"id": event_id, **event}),
                                          qos=1)
                self.cursor = event["utc"]
                self.stats["events"] += 1
                self._save_cursor()
            await asyncio.sleep(self.config["event_s"])

    async def session(self) -> None:
        broker = self.config["broker"]
        tls = None
        if broker["tls"]:
            tls = ssl.create_default_context(cafile=broker["cafile"])
            tls.check_hostname = False  # bench: the self-signed certificate is pinned by cafile
        self.client = Client(f"zoe-gw-{self.config['site_id']}", user=broker["user"], password=broker["password"],
                             will=(self.prefix + "status", b"offline", True))
        self.client.handler = self.on_message
        await self.client.connect(broker["host"], broker["port"], tls)
        self.stats["connects"] += 1
        LOG.info("connected to %s:%s as %s", broker["host"], broker["port"], broker["user"])
        try:
            await self.client.subscribe(self.prefix + "cmd", qos=1)
            await self.client.subscribe(self.prefix + "station/cmd", qos=1)
            await self.client.publish(self.prefix + "status", b"online", qos=1, retain=True)
            tasks = [asyncio.create_task(self.telemetry_loop()), asyncio.create_task(self.event_loop()),
                     asyncio.create_task(self.client.closed.wait())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                if task.exception() is not None:
                    raise task.exception()
        finally:
            await self.client.close()

    async def run(self) -> None:
        backoff = 1.0
        while True:
            started = time.monotonic()
            try:
                await self.session()
            except (MqttError, OSError, TimeoutError, asyncio.IncompleteReadError) as exc:
                LOG.warning("broker session ended: %s", exc)
            if time.monotonic() - started > 30:
                backoff = 1.0
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    parser.add_argument("--config", type=Path,
                        default=Path(credentials, "cloud.yaml") if credentials else Path("/etc/zoe-ems/cloud/cloud.yaml"))
    parser.add_argument("--socket", type=Path, default=Path("/run/zoe-ems/core.sock"))
    parser.add_argument("--state", type=Path, default=Path(os.environ.get("STATE_DIRECTORY", "/var/lib/zoe-ems-cloud")))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args.state.mkdir(parents=True, exist_ok=True)
    try:
        asyncio.run(Adapter(load_config(args.config), args.socket, args.state).run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
