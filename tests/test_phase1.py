from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from pathlib import Path
from time import monotonic

from scripts.bench_sim import Bench, ModbusServer, rtu_loop
from zoe_ems.config import load
from zoe_ems.core.arbiter import Action, Mode
from zoe_ems.core.daemon import Core
from zoe_ems.core.health import Health
from zoe_ems.core.local import LocalApi
from zoe_ems.core.safety import Finding
from zoe_ems.core.store import Store
from zoe_ems.core.strategy import Scheduler
from zoe_ems.guard.daemon import Guard
from zoe_ems.ipc import FRAME_LIMIT, receive, send
from zoe_ems.modbus import Endpoint, Rtu, Tcp, crc, read_response, ModbusError


async def until(predicate, timeout: float = 3) -> None:
    deadline = monotonic() + timeout
    while not predicate():
        if monotonic() >= deadline:
            raise AssertionError("condition did not become true")
        await asyncio.sleep(.012)


class Meter:
    def __init__(self, bench: Bench):
        self.bench = bench

    async def read(self, address: int, count: int) -> tuple[int, ...]:
        request = struct.pack(">BBHH", 1, 3, address, count)
        frame = self.bench.rtu(request + crc(request))
        if not frame:
            raise ModbusError("missing bench frame")
        return read_response(frame[1:-2], count)


class CoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.bench = Bench()
        self.server = ModbusServer(("127.0.0.1", 0), self.bench)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        self.thread.start()
        self.site, self.limits = load(Path("config"))
        self.site["paths"]["database"] = self.directory.name
        for device in ("pcs", "bms", "di"):
            self.site[device].update(host="127.0.0.1", port=self.server.server_address[1])
        await self.start_core()

    async def start_core(self):
        self.store = Store(Path(self.directory.name))
        self.core = Core(self.site, self.limits, self.store, await self.store.open())
        self.arbiter = self.core.arbiter
        self.api = LocalApi(self.arbiter, self.core.status, self.core.events, self.core.set_schedule)
        self.worker = asyncio.create_task(self.store.run())
        self.tasks = [asyncio.create_task(task) for task in (
            self.core.poll("pcs", None), self.core.poll("bms", self.core.tcp("bms")),
            self.core.poll("di", self.core.tcp("di")), self.core.poll("meter", Meter(self.bench)),
            self.core.safety_loop(), self.core.cycle(), self.arbiter.run(), self.guard_ack(), self.core.health_loop(),
        )]
        await until(lambda: self.arbiter.reconciled and self.arbiter.guard_seen > 0 and self.arbiter.storage_ready
                    and self.core.safety.inspect(self.core.model.image()) is None)

    async def guard_ack(self):
        while True:
            self.arbiter.guard_response(self.arbiter.arm_token)
            await asyncio.sleep(.05)

    async def close_core(self):
        for task in self.tasks:
            task.cancel()
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        self.core.close_connections()
        await self.store.close(self.worker)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result

    async def asyncTearDown(self):
        try:
            await self.close_core()
        finally:
            await asyncio.to_thread(self.server.shutdown)
            self.server.server_close()
            self.thread.join()

    async def enable_local(self) -> str:
        await self.api.dispatch({"action": "mode", "mode": "LOCAL"}, 1000)
        response = await self.api.dispatch({"action": "grant", "source": "LOCAL", "seconds": 20}, 1000)
        await until(lambda: self.arbiter.reconciled)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: self.arbiter.started)
        return response["lease"]

    async def set_power(self, value: int, source: str, lease: str) -> None:
        await self.api.dispatch({"action": "set", "power_w": value, "source": source, "lease": lease, "ttl": 5}, 1000)

    async def test_clamp_both_directions_and_readback(self):
        lease = await self.enable_local()
        for requested, expected in ((50_000, 30_000), (-50_000, -30_000)):
            await self.set_power(requested, "LOCAL", lease)
            await until(lambda: self.arbiter.last_result.get("g4") == expected)
            result = self.arbiter.last_result
            self.assertEqual(result["g2"], expected)
            self.assertEqual(result["actual_w"], expected)
            self.assertTrue(result["ack"])
            self.assertEqual(result["result"], "CONFIRMED")
        image = self.core.model.image()
        with self.assertRaises(TypeError):
            image.channels["new"] = None

    async def test_mode_change_pending_lease_and_remote_denial(self):
        lease = await self.enable_local()
        with self.assertRaisesRegex(ValueError, "lease denied"):
            await self.set_power(10_000, "REMOTE", lease)
        await self.set_power(10_000, "LOCAL", lease)
        self.arbiter.offer(10_000, self.arbiter.manual)
        self.assertIsNotNone(self.arbiter.pending)
        self.arbiter.set_mode(Mode.MAINTENANCE)
        self.assertIsNone(self.arbiter.pending)
        self.assertIsNone(self.arbiter.lease)
        with self.assertRaises(ValueError):
            self.arbiter.grant("REMOTE", 20)
        await until(lambda: self.arbiter.reconciled)
        self.assertNotIn((2, 10_000), self.bench.commands)
        self.arbiter.set_mode(Mode.REMOTE)
        remote, _ = self.arbiter.grant("REMOTE", 20)
        await until(lambda: self.arbiter.reconciled)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: self.arbiter.started)
        await self.set_power(2000, "REMOTE", remote.token)
        self.arbiter.offer(2000, self.arbiter.manual)
        self.arbiter.stop("lease_revoked", renew_authority=True)
        await until(lambda: self.arbiter.reconciled)
        self.assertNotIn((2, 2000), self.bench.commands)

    async def test_no_send_if_authority_changes_while_connecting(self):
        lease = await self.enable_local()
        pcs = self.arbiter._pcs
        original = pcs.write_multiple
        connecting, proceed = asyncio.Event(), asyncio.Event()

        async def delayed(address, words, allow_send):
            if words[1] == 2:
                connecting.set()
                await proceed.wait()
            await original(address, words, allow_send)

        pcs.write_multiple = delayed
        await self.set_power(10_000, "LOCAL", lease)
        await asyncio.wait_for(connecting.wait(), 2)
        self.arbiter.set_mode(Mode.MAINTENANCE)
        proceed.set()
        await until(lambda: self.arbiter.reconciled)
        self.assertNotIn((2, 10_000), self.bench.commands)

    async def test_di_trip_before_next_cycle_clears_pending(self):
        lease = await self.enable_local()
        previous_cycle = self.core.cycle_count
        await until(lambda: self.core.cycle_count > previous_cycle)
        previous_cycle = self.core.cycle_count
        await self.set_power(10_000, "LOCAL", lease)
        # Inject the event from the DI adapter just after placing a proposal in the queue.
        self.arbiter.offer(10_000, self.arbiter.manual)
        self.core.model.components["di"].update((1,), monotonic())
        self.core.safety_changed.set()
        # Hold the dispatch gate until the event consumer gets CPU.
        self.arbiter.guard_armed = None
        await until(lambda: self.arbiter.fault == "DI_FIRE" and self.arbiter.reconciled)
        self.assertEqual(self.core.cycle_count, previous_cycle)
        self.assertIsNone(self.arbiter.pending)
        self.assertEqual(self.arbiter.last_result["action"], Action.STOP)
        self.assertNotIn((2, 10_000), self.bench.commands)

    async def test_meter_frozen_but_register_replies_continue(self):
        await self.enable_local()
        self.bench.freeze_meter = True
        await until(lambda: self.arbiter.fault == "METER_DATA_INVALID", 2)
        await until(lambda: self.arbiter.reconciled)
        self.assertEqual(self.core.model.image().channels["meter.p_grid"].quality, "STALE")

    async def test_meter_sign_flag_and_nmag(self):
        lease = await self.enable_local()
        await self.set_power(15_000, "LOCAL", lease)
        await until(lambda: self.bench.power == 15_000)
        self.bench.nmag_multiplier = -1
        await until(lambda: self.arbiter.fault == "N_MAG_SIGN")
        self.assertTrue(self.arbiter.nmag)
        await until(lambda: self.arbiter.reconciled)
        self.bench.nmag_multiplier = 1
        self.bench.sign_ok = False
        await until(lambda: self.core.safety.inspect(self.core.model.image()) == Finding("METERSIGN"))
        with self.assertRaises(ValueError):
            self.arbiter.reset_fault()
        self.bench.sign_ok = True
        await until(lambda: self.core.safety.inspect(self.core.model.image()) is None)
        await self.api.dispatch({"action": "reset"}, 1000)
        self.assertIsNone(self.arbiter.fault)
        self.assertFalse(self.arbiter.nmag)

    async def test_nmag_magnitude(self):
        lease = await self.enable_local()
        await self.set_power(15_000, "LOCAL", lease)
        await until(lambda: self.bench.power == 15_000)
        self.bench.nmag_multiplier = 2
        await until(lambda: self.arbiter.fault == "N_MAG_SIZE" and self.arbiter.reconciled)

    async def test_backflow_headroom(self):
        self.bench.load_w = 12_000
        lease = await self.enable_local()
        await self.set_power(50_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == 11_000)

    async def test_lost_write_ack_reconciles_and_stops_without_replay(self):
        lease = await self.enable_local()
        self.bench.drop_next_ack = 2
        await self.set_power(10_000, "LOCAL", lease)
        await until(lambda: self.arbiter.fault == "PCS_COMMAND_UNKNOWN" and self.arbiter.reconciled)
        self.assertEqual(self.bench.commands.count((2, 10_000)), 1)
        self.assertEqual(self.bench.commands[-1], (0, 0))
        await self.store.pending.join()
        with contextlib.closing(sqlite3.connect(Path(self.directory.name) / "audit.db")) as db:
            self.assertTrue(db.execute("SELECT 1 FROM events WHERE kind='pcs_result' AND payload LIKE '%UNKNOWN%'").fetchone())

    async def test_one_lost_keepalive_is_not_a_fault(self):
        lease = await self.enable_local()
        await self.set_power(10_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == 10_000)
        self.bench.drop_next_ack = 3
        await until(lambda: self.arbiter.keepalive_lost == 1)
        await asyncio.sleep(.6)
        self.assertIsNone(self.arbiter.fault)
        self.assertEqual(self.bench.pcs_status, 1)
        self.assertEqual(self.bench.power, 10_000)

    async def test_data_gap_while_idle_blocks_enable_without_latching(self):
        await self.api.dispatch({"action": "mode", "mode": "AUTO"}, 1000)
        await until(lambda: self.arbiter.reconciled)
        self.bench.offline.add(2)
        await until(lambda: self.core.safety.inspect(self.core.model.image()) is not None)
        await asyncio.sleep(.3)
        self.assertIsNone(self.arbiter.fault)
        with self.assertRaisesRegex(ValueError, "BMS_DATA_INVALID"):
            await self.api.dispatch({"action": "enable"}, 1000)
        self.bench.offline.clear()
        await until(lambda: self.core.safety.inspect(self.core.model.image()) is None)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: self.arbiter.started)

    async def test_bms_and_pcs_disconnect(self):
        await self.enable_local()
        self.bench.offline.add(2)
        await until(lambda: self.arbiter.fault == "BMS_DATA_INVALID" and self.arbiter.reconciled)
        self.bench.offline.clear()
        await until(lambda: self.core.safety.inspect(self.core.model.image()) is None)
        await self.api.dispatch({"action": "reset"}, 1000)
        await self.enable_local()
        self.bench.offline.add(1)
        await until(lambda: self.arbiter.fault in ("PCS_DATA_INVALID", "PCS_COMMAND_UNKNOWN"))
        self.assertIsNone(self.arbiter.arm_token)
        self.assertFalse(self.arbiter.reconciled)
        self.bench.offline.clear()
        await until(lambda: self.arbiter.reconciled)

    async def test_fault_persists_and_operator_must_enable_after_restart(self):
        await self.enable_local()
        self.bench.di_flags = 4
        await until(lambda: self.arbiter.fault == "DI_FLOOD" and self.arbiter.reconciled)
        await self.store.pending.join()
        self.bench.di_flags = 0
        await self.close_core()
        await self.start_core()
        self.assertEqual(self.arbiter.fault, "DI_FLOOD")
        self.assertIsNone(self.arbiter.lease)
        self.assertIsNone(self.arbiter.arm_token)
        self.arbiter.set_mode(Mode.AUTO)
        await until(lambda: self.arbiter.reconciled)
        with self.assertRaises(ValueError):
            self.arbiter.enable()
        await self.api.dispatch({"action": "reset"}, 1000)
        self.assertFalse(self.arbiter.started)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: self.arbiter.started)


    async def test_soc_follows_power_in_both_directions(self):
        lease = await self.enable_local()
        before = self.bench.soc_permille()
        await self.set_power(30_000, "LOCAL", lease)
        await until(lambda: self.bench.soc_permille() <= before - 3)
        self.assertIsNone(self.arbiter.decision["clamp_reason"])
        lowest = self.bench.soc_permille()
        await self.set_power(-30_000, "LOCAL", lease)
        await until(lambda: self.bench.soc_permille() >= lowest + 3)

    async def test_low_soc_clamps_discharge_request_and_allows_charge(self):
        self.bench.set_soc(self.limits["min_soc"] - 5)
        await until(lambda: self.core.model.image().value("bms.soc") < self.limits["min_soc"])
        lease = await self.enable_local()
        await self.set_power(20_000, "LOCAL", lease)
        self.assertEqual(self.arbiter.decision["approved_w"], 0)
        self.assertEqual(self.arbiter.decision["clamp_reason"], "SOC_MIN")
        await self.set_power(-10_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == -10_000)
        self.assertIsNone(self.arbiter.fault)

    async def test_envelope_drop_under_running_setpoint_derates_without_fault(self):
        lease = await self.enable_local()
        await self.set_power(30_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == 30_000)
        self.bench.set_soc(self.limits["min_soc"] - 5)
        await until(lambda: self.bench.power == 0 and self.arbiter.last_result.get("g4") == 0)
        self.assertIsNone(self.arbiter.fault)
        self.assertEqual(self.bench.pcs_status, 1)
        self.assertTrue(any(event["kind"] == "derate" and event["clamp_reason"] == "SOC_MIN"
                            for event in self.store.recent))

    async def test_pcs_ignoring_derate_still_faults(self):
        lease = await self.enable_local()
        await self.set_power(30_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == 30_000)
        execute = self.arbiter._execute

        async def no_set_p(action, power=0, proposal=None):
            if action == Action.SET_P:
                return False  # the clamp never reaches the PCS
            return await execute(action, power, proposal)

        self.arbiter._execute = no_set_p
        self.bench.set_soc(self.limits["min_soc"] - 5)
        await until(lambda: self.arbiter.fault is not None)
        self.assertEqual(self.arbiter.fault, "APPLIED_POWER_OUTSIDE_ENVELOPE")
        await until(lambda: self.bench.pcs_status == 0)

    async def test_auto_peak_shaving_ramp_and_reported_status(self):
        self.core.scheduler.config["ramp_w_per_cycle"] = 5_000
        await self.api.dispatch({"action": "mode", "mode": "AUTO"}, 1000)
        await until(lambda: self.arbiter.reconciled)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: (2, 10_000) in self.bench.commands, timeout=5)
        self.assertIn((2, 5_000), self.bench.commands)
        self.assertNotIn((2, 15_000), self.bench.commands[:self.bench.commands.index((2, 10_000))])
        last = self.core.scheduler.last
        self.assertEqual(last["rule"], "peak_shaving")
        # load 80 kW, peak target 10 kW: L4 wants 70 kW, L3 caps it at the 30 kW BMS limit.
        self.assertEqual(self.arbiter.decision["source"], "AUTO")
        status = await self.api.dispatch({"action": "status"}, 1000)
        self.assertEqual(status["strategy"]["rule"], "peak_shaving")
        self.assertIn("config", status)
        frame = json.dumps({"ok": True, **status}, separators=(",", ":"), default=str).encode()
        self.assertLess(len(frame), FRAME_LIMIT)
        events = await self.api.dispatch({"action": "events"}, 1000)
        self.assertTrue(any(event["kind"] == "enable" for event in events["events"]))
        self.assertLess(len(json.dumps({"ok": True, **events}, separators=(",", ":"))), FRAME_LIMIT)

    async def test_tolerated_poll_gap_holds_but_silence_still_faults(self):
        self.core.tolerate_poll_errors = True
        lease = await self.enable_local()
        await self.set_power(10_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == 10_000)
        errors = self.core.poll_errors["bms"]
        self.bench.offline = {2}
        await until(lambda: self.core.poll_errors["bms"] > errors)
        self.bench.offline = set()
        await asyncio.sleep(.6)
        self.assertIsNone(self.arbiter.fault)
        self.assertTrue(self.arbiter.started)
        self.bench.offline = {2}
        await until(lambda: self.arbiter.fault is not None, timeout=3)
        self.assertEqual(self.arbiter.fault, "BMS_DATA_INVALID")
        self.bench.offline = set()

    async def test_tolerance_never_hides_invalid_content(self):
        self.core.tolerate_poll_errors = True
        await self.enable_local()
        self.bench.bms_flags = 8
        await until(lambda: self.arbiter.fault is not None)
        self.assertEqual(self.arbiter.fault, "BMS_DATA_INVALID")

    async def test_runtime_schedule_drives_auto_and_is_locked_while_enabled(self):
        bad = ({"action": "schedule", "windows": [[60, 120, 1000], [100, 200, 1000]]},
               {"action": "schedule", "windows": [[60, 30, 1000]]},
               {"action": "schedule", "windows": [[0, 60, 1.5]]})
        for request in bad:
            with self.assertRaises(ValueError):
                await self.api.dispatch(request, 1000)
        await self.api.dispatch({"action": "schedule", "windows": [[0, 1440, -7000]]}, 1000)
        status = await self.api.dispatch({"action": "status"}, 1000)
        self.assertEqual(status["strategy"]["schedule_source"], "runtime")
        self.assertEqual((await self.api.dispatch({"action": "events"}, 1000))["schedule"],
                         [{"start_minute": 0, "end_minute": 1440, "power_w": -7000}])
        await self.api.dispatch({"action": "mode", "mode": "AUTO"}, 1000)
        await until(lambda: self.arbiter.reconciled)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: self.arbiter.last_result.get("g4") == -7000, timeout=5)
        self.assertEqual(self.core.scheduler.last["rule"], "schedule")
        with self.assertRaisesRegex(ValueError, "non-enabled"):
            await self.api.dispatch({"action": "schedule", "windows": []}, 1000)

    async def test_cabinet_overtemperature_trips_through_safety(self):
        """M5: the supervised cabinet air sensor (profile component hvac) trips L3 at cabinet_temp_trip_c."""
        from time import monotonic as now
        from zoe_ems.core.model import Component
        await until(lambda: self.core.safety.inspect(self.core.model.image()) is None)
        hvac = Component("hvac", 6)
        self.core.model.components["hvac"] = hvac
        trip = int(self.core.limits["cabinet_temp_trip_c"] * 10)
        hvac.update((trip - 10, 500, 1, 1), now())
        self.assertIsNone(self.core.safety.inspect(self.core.model.image()))
        hvac.update((trip, 500, 1, 1), now())
        self.assertEqual(self.core.safety.inspect(self.core.model.image()), Finding("CABINET_TEMPERATURE"))
        hvac.mark_bad()  # lost hvac data alone never trips (supervised, not critical)
        self.assertIsNone(self.core.safety.inspect(self.core.model.image()))

    async def test_holder_renews_lease_without_stop_but_new_grant_hands_over(self):
        lease = await self.enable_local()
        await self.set_power(10_000, "LOCAL", lease)
        await until(lambda: self.arbiter.last_result.get("g4") == 10_000)
        generation = self.arbiter.generation
        renewed = await self.api.dispatch({"action": "grant", "source": "LOCAL", "seconds": 600, "lease": lease}, 1000)
        self.assertTrue(renewed["renewed"])
        self.assertEqual(renewed["lease"], lease)
        self.assertEqual(self.arbiter.generation, generation)
        self.assertIsNotNone(self.arbiter.arm_token)
        self.assertEqual(self.bench.pcs_status, 1)
        with self.assertRaisesRegex(ValueError, "no longer valid"):  # stale token never hands over
            await self.api.dispatch({"action": "grant", "source": "LOCAL", "seconds": 600, "lease": "forged"}, 1000)
        self.assertIsNotNone(self.arbiter.arm_token)
        other = await self.api.dispatch({"action": "grant", "source": "LOCAL", "seconds": 600, "lease": None}, 1000)
        self.assertFalse(other["renewed"])
        self.assertIsNone(self.arbiter.arm_token)
        await until(lambda: self.bench.pcs_status == 0)

    async def test_resent_setpoint_extends_ttl_without_new_audit_row(self):
        lease = await self.enable_local()
        await self.set_power(10_000, "LOCAL", lease)
        first = self.arbiter.manual
        await asyncio.sleep(.2)
        await self.set_power(10_000, "LOCAL", lease)
        self.assertEqual(self.arbiter.manual.request_id, first.request_id)
        self.assertGreater(self.arbiter.manual.expires, first.expires)
        self.assertEqual(sum(event["kind"] == "manual_request" for event in self.store.recent), 1)
        await self.set_power(5_000, "LOCAL", lease)
        self.assertEqual(sum(event["kind"] == "manual_request" for event in self.store.recent), 2)

    async def test_soft_soc_taper_derates_before_hard_limit(self):
        self.bench.set_soc(self.limits["min_soc"] + 1)
        await until(lambda: abs(self.core.model.image().value("bms.soc") - self.limits["min_soc"] - 1) < .2)
        lease = await self.enable_local()
        await self.set_power(30_000, "LOCAL", lease)
        # taper 3 %: 1 % above min -> (1 - .5) / 2.5 = 20 % of 30 kW.
        await until(lambda: self.core.scheduler.last["rule"] == "manual+soc_taper")
        self.assertLessEqual(self.core.scheduler.last["proposed_w"], 6_000)
        await until(lambda: 0 < self.bench.power <= 6_000)
        self.assertIsNone(self.arbiter.fault)

    def test_peak_shaving_recharges_below_band_only(self):
        scheduler = Scheduler({"timezone": "UTC", "peak_target_w": 60_000, "ramp_w_per_cycle": 1, "schedule": [],
                               "recharge": True, "recharge_band_w": 5_000, "recharge_max_w": 10_000})
        self.assertEqual(scheduler._peak(80_000), 20_000)
        self.assertEqual(scheduler._peak(57_000), 0)
        self.assertEqual(scheduler._peak(52_000), -3_000)
        self.assertEqual(scheduler._peak(10_000), -10_000)
        scheduler.config["recharge"] = False
        self.assertEqual(scheduler._peak(10_000), 0)

    async def test_unsynced_clock_skips_schedule_but_keeps_peak_shaving(self):
        self.core.scheduler.config["schedule"] = [{"start_minute": 0, "end_minute": 1440, "power_w": -5_000}]
        self.core.scheduler.clock_ok = False
        self.core.health.sample = lambda: {**Health.sample(self.core.health), "clock_synced": False}
        await self.api.dispatch({"action": "mode", "mode": "AUTO"}, 1000)
        await until(lambda: self.arbiter.reconciled)
        await self.api.dispatch({"action": "enable"}, 1000)
        await until(lambda: self.core.scheduler.last["rule"] == "peak_shaving+clock_unsynced", timeout=5)
        self.assertGreater(self.core.scheduler.last["target_w"], 0)

    async def test_clamp_reason_names_binding_limit(self):
        image = self.core.model.image()
        safety = self.core.safety
        self.assertEqual(safety.clamp(image, 50_000)[2], "BMS_DISCHARGE_LIMIT")
        self.assertEqual(safety.clamp(image, -50_000)[2], "BMS_CHARGE_LIMIT")
        self.assertEqual(safety.clamp(image, 10_000), (10_000, None, None))
        self.assertEqual(safety.validate(image, 50_000), (30_000, None))


    async def test_enable_refused_while_config_apply_pending(self):
        from zoe_ems.core.configapi import ConfigApi
        configapi = ConfigApi.__new__(ConfigApi)
        configapi.apply_pending = 3
        self.api.configapi = configapi
        await self.api.dispatch({"action": "mode", "mode": "AUTO"}, 1000)
        await until(lambda: self.arbiter.reconciled)
        with self.assertRaisesRegex(ValueError, "config apply pending"):
            await self.api.dispatch({"action": "enable"}, 1000)


