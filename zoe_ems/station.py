"""ems-station (M4): station-level controller that splits one power target over several cabinets.

Outside the gateways, as in the mentor's diagram (ems-station: "phân bổ nhiều tủ · lease"). Each
real cabinet is a ZOE gateway reached over MQTT on zoe/<site>/station/cmd (origin="station"): the
station takes the cabinet's REMOTE lease once, renews it without stopping, and sends SET_P every
cycle with a short TTL. The gateway's Safety L3 and Arbiter still clamp or refuse every setpoint;
if the station dies, each cabinet stops after one TTL. Virtual cabinets are simple in-process
models so the allocation can be shown with one Pi.

Allocation (allocate): only available cabinets (REMOTE, enabled, no fault, fresh data, inside SOC
window) take part. Discharge is shared by weight capacity x (SOC - soc_min), charge by
capacity x (soc_max - SOC), so cabinets converge to the same SOC; each share is clamped to the
cabinet's limit (BMS limit for a real cabinet) and the rest is spread over the others
(water-filling). What no cabinet can take is reported as unmet.

  python -m zoe_ems.station --config config/station.bench.yaml --target 40000 --seconds 60
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import ssl
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from zoe_ems.mqtt import Client, MqttError


def lease_id(token: str) -> str:
    """Same short hash as Core status "lease_id"."""
    return hashlib.sha256(token.encode()).hexdigest()[:8]


@dataclass
class Share:
    name: str
    available: bool
    soc: float
    soc_min: float
    soc_max: float
    max_charge_w: int
    max_discharge_w: int


def allocate(target_w: int, cabinets: list[Share]) -> tuple[dict[str, int], int]:
    """Split target_w (+ discharge, - charge). Returns ({name: W}, unmet W)."""
    result = {cabinet.name: 0 for cabinet in cabinets}
    if target_w == 0:
        return result, 0
    discharge = target_w > 0
    room = {}
    weight = {}
    for cabinet in cabinets:
        if not cabinet.available:
            continue
        limit = cabinet.max_discharge_w if discharge else cabinet.max_charge_w
        energy = cabinet.soc - cabinet.soc_min if discharge else cabinet.soc_max - cabinet.soc
        if limit > 0 and energy > 0:
            room[cabinet.name], weight[cabinet.name] = limit, limit * energy
    remaining = abs(target_w)
    while remaining > 0 and weight:
        total = sum(weight.values())
        shares = {name: remaining * w / total for name, w in weight.items()}
        full = [name for name, share in shares.items() if share >= room[name]]
        if not full:
            for name, share in shares.items():
                result[name] += share
            remaining = 0
            break
        for name in full:  # clamp and give the rest to the others
            result[name] += room[name]
            remaining -= room[name]
            del weight[name]
    sign = 1 if discharge else -1
    rounded = {name: sign * int(round(value)) for name, value in result.items()}
    return rounded, sign * int(round(max(0.0, remaining)))


# -- cabinets ---------------------------------------------------------------------------------
@dataclass
class Virtual:
    """In-process cabinet: SOC integrates power, BMS-like limits, always REMOTE + enabled."""
    name: str
    max_w: int
    soc: float = 50.0
    capacity_wh: float = 2000.0
    soc_min: float = 10.0
    soc_max: float = 90.0
    power_w: int = 0
    note: str = ""

    def share(self) -> Share:
        return Share(self.name, True, self.soc, self.soc_min, self.soc_max, self.max_w, self.max_w)

    async def apply(self, power_w: int, ttl: float, dt: float) -> None:
        self.soc = min(100.0, max(0.0, self.soc - power_w * dt / 3600 / self.capacity_wh * 100))
        self.power_w = power_w

    def row(self) -> str:
        return f"{self.name}(ảo) soc={self.soc:5.1f}% P={self.power_w:>7} W"


@dataclass
class Gateway:
    """A real ZOE gateway over MQTT. Takes the REMOTE lease once, then only renews it."""
    name: str
    site: str
    soc_min: float = 10.0
    soc_max: float = 90.0
    lease_s: float = 120.0
    ttl_s: float = 3.0
    client: Client | None = None
    status: dict = field(default_factory=dict)
    lease: str | None = None
    lease_renew_at: float = 0.0
    note: str = ""
    replies: dict = field(default_factory=dict)
    power_w: int = 0

    async def command(self, action: str, **fields) -> dict:
        command_id = uuid.uuid4().hex[:12]
        future = asyncio.get_running_loop().create_future()
        self.replies[command_id] = future
        await self.client.publish(f"zoe/{self.site}/station/cmd", json.dumps(
            {"v": 1, "id": command_id, "ts": time.time(), "action": action, **fields}).encode(), qos=1)
        try:
            return await asyncio.wait_for(future, 2)
        except TimeoutError:
            self.replies.pop(command_id, None)
            return {"ok": False, "error": "no reply (gateway offline?)"}

    async def on_message(self, topic: str, payload: bytes) -> None:
        if topic == f"zoe/{self.site}/station/reply":
            data = json.loads(payload).get("data", {})
            future = self.replies.pop(data.get("id"), None)
            if future is not None and not future.done():
                future.set_result(data)

    async def refresh(self) -> None:
        reply = await self.command("status")
        self.status = reply.get("status", {}) if reply.get("ok") else {}
        self.status["_fresh"] = bool(reply.get("ok"))
        if self.status.get("lease_source") != "REMOTE" or (
                self.lease is not None and self.status.get("lease_id") != lease_id(self.lease)):
            self.lease = None  # gone (expired, revoked, mode) or taken by another master
        if not self.status["_fresh"]:
            self.note = reply.get("error", "")
        elif self.status.get("mode") != "REMOTE":
            self.note = "chờ người vận hành chọn REMOTE"
        elif self.lease is None and self.status.get("lease_source") == "REMOTE":
            self.note = "lease REMOTE đang thuộc nguồn khác: không cướp"
        else:
            await self._hold_lease()

    async def _hold_lease(self) -> None:
        if self.lease is not None and time.monotonic() < self.lease_renew_at:
            self.note = "" if self.status.get("enabled") else "chờ người vận hành Enable"
            return
        reply = await self.command("grant", seconds=self.lease_s, lease=self.lease)
        if reply.get("ok"):
            self.lease = reply["lease"]
            self.lease_renew_at = time.monotonic() + self.lease_s / 3
            self.note = "lease gia hạn" if reply.get("renewed") else "đã nhận lease REMOTE"
        else:
            self.lease, self.note = None, reply.get("error", "")

    def share(self) -> Share:
        s = self.status
        available = bool(s.get("_fresh") and s.get("mode") == "REMOTE" and s.get("enabled") and not s.get("fault")
                         and self.lease is not None and s.get("soc") is not None)
        return Share(self.name, available, s.get("soc") or 0.0, self.soc_min, self.soc_max,
                     int(s.get("limit_charge_w") or 0), int(s.get("limit_discharge_w") or 0))

    async def apply(self, power_w: int, ttl: float, dt: float) -> None:
        self.power_w = power_w
        if self.lease is None or not self.status.get("enabled"):
            return
        reply = await self.command("set", power_w=power_w, ttl=self.ttl_s, lease=self.lease)
        if not reply.get("ok"):
            self.note = "SET_P từ chối: " + str(reply.get("error"))
            if "lease" in str(reply.get("error")):
                self.lease = None  # another master took over: do not fight

    def row(self) -> str:
        s = self.status
        return (f"{self.name}(thật) soc={s.get('soc') or 0:5.1f}% P={self.power_w:>7} W"
                f" đọc lại p_ac={s.get('p_ac_w')} sent={s.get('sent_w')} {self.note}")


# -- runner -----------------------------------------------------------------------------------
async def run(config: dict, target_w: int, seconds: float, cycle_s: float = 1.0) -> list[dict]:
    broker = config["broker"]
    cabinets: list = []
    client = None
    gateways = [c for c in config["cabinets"] if c.get("kind") == "gateway"]
    if gateways:
        tls = None
        if broker.get("port", 8883) == 8883:
            tls = ssl.create_default_context(cafile=broker.get("cafile", "web.crt"))
            tls.check_hostname = False
        client = Client(f"ems-station-{uuid.uuid4().hex[:6]}", user=broker.get("user", "station"),
                        password=Path(broker.get("password_file", "station.pass")).read_text().strip())
        await client.connect(broker["host"], broker.get("port", 8883), tls)
    for item in config["cabinets"]:
        fields = {k: v for k, v in item.items() if k != "kind"}
        cabinets.append(Gateway(client=client, **fields) if item.get("kind") == "gateway" else Virtual(**fields))
    real = [c for c in cabinets if isinstance(c, Gateway)]
    if client is not None:
        async def dispatch(topic, payload):
            for cabinet in real:
                await cabinet.on_message(topic, payload)
        client.handler = dispatch
        for cabinet in real:
            await client.subscribe(f"zoe/{cabinet.site}/station/reply", qos=1)
    log: list[dict] = []
    end = time.monotonic() + seconds
    last = time.monotonic()
    try:
        while time.monotonic() < end:
            started = time.monotonic()
            await asyncio.gather(*(c.refresh() for c in real))
            plan, unmet = allocate(target_w, [c.share() for c in cabinets])
            dt = started - last
            last = started
            await asyncio.gather(*(c.apply(plan[c.name], cycle_s * 3, dt) for c in cabinets))
            entry = {"t": time.strftime("%H:%M:%S"), "target": target_w, "plan": plan, "unmet": unmet}
            log.append(entry)
            print(f"{entry['t']} mục tiêu {target_w:+} W  thiếu {unmet:+} W | " + " | ".join(c.row() for c in cabinets))
            await asyncio.sleep(max(0.0, cycle_s - (time.monotonic() - started)))
    finally:
        for cabinet in real:  # hand back: stop our setpoint and release the lease
            if cabinet.lease is not None:
                print(cabinet.name, "trả lease:", await cabinet.command("revoke"))
        if client is not None:
            await client.close()
    return log


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=Path("config/station.bench.yaml"))
    parser.add_argument("--target", type=int, required=True, help="W, + discharge / - charge (station total)")
    parser.add_argument("--seconds", type=float, default=60)
    args = parser.parse_args()
    config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    try:
        asyncio.run(run(config, args.target, args.seconds))
    except (MqttError, OSError) as exc:
        raise SystemExit(f"broker: {exc}")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
