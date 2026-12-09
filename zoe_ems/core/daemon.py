"""Phase 1 core lifecycle and independent polling/control tasks."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

from zoe_ems.config import fingerprint, load, validate_schedule
from zoe_ems.ipc import FRAME_LIMIT, notify, peer_uid, receive, send, shutdown_event, unix_server
from zoe_ems.modbus import Endpoint, Reader, Rtu, Tcp

from .arbiter import Arbiter, Mode
from .configapi import ConfigApi
from .updateapi import UpdateApi
from .configver import ConfigVer
from .health import Health
from .local import LocalApi
from . import model
from .model import COUNTS, DI_NAMES, Model
from .profile import load_profile
from .supervise import Supervisor
from .safety import Finding, Safety
from .store import Store
from .strategy import Scheduler

LOG = logging.getLogger(__name__)


class GpioDi:
    def __init__(self, configuration: dict):
        import gpiod
        from gpiod.edge_event import EdgeEvent
        from gpiod.line import Direction, Edge, Value

        self.active = Value.ACTIVE
        self.rising = EdgeEvent.Type.RISING_EDGE
        self.offsets = [configuration[signal]["line"] for signal in DI_NAMES]
        config = {configuration[signal]["line"]: gpiod.LineSettings(
            direction=Direction.INPUT, edge_detection=Edge.BOTH, active_low=configuration[signal]["active_low"])
                  for signal in DI_NAMES}
        self.request = gpiod.request_lines(configuration["chip"], config=config, consumer="zoe-ems-di")

    async def read(self, address: int, count: int) -> tuple[int, ...]:
        value = sum((signal == self.active) << bit
                    for bit, signal in enumerate(self.request.get_values(self.offsets)))
        return (value,)

    def close(self) -> None:
        self.request.release()

    async def watch(self, core: Core) -> None:
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        loop.add_reader(self.request.fd, ready.set)
        try:
            while True:
                await ready.wait()
                ready.clear()
                if not self.request.wait_edge_events(0):
                    continue
                for event in self.request.read_edge_events(max_events=32):
                    if event.event_type == self.rising:
                        signal = DI_NAMES[self.offsets.index(event.line_offset)]
                        core.arbiter.trip(Finding(f"DI_{signal.upper()}"))
                core.model.components["di"].update(await self.read(0, 1), monotonic())
                core.safety_changed.set()
        finally:
            loop.remove_reader(self.request.fd)


class Core:
    def __init__(self, site: dict, limits: dict, store: Store, saved: dict):
        self.site, self.limits, self.store = site, limits, store
        self.startup_until = monotonic() + max(limits["device_age_s"], limits["meter_age_s"]) + .2
        hvac = site.get("hvac")
        self.model = Model(limits, {"hvac": hvac["interval_s"] * 3} if hvac else None)
        self.safety = Safety(limits)
        self.scheduler = Scheduler(site["strategy"], limits)
        self.connections: dict[str, Tcp] = {}
        self.storage_info: dict = {}
        self.configapi: ConfigApi | None = None
        self.updateapi: UpdateApi | None = None
        self.health = Health(Path(site["paths"]["database"]), limits)
        self.runtime = Path(site["paths"]["runtime"])
        self.run_id = uuid4().hex
        self.cycle_progress = self.safety_progress = 0.0
        self.cycle_count = self.missed_cycles = 0
        self.max_cycle_lateness_ms = 0.0
        self.arbiter = Arbiter(self.tcp("pcs"), self.model, self.safety, store, limits, saved)
        self.arbiter.storage_ready = False
        self.safety_changed = asyncio.Event()
        self.config_id: dict = {}
        # Bench option: a poll that returns no sample keeps the last one, which turns STALE after
        # device_age_s. A sample with invalid content is always BAD at once.
        self.tolerate_poll_errors = bool(limits.get("tolerate_poll_errors", False))
        self.poll_errors = {name: 0 for name in self.model.components}
        self.supervisor = Supervisor(site, limits, self.arbiter._audit)
        self.unit_failures: list[dict] = []  # M7: reported by zoe-ems-failed@ (root)
        self.schedule_source = "site.yaml"

    def tcp(self, name: str) -> Tcp:
        config = self.site[name]
        connection = Tcp(Endpoint(config["host"], config["port"], config["unit"]), self.limits["io_timeout_s"])
        self.connections[name] = connection
        return connection

    def close_connections(self) -> None:
        for connection in self.connections.values():
            connection.close()

    async def poll(self, name: str, adapter: Reader | None, period: float | None = None) -> None:
        component = self.model.components[name]
        count = model.PROFILE.components[name].count
        period = self.limits["poll_s"] if period is None else period
        while True:
            start = monotonic()
            try:
                if name == "pcs":
                    await self.arbiter.read_pcs()
                else:
                    assert adapter is not None
                    registers = await adapter.read(model.PROFILE.components[name].address, count)
                    component.update(registers, monotonic())
            except (OSError, ValueError) as exc:
                transport = isinstance(exc, OSError)
                if transport:
                    self.poll_errors[name] += 1
                # A late error from an older PCS request cannot invalidate a newer sample.
                if (not (transport and self.tolerate_poll_errors)
                        and (name != "pcs" or self.arbiter.pcs_observed_at <= start)):
                    component.mark_bad()
            self.safety_changed.set()
            await asyncio.sleep(max(.005, period - (monotonic() - start)))

    async def safety_loop(self) -> None:
        while True:
            self.safety_changed.clear()
            self.arbiter.evaluate(missing_ok=monotonic() < self.startup_until)
            self.safety_progress = monotonic()
            try:
                await asyncio.wait_for(self.safety_changed.wait(), timeout=.03)
            except TimeoutError:
                pass

    async def cycle(self) -> None:
        deadline = monotonic()
        while True:
            now = monotonic()
            self.max_cycle_lateness_ms = max(self.max_cycle_lateness_ms, (now - deadline) * 1000)
            image = self.model.image(now)
            arbiter = self.arbiter
            manual = arbiter.manual if arbiter.manual and arbiter.manual.expires > now else None
            proposal = self.scheduler.propose(image, manual.power if manual else None, arbiter.mode == Mode.AUTO)
            if proposal is not None:
                arbiter.offer(proposal, manual)
            self.cycle_count += 1
            if not self.health.reduced or self.cycle_count % 5 == 0:
                self.health.telemetry.append({"time": now, **{key: channel.value for key, channel in image.channels.items()}})
            self.cycle_progress = monotonic()
            deadline += self.limits["cycle_s"]
            while deadline < self.cycle_progress:
                deadline += self.limits["cycle_s"]
                self.missed_cycles += 1
            await asyncio.sleep(max(0, deadline - monotonic()))

    async def health_loop(self) -> None:
        while True:
            try:
                self.health.update(await asyncio.to_thread(self.health.sample))
                self.scheduler.clock_ok = self.health.metrics.get("clock_synced") is not False
                if self.configapi is not None:
                    self.configapi.poll_result()
                if self.updateapi is not None:
                    self.updateapi.poll_result()
                self.arbiter.storage_ready = self.health.metrics["disk_free_mib"] >= self.limits["disk_min_mib"]
                if not self.arbiter.storage_ready:
                    self.arbiter.trip(Finding("DISK_LOW"))
            except OSError:
                self.arbiter.storage_ready = False
                self.arbiter.trip(Finding("STORAGE_HEALTH_UNKNOWN"))
            await asyncio.sleep(2)

    async def supervise_loop(self) -> None:
        """M5: alarms every second; cooling/dehumidifier control at hvac.interval_s."""
        last_control = 0.0
        while True:
            image = self.model.image()
            self.supervisor.evaluate(image, self.arbiter.fault)
            interval = (self.site.get("hvac") or {}).get("interval_s", 2)
            if monotonic() - last_control >= interval:
                last_control = monotonic()
                await self.supervisor.control(image)
            await asyncio.sleep(1)

    async def maintenance_loop(self) -> None:
        """Audit retention and WAL checkpoint: 1 min after boot, then hourly, sooner when disk runs low."""
        await asyncio.sleep(60)
        while True:
            try:
                self.storage_info = {**await self.store.maintain(self.site["audit"]), "utc": time()}
            except (OSError, sqlite3.Error) as exc:
                LOG.warning("audit maintenance failed: %s", exc)
                self.storage_info = {"error": str(exc), "utc": time()}
            for _ in range(self.site["audit"]["interval_s"] // 10):
                await asyncio.sleep(10)
                if self.health.reduced:
                    break

    async def watchdog(self) -> None:
        # systemd WatchdogSec restarts core only when all three control paths stall; guard L2 still
        # holds DO3 at STOP meanwhile. Mirrors the progress deadlines guard applies.
        progress = self.limits["progress_s"]
        while True:
            now = monotonic()
            marks = {"cycle": self.cycle_progress, "safety": self.safety_progress,
                     "writer": self.arbiter.writer_progress}
            if all(now - marks[key] < age for key, age in progress.items()):
                notify("WATCHDOG=1")
            await asyncio.sleep(1)

    async def guard_link(self, uid: int) -> None:
        path = self.runtime / "guard.sock"
        seq = 0
        limit = self.limits["guard_timeout_s"]
        arbiter = self.arbiter
        while True:
            writer = None
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path, limit=4096), limit)
                if peer_uid(writer) != uid:
                    raise ValueError("unexpected guard uid")
                while True:
                    seq += 1
                    arm = arbiter.arm_token
                    await send(writer, {"run": self.run_id, "seq": seq, "arm": arm,
                                        "progress": {"cycle": self.cycle_progress, "safety": self.safety_progress,
                                                     "writer": arbiter.writer_progress}}, limit / 2)
                    response = await receive(reader, limit / 2)
                    if response.get("seq") != seq or response.get("armed") not in (None, arm):
                        raise ValueError("invalid guard acknowledgment")
                    if arm == arbiter.arm_token:
                        arbiter.guard_response(response.get("armed"), denied=response.get("denied") is True)
                    else:
                        arbiter.guard_seen = monotonic()
                    await asyncio.sleep(self.limits["guard_period_s"])
            except (OSError, EOFError, ValueError):
                arbiter.guard_seen = 0
                arbiter.guard_armed = None
                if arbiter.arm_token:
                    arbiter.trip(Finding("GUARD_LINK_LOST"))
                await asyncio.sleep(self.limits["guard_period_s"])
            finally:
                if writer:
                    writer.close()

    def set_schedule(self, windows: object, actor: int) -> None:
        """Replace the AUTO schedule in memory only. site.yaml stays the persisted configuration."""
        if self.arbiter.arm_token is not None:
            raise ValueError("schedule change requires a stopped, non-enabled system")
        if not isinstance(windows, list):
            raise ValueError("invalid schedule window")
        schedule = []
        for window in windows:
            if not isinstance(window, list) or len(window) != 3:
                raise ValueError("invalid schedule window")
            schedule.append({"start_minute": window[0], "end_minute": window[1], "power_w": window[2]})
        validate_schedule(schedule)
        if any(type(window["power_w"]) is not int for window in schedule):
            raise ValueError("schedule power must be an integer")
        schedule.sort(key=lambda window: window["start_minute"])
        self.site["strategy"]["schedule"] = schedule
        self.schedule_source = "runtime"
        self.arbiter._audit("schedule_changed", windows=len(schedule), uid=actor,
                            schedule=[[w["start_minute"], w["end_minute"], w["power_w"]] for w in schedule])

    def events(self) -> dict:
        """Recent audit events and the schedule, newest first, trimmed to fit one IPC frame."""
        schedule = self.site["strategy"]["schedule"]
        events: list[dict] = []
        size = len(json.dumps({"ok": True, "schedule": schedule, "events": []}, separators=(",", ":")))
        for event in reversed(self.store.recent):
            cost = len(json.dumps(event, separators=(",", ":"), default=str)) + 1
            if size + cost > FRAME_LIMIT - 64:
                break
            events.append(json.loads(json.dumps(event, default=str)))
            size += cost
        return {"schedule": schedule, "events": events}

    def guard_waiver(self) -> dict | None:
        """M7: Guard publishes its bench waiver (DO3 not on a real line) so every screen shows it."""
        try:
            waiver = json.loads((Path(self.site["paths"]["runtime"]) / "guard-waiver.json").read_text())
            return {key: waiver.get(key) for key in ("reason", "expires", "by")}
        except (OSError, ValueError, AttributeError):
            return None

    def status(self) -> dict:
        arbiter = self.arbiter
        image = self.model.image()
        return {"mode": arbiter.mode, "lease_source": arbiter.lease.source if arbiter.lease else None,
                # Short hash: a master can tell whether the lease is its own without seeing tokens.
                "lease_id": hashlib.sha256(arbiter.lease.token.encode()).hexdigest()[:8] if arbiter.lease else None,
                "fault": arbiter.fault, "nmag": arbiter.nmag, "reconciled": arbiter.reconciled,
                "enabled": arbiter.arm_token is not None, "guard_armed": arbiter.guard_armed is not None,
                "started": arbiter.started, "last_result": arbiter.last_result, "storage_error": self.store.failed,
                "health": self.health.metrics, "reduced": self.health.reduced, "cycles": self.cycle_count,
                "missed_cycles": self.missed_cycles, "config": self.config_id,
                "poll_errors": self.poll_errors,
                "keepalive_lost": arbiter.keepalive_lost,
                "guard_waiver": self.guard_waiver(),
                "alarms": self.supervisor.listing(),
                "hvac": self.supervisor.status(self.model.image()),
                "profile": model.PROFILE.name,
                "unit_failures": self.unit_failures[-5:],
                "configver": None if self.configapi is None else {
                    **self.configapi.configver.summary(), "apply_pending": self.configapi.apply_pending}, "storage": self.storage_info,
                "connects": {name: connection.connects for name, connection in self.connections.items()}, "tolerate_poll_errors": self.tolerate_poll_errors,
                "strategy": {**self.scheduler.last, "peak_target_w": self.site["strategy"]["peak_target_w"],
                             "ramp_w_per_cycle": self.site["strategy"]["ramp_w_per_cycle"],
                             "schedule_windows": len(self.site["strategy"]["schedule"]),
                             "schedule_source": self.schedule_source,
                             "recharge": self.site["strategy"]["recharge"],
                             "soc_taper_pct": self.site["strategy"]["soc_taper_pct"]},
                "decision": arbiter.decision, "limits": {key: self.limits[key] for key in ("min_soc", "max_soc", "lease_max_s", "manual_ttl_max_s", "device_age_s")},
                "max_cycle_lateness_ms": round(self.max_cycle_lateness_ms, 2),
                "channels": {key: {"value": channel.value, "quality": channel.quality,
                                   "age_ms": round((image.timestamp_monotonic - channel.timestamp_monotonic) * 1000)}
                             for key, channel in image.channels.items()}}


async def run(directory: Path) -> None:
    import pwd

    site, limits = load(directory)
    model.set_profile(load_profile(site["profile"]))
    store = Store(Path(site["paths"]["database"]))
    meter = Rtu(**site["meter"], timeout=limits["io_timeout_s"])
    gpio = None
    server = None
    tasks = []
    worker = None
    core = None
    end_wait = None
    try:
        shutdown = shutdown_event()
        saved = await store.open()
        core = Core(site, limits, store, saved)
        core.config_id = fingerprint(directory)
        configver = ConfigVer(Path(site["paths"]["database"]), directory)
        config_events = await asyncio.to_thread(configver.open)
        arbiter = core.arbiter
        core.configapi = ConfigApi(configver, arbiter._audit,
                                   lambda: arbiter.arm_token is None and not arbiter.started and not arbiter.stop_pending)
        core.updateapi = UpdateApi(Path(site["paths"]["database"]), core.configapi.check, arbiter._audit,
                                   lambda: arbiter.arm_token is None and not arbiter.started and not arbiter.stop_pending)
        guard_uid = pwd.getpwnam(site["ipc"]["guard_user"]).pw_uid
        di = core.tcp("di") if site["di"]["type"] == "modbus" else GpioDi(site["di"])
        if isinstance(di, GpioDi):
            gpio = di
        worker = asyncio.create_task(store.run(), name="store")
        tasks = [asyncio.create_task(coro, name=name) for name, coro in (
            ("pcs", core.poll("pcs", None)), ("bms", core.poll("bms", core.tcp("bms"))),
            ("meter", core.poll("meter", meter)), ("di", core.poll("di", di)),
            ("safety", core.safety_loop()), ("cycle", core.cycle()), ("writer", core.arbiter.run()),
            ("guard", core.guard_link(guard_uid)), ("health", core.health_loop()),
            ("watchdog", core.watchdog()), ("maintenance", core.maintenance_loop()),
            ("supervise", core.supervise_loop()),
        )]
        if "hvac" in site:  # M5: cooling/dehumidifier on the meter's RS485 bus
            hvac_io = meter.unit_view(site["hvac"]["unit"])
            core.supervisor.hvac_io = hvac_io
            tasks.append(asyncio.create_task(core.poll("hvac", hvac_io, site["hvac"]["interval_s"]), name="hvac"))
        if gpio is not None:
            tasks.append(asyncio.create_task(gpio.watch(core), name="gpio-edges"))
        api = LocalApi(core.arbiter, core.status, core.events, core.set_schedule, core.configapi, core.updateapi)
        api.on_unit_failed = lambda unit, result: core.unit_failures.append(
            {"unit": unit, "result": result, "utc": round(time())})
        server = await unix_server(core.runtime / "core.sock", api.handle)
        core.arbiter._audit("core_boot", mode=core.arbiter.mode, config=core.config_id,
                            config_version=configver.applied)
        for kind, details in config_events:
            core.arbiter._audit(kind, **details)
        notify("READY=1")
        end_wait = asyncio.create_task(shutdown.wait())
        done, _ = await asyncio.wait([*tasks, worker, end_wait], return_when=asyncio.FIRST_COMPLETED)
        for task in done - {end_wait}:
            task.result()
            raise RuntimeError(f"{task.get_name()} exited unexpectedly")
    finally:
        if server is not None:
            server.close()
            await server.wait_closed()
            (core.runtime / "core.sock").unlink(missing_ok=True)
        if core is not None and tasks:
            core.arbiter.stop("core_shutdown", renew_authority=True)
            deadline = monotonic() + .7
            while core.arbiter.stop_pending and monotonic() < deadline:
                await asyncio.sleep(.025)
        if end_wait is not None:
            end_wait.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if core is not None:
            core.close_connections()
        if gpio is not None:
            gpio.close()
        await asyncio.to_thread(meter.close)
        await store.close(worker)
        if core is not None and core.configapi is not None:
            core.configapi.configver.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("/etc/zoe-ems"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run(args.config))


if __name__ == "__main__":
    main()