class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_replay_duplicate_after_audit_commit_before_outbox_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            store = Store(path)
            self.assertEqual(await store.open(), {})
            await store.close(None)
            event = ("event-1", 10, "fault", "{}")
            with contextlib.closing(sqlite3.connect(path / "state.db")) as state, state:
                state.execute("INSERT INTO recovery VALUES (1,?)", ('{"fault":"DI_FLOOD"}',))
                state.execute("INSERT INTO outbox(event_id,utc,kind,payload) VALUES (?,?,?,?)", event)
            with contextlib.closing(sqlite3.connect(path / "audit.db")) as audit, audit:
                audit.execute("INSERT INTO events VALUES (?,?,?,?)", event)
            restored = Store(path)
            self.assertEqual((await restored.open())["fault"], "DI_FLOOD")
            await restored.close(None)
            for name, sql, expected in (("state", "SELECT count(*) FROM outbox", 0),
                                        ("audit", "SELECT count(*) FROM events", 1)):
                with contextlib.closing(sqlite3.connect(path / f"{name}.db")) as db:
                    self.assertEqual(db.execute(sql).fetchone()[0], expected)


class RetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_routine_rows_expire_first_and_protection_events_stay(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            await store.open()
            loop = asyncio.get_running_loop()
            old = time.time() - 10 * 86400
            rows = [*[(f"r{i}", old, "pcs_result", "{}") for i in range(5)],
                    ("f", old, "fault", "{}"), ("n", time.time(), "pcs_result", "{}"),
                    *[(f"c{i}", time.time() - 100 + i, "pcs_result", "{}") for i in range(4)]]

            def insert():
                with store.audit:
                    store.audit.executemany("INSERT INTO events VALUES (?,?,?,?)", rows)

            await loop.run_in_executor(store.executor, insert)
            info = await store.maintain({"routine_days": 3, "keep_days": 90, "max_rows": 4})
            kinds = await loop.run_in_executor(
                store.executor, lambda: sorted(row[0] for row in store.audit.execute("SELECT event_id FROM events")))
            self.assertEqual(info["audit_removed"], 7)
            self.assertIn("f", kinds)
            self.assertIn("n", kinds)
            self.assertEqual(len(kinds), 4)
            await store.close(None)


class L1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_read_traffic_does_not_feed_pcs_timeout(self):
        bench = Bench()
        bench.l1_timeout = .12
        with ModbusServer(("127.0.0.1", 0), bench) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            thread.start()
            tcp = Tcp(Endpoint("127.0.0.1", server.server_address[1], 1), .25)
            try:
                await tcp.write_multiple(32, (1, 1, 0, 0))
                self.assertEqual((await tcp.read(0, 12))[0], 1)
                for _ in range(8):
                    await asyncio.sleep(.025)
                    reply = await tcp.read(0, 12)
                self.assertEqual(reply[0], 0)
                self.assertEqual(tcp.connects, 1)
            finally:
                tcp.close()
                await asyncio.to_thread(server.shutdown)
                thread.join()


class StopProbe:
    def __init__(self):
        self.changes = []

    def set_stop(self, active: bool):
        self.changes.append(active)


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_writer_stalls_while_ipc_lives_and_old_enable_cannot_rearm(self):
        output = StopProbe()
        progress = {"cycle": .4, "safety": .4, "writer": .12}
        guard = Guard(output, progress, .3, None)
        server = await asyncio.start_server(guard.handle, "127.0.0.1", 0)
        async with server:
            reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname()[:2])
            frozen = monotonic()
            try:
                for seq in range(1, 8):
                    now = monotonic()
                    await send(writer, {"run": "run", "seq": seq, "arm": "first",
                                        "progress": {"cycle": now, "safety": now, "writer": frozen}}, .2)
                    reply = await receive(reader, .3)
                    if seq == 1:
                        self.assertEqual(reply["armed"], "first")
                    await asyncio.sleep(.03)
                self.assertTrue(reply["denied"])
                self.assertEqual(output.changes, [True, False, True])
                now = monotonic()
                await send(writer, {"run": "run", "seq": 8, "arm": "first",
                                    "progress": dict.fromkeys(progress, now)}, .2)
                self.assertTrue((await receive(reader, .3))["denied"])
                now = monotonic()
                await send(writer, {"run": "run", "seq": 9, "arm": "second",
                                    "progress": dict.fromkeys(progress, now)}, .2)
                self.assertEqual((await receive(reader, .3))["armed"], "second")
            finally:
                writer.close()
                await writer.wait_closed()
            await until(lambda: output.changes[-1] is True)


@unittest.skipUnless(os.name == "posix", "Linux PTY required")
class RtuTests(unittest.IsolatedAsyncioTestCase):
    async def test_rtu_adapter_on_real_pty(self):
        import pty
        import tty

        master, slave = pty.openpty()
        tty.setraw(slave)
        stop = threading.Event()
        thread = threading.Thread(target=rtu_loop, args=(master, Bench(), stop))
        thread.start()
        adapter = Rtu(os.ttyname(slave), 9600, 1, .25, parity="N")
        try:
            initial = await adapter.read(0, 4)
            following = await adapter.read(0, 4)
            self.assertEqual(following[2], (initial[2] + 1) & 65535)
        finally:
            await asyncio.to_thread(adapter.close)
            stop.set()
            await asyncio.to_thread(thread.join)
            os.close(master)
            os.close(slave)


class ConfigTests(unittest.IsolatedAsyncioTestCase):
    """M1: configver + configapi (four eyes, protection lock, apply, rollback)."""

    async def asyncSetUp(self):
        import shutil
        from zoe_ems.core.configapi import ConfigApi
        from zoe_ems.core.configver import ConfigVer
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.etc, self.data = root / "etc", root / "data"
        self.etc.mkdir()
        self.data.mkdir()
        for name in ("site", "safety"):
            shutil.copy(Path("config") / f"{name}.yaml", self.etc / f"{name}.yaml")
        self.idle = True
        self.audits: list[tuple[str, dict]] = []
        self.configver = ConfigVer(self.data, self.etc)
        self.boot = self.configver.open()
        self.api = ConfigApi(self.configver, lambda kind, **d: self.audits.append((kind, d)), lambda: self.idle)

    async def asyncTearDown(self):
        self.configver.close()
        self.temp.cleanup()

    async def call(self, action, uid=1000, **request):
        return await self.api.handle(action, request, uid)

    async def users(self):
        await self.call("user_add", uid=0, user="root-admin", role="admin", password="admin-pass")
        admin = (await self.call("login", user="root-admin", password="admin-pass"))["token"]
        for name, role in (("alice", "engineer"), ("bob", "engineer"), ("olga", "operator")):
            await self.call("user_add", token=admin, user=name, role=role, password=name + "-pass")
        tokens = {name: (await self.call("login", user=name, password=name + "-pass"))["token"]
                  for name in ("alice", "bob", "olga")}
        return admin, tokens

    async def test_web_token_roles_for_control_actions(self):
        """M2: a request carrying a token is authorized by role; without a token the socket is the authority."""
        from zoe_ems.core.local import LocalApi
        admin, t = await self.users()
        await self.call("user_add", token=admin, user="vera", role="viewer", password="vera-pass")
        vera = (await self.call("login", user="vera", password="vera-pass"))["token"]
        local = LocalApi(None, lambda: {"mode": "MAINTENANCE"}, configapi=self.api)
        self.assertEqual(await local.dispatch({"action": "status"}, 1000), {"mode": "MAINTENANCE"})
        self.assertEqual(await local.dispatch({"action": "status", "token": vera}, 1000), {"mode": "MAINTENANCE"})
        with self.assertRaisesRegex(ValueError, "login required"):
            await local.dispatch({"action": "status", "token": "f" * 32}, 1000)
        with self.assertRaisesRegex(ValueError, "role operator or higher required"):
            await local.dispatch({"action": "mode", "mode": "AUTO", "token": vera}, 1000)
        with self.assertRaisesRegex(ValueError, "login required"):
            await local.dispatch({"action": "enable", "token": None}, 1000)

    async def test_adopt_running_files_only_by_root(self):
        text = (self.etc / "site.yaml").read_text(encoding="utf-8")
        (self.etc / "site.yaml").write_text(text + "\n# hand edit\n", encoding="utf-8")
        self.configver.close()
        self.configver.open()
        self.assertIsNone(self.configver.applied)  # unmanaged
        with self.assertRaisesRegex(ValueError, "reserved for root"):
            await self.call("config_adopt", uid=1000, note="x")
        result = await self.call("config_adopt", uid=0, note="bench deploy")
        self.assertEqual(self.configver.applied, result["version"])
        self.assertIn(("config_adopted", result), self.audits)

    async def test_first_boot_imports_running_files_as_version_1(self):
        self.assertEqual(self.boot[0][0], "config_imported")
        self.assertEqual(self.configver.applied, 1)

    async def test_bootstrap_only_by_root_and_first_user_is_admin(self):
        with self.assertRaisesRegex(ValueError, "login required"):
            await self.call("user_add", uid=1000, user="eve", role="admin", password="12345678")
        with self.assertRaisesRegex(ValueError, "first user must be an admin"):
            await self.call("user_add", uid=0, user="eve", role="viewer", password="12345678")

    async def test_four_eyes_protection_lock_and_apply(self):
        admin, t = await self.users()
        with self.assertRaisesRegex(ValueError, "engineer or higher"):
            await self.call("config_draft", token=t["olga"], changes=[["site", "strategy.peak_target_w", 5000]], note="x")
        draft = await self.call("config_draft", token=t["alice"], note="lower peak",
                                changes=[["site", "strategy.peak_target_w", 5000]])
        self.assertEqual(draft["changes"], [["site", "strategy.peak_target_w", 10000, 5000]])
        with self.assertRaisesRegex(ValueError, "four-eyes"):
            await self.call("config_approve", token=t["alice"], version=draft["version"])
        with self.assertRaisesRegex(ValueError, "only approved"):
            await self.call("config_apply", token=t["bob"], version=draft["version"])
        await self.call("config_approve", token=t["bob"], version=draft["version"])
        self.idle = False
        with self.assertRaisesRegex(ValueError, "PCS is stopped"):
            await self.call("config_apply", token=t["bob"], version=draft["version"])
        self.idle = True
        await self.call("config_apply", token=t["alice"], version=draft["version"])
        self.assertEqual(self.api.apply_pending, draft["version"])
        request = json.loads((self.data / "config-apply" / "request.json").read_text())
        self.assertEqual(request["version"], draft["version"])
        # What zoe-ems-config-apply does as root, then Core boots and recognises the version.
        for name in ("site", "safety"):
            (self.etc / f"{name}.yaml").write_text((self.data / "config-apply" / f"{name}.yaml").read_text())
        self.configver.close()
        self.configver = type(self.configver)(self.data, self.etc)
        events = self.configver.open()
        self.assertEqual(events, [("config_applied", events[0][1])])
        self.assertEqual(self.configver.applied, draft["version"])
        self.assertEqual(load(self.etc)[0]["strategy"]["peak_target_w"], 5000)
        kinds = [kind for kind, _ in self.audits]
        for kind in ("user_added", "login", "config_draft", "config_approved", "config_apply_requested"):
            self.assertIn(kind, kinds)

    async def test_safety_change_needs_admin_and_unknown_keys_are_refused(self):
        admin, t = await self.users()
        with self.assertRaisesRegex(ValueError, "not a known setting"):
            await self.call("config_draft", token=t["alice"], note="typo", changes=[["safety", "max_socc", 95]])
        with self.assertRaisesRegex(ValueError, "max_soc must be in"):
            await self.call("config_draft", token=t["alice"], note="bad", changes=[["safety", "max_soc", 150]])
        draft = await self.call("config_draft", token=t["alice"], note="soc 85",
                                changes=[["safety", "max_soc", 85]])
        self.assertTrue(draft["safety_changed"])
        with self.assertRaisesRegex(ValueError, "protection lock"):
            await self.call("config_approve", token=t["bob"], version=draft["version"])
        await self.call("config_approve", token=admin, version=draft["version"])

    async def test_rollback_is_a_draft_and_wrong_passwords_lock_out(self):
        admin, t = await self.users()
        with self.assertRaisesRegex(ValueError, "has run before"):
            draft = await self.call("config_draft", token=t["alice"], note="a",
                                    changes=[["site", "strategy.ramp_w_per_cycle", 1000]])
            await self.call("config_rollback", token=t["alice"], version=draft["version"])
        for _ in range(5):
            with self.assertRaisesRegex(ValueError, "invalid user or password"):
                await self.call("login", user="bob", password="wrong-pass")
        with self.assertRaisesRegex(ValueError, "too many failed"):
            await self.call("login", user="bob", password="bob-pass")
        with self.assertRaisesRegex(ValueError, "only an admin"):
            await self.call("user_password", token=t["alice"], user="olga", password="new-pass-1")
        await self.call("user_password", token=t["alice"], user="alice", password="new-pass-1")
        with self.assertRaisesRegex(ValueError, "login required"):
            await self.call("whoami", token=t["alice"])
        await self.call("login", user="alice", password="new-pass-1")



@unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "config apply installs files as root")
class ConfigApplyTests(ConfigTests):
    async def test_root_apply_checks_hash_and_installs(self):
        from zoe_ems.config_apply import apply
        admin, t = await self.users()
        draft = await self.call("config_draft", token=t["alice"], note="ramp", changes=[["site", "strategy.ramp_w_per_cycle", 2000]])
        await self.call("config_approve", token=t["bob"], version=draft["version"])
        await self.call("config_apply", token=t["bob"], version=draft["version"])
        staging = self.data / "config-apply"
        original = (staging / "site.yaml").read_text()
        (staging / "site.yaml").write_text(original + "# tampered\n")
        with self.assertRaisesRegex(ValueError, "does not match"):
            apply(staging, self.etc, restart=False)
        (staging / "site.yaml").write_text(original)
        apply(staging, self.etc, restart=False)
        self.assertEqual(load(self.etc)[0]["strategy"]["ramp_w_per_cycle"], 2000)
        self.assertTrue((self.etc / "site.yaml.prev").exists())
        self.assertFalse((staging / "request.json").exists())
