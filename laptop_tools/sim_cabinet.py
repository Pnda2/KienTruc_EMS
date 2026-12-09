"""Tủ giả lập cho chế độ DEMO (không cần Pi, không cần ESP).

Mô phỏng gọn những gì Core + ESP làm, đủ để tập thao tác trên 4 giao diện:
  - chế độ, lease, Enable, SET_P có TTL, FAULT chốt + Reset, STOP;
  - Safety: DI (cháy/khí/ngập/MCCB), BMS trip / cấm sạc-xả, giới hạn 30 kW, SOC 15–90 %, nhiệt tủ ≥ 50 °C;
  - AUTO: cắt đỉnh (tải > 60 kW) hoặc theo lịch;
  - điều hòa / hút ẩm tự động, lỗi HVAC;
  - SOC tích phân theo công suất, nhiệt tủ và độ ẩm trôi dần như ESP.
KHÔNG phải Core thật: chỉ để làm quen giao diện. Kết quả an toàn thật phải thử trên Pi.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import tarfile
import time
from pathlib import Path

USERS = {  # user: (role, password) — giống tài khoản thử trên bench
    "admin": ("admin", "admin-pass"), "alice": ("engineer", "alice-pass"),
    "bob": ("engineer", "bob-pass"), "olga": ("operator", "olga-pass"), "victor": ("viewer", "victor-pass"),
}
ROLES = {"viewer": 0, "operator": 1, "engineer": 2, "admin": 3}
CONTROL_ROLES = {"mode": "operator", "grant": "operator", "revoke": "operator", "set": "operator",
                 "schedule": "operator", "reset": "operator", "enable": "operator"}
REMOTE_ACTIONS = {"status", "events", "stop", "grant", "set", "revoke"}
LIMIT_W = 30_000
PEAK_TARGET_W = 60_000
MIN_SOC, MAX_SOC = 15.0, 90.0
CAB_TRIP_C = 50.0
DI = ("fire", "gas", "flood", "mccb")


class Lease:
    def __init__(self, source: str, seconds: float, origin: str):
        self.token = secrets.token_hex(16)
        self.source, self.origin = source, origin
        self.expires = time.monotonic() + seconds

    @property
    def id(self) -> str:
        return hashlib.sha256(self.token.encode()).hexdigest()[:8]


class Cabinet:
    def __init__(self):
        self.lock = threading.RLock()
        self.sessions: dict[str, tuple[str, str]] = {}
        self.disabled: set[str] = set()
        # Core
        self.mode, self.enabled, self.fault = "MAINTENANCE", False, None
        self.lease: Lease | None = None
        self.setpoint_w, self.setpoint_until, self.setpoint_source = 0, 0.0, None
        self.decision: dict = {}
        self.last_result: dict = {"action": "STOP", "requested_w": None, "sent_w": 0, "ack": True, "result": "CONFIRMED"}
        self.schedule: list[dict] = []
        self.events: list[dict] = []
        self.alarms: dict[str, dict] = {}
        # ESP / thiết bị
        self.p_ac = 0
        self.soc, self.capacity_wh = 55.0, 10_000.0
        self.di, self.bms, self.heat, self.amb_hum, self.hvac_fault, self.load_w = 0, 3, 0, 65.0, 0, 80_000
        self.cab_temp, self.humidity, self.cooling, self.dehum = 25.0, 65.0, False, False
        self.cycles = 0
        # cập nhật A/B giả lập (tab Cập nhật)
        self.upload_dir: Path | None = None
        self.slots = {"a": "1.20261201.090000", "b": None}
        self.active_slot = "a"
        self.update_pending: dict | None = None
        self.update_result: dict | None = None
        self.update_history: list[dict] = [{"utc": time.time() - 86400 * 6, "event": "installed",
                                            "version": "1.20261201.090000", "slot": "a", "key_id": "0f030791184661c2"}]
        self.audit("operator", action="demo_start")
        threading.Thread(target=self._run, daemon=True).start()

    # -- tiện ích ----------------------------------------------------------------------------------
    def audit(self, kind: str, **fields) -> None:
        self.events.insert(0, {"utc": time.time(), "kind": kind, **fields})
        del self.events[300:]

    def _stop(self, reason: str) -> None:
        if self.setpoint_w or self.p_ac:
            self.audit("stop_requested", reason=reason)
            self.last_result = {"action": "STOP", "requested_w": None, "sent_w": 0, "ack": True, "g2": 0, "g4": 0,
                                "actual_w": 0, "pcs_status": 0, "result": "CONFIRMED"}
            self.audit("pcs_result", **self.last_result)
        self.setpoint_w, self.setpoint_source, self.p_ac = 0, None, 0

    def _trip(self, reason: str) -> None:
        if self.fault is None:
            self.fault = reason
            self.audit("fault", reason=reason)
            self.audit("alarm_raised", code="FAULT", level="critical", detail=reason)
        self.enabled = False
        self._stop("fault")

    def _cause(self) -> str | None:
        for bit, name in enumerate(DI):
            if self.di >> bit & 1:
                return "DI_" + name.upper()
        if self.bms & 4:
            return "BMS_TRIP"
        if self.cab_temp >= CAB_TRIP_C:
            return "CABINET_TEMPERATURE"
        return None

    def _alarm(self, code: str, active: bool, level: str = "warn", detail: str = "") -> None:
        if active and code not in self.alarms:
            self.alarms[code] = {"code": code, "level": level, "detail": detail, "since": time.time()}
            self.audit("alarm_raised", code=code, level=level, detail=detail)
        elif not active and code in self.alarms:
            del self.alarms[code]
            self.audit("alarm_cleared", code=code, level=level)
        elif active:
            self.alarms[code]["detail"] = detail

    # -- vòng mô phỏng 5 Hz ------------------------------------------------------------------------
    def _run(self) -> None:
        last = time.monotonic()
        while True:
            time.sleep(.2)
            now = time.monotonic()
            dt, last = now - last, now
            with self.lock:
                self._tick(now, dt)

    def _tick(self, now: float, dt: float) -> None:
        self.cycles += 1
        # môi trường
        target_t = 25 + abs(self.p_ac) / 2000 + self.heat - (12 if self.cooling else 0)
        self.cab_temp += (target_t - self.cab_temp) * dt / 6
        target_h = 45.0 if self.dehum else self.amb_hum
        self.humidity += (target_h - self.humidity) * dt / 12
        if self.hvac_fault:
            self.cooling = self.dehum = False
        else:
            cooling = self.cab_temp >= 32 or (self.cooling and self.cab_temp > 28)
            dehum = self.humidity >= 70 or (self.dehum and self.humidity > 60)
            if (cooling, dehum) != (self.cooling, self.dehum):
                self.audit("hvac_command", cooling=cooling, dehum=dehum)
            self.cooling, self.dehum = cooling, dehum
        self._alarm("HVAC_FAULT", bool(self.hvac_fault), "warn", "Máy lạnh / hút ẩm báo lỗi")
        self._alarm("CABINET_TEMP_HIGH", 40 <= self.cab_temp < CAB_TRIP_C, "warn", f"{self.cab_temp:.1f} °C")
        self._alarm("SOC_LOW", self.soc < MIN_SOC + 3, "info", f"SOC {self.soc:.1f}%")
        # lease, TTL
        if self.lease and now >= self.lease.expires:
            self.audit("lease_expired", source=self.lease.source)
            self.lease, self.enabled = None, False if self.mode != "AUTO" else self.enabled
            self._stop("lease_expired")
        if self.setpoint_source and now >= self.setpoint_until:
            self.audit("stop_requested", reason="ttl_expired")
            self.setpoint_w, self.setpoint_source = 0, None
        # Safety L3
        cause = self._cause()
        if cause:
            self._trip(cause)
        # Strategy L4
        if self.fault or not self.enabled or self.mode == "MAINTENANCE":
            requested, source, rule = 0, None, "idle"
        elif self.mode == "AUTO":
            minute = time.localtime().tm_hour * 60 + time.localtime().tm_min
            window = next((w for w in self.schedule if w["start_minute"] <= minute < w["end_minute"]), None)
            if window:
                requested, source, rule = window["power_w"], "AUTO", "schedule"
            else:
                requested, source, rule = max(0, self.load_w - PEAK_TARGET_W), "AUTO", "peak_shaving"
        else:
            requested, source, rule = self.setpoint_w, self.setpoint_source, "manual" if self.setpoint_source else "idle"
        self.rule = rule
        approved, reason = self._clamp(requested)
        if source:
            self.decision = {"source": source, "requested_w": requested, "approved_w": approved, "clamp_reason": reason}
        target = approved if (self.enabled and not self.fault) else 0
        step = 10_000 * dt * 5  # ramp 10 kW/chu kỳ
        new = self.p_ac + max(-step, min(step, target - self.p_ac))
        new = int(round(new))
        if new != self.p_ac and new == target:
            self.last_result = {"action": "SET_P", "requested_w": requested, "sent_w": target, "ack": True, "g2": target,
                                "g4": target, "actual_w": target, "pcs_status": int(target != 0),
                                "actual_matches_setpoint": True, "result": "CONFIRMED"}
            self.audit("pcs_result", **self.last_result)
        self.p_ac = new
        self.soc = min(100.0, max(0.0, self.soc - self.p_ac * dt / 3600 / self.capacity_wh * 100))

    def _clamp(self, w: int) -> tuple[int, str | None]:
        if w > 0:
            if not self.bms & 2:
                return 0, "bms_discharge_forbidden"
            if self.soc <= MIN_SOC:
                return 0, "soc_min"
            if self.soc < MIN_SOC + 3:
                lim = int(LIMIT_W * (self.soc - MIN_SOC - .5) / 2.5)
                if w > lim:
                    return max(0, lim), "soc_taper"
        elif w < 0:
            if not self.bms & 1:
                return 0, "bms_charge_forbidden"
            if self.soc >= MAX_SOC:
                return 0, "soc_max"
            if self.soc > MAX_SOC - 3:
                lim = int(LIMIT_W * (MAX_SOC - .5 - self.soc) / 2.5)
                if -w > lim:
                    return -max(0, lim), "soc_taper"
        if abs(w) > LIMIT_W:
            return LIMIT_W if w > 0 else -LIMIT_W, "bms_limit"
        return w, None

    # -- API kiểu LocalApi ---------------------------------------------------------------------
    def request(self, req: dict, origin: str | None = None) -> dict:
        with self.lock:
            try:
                return {"ok": True, **(self._handle(dict(req), origin) or {})}
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}

    def _who(self, req: dict, action: str) -> str:
        token = req.get("token")
        if token not in self.sessions:
            raise ValueError("login required")
        user, role = self.sessions[token]
        need = CONTROL_ROLES.get(action, "viewer")
        if ROLES[role] < ROLES[need]:
            raise ValueError(f"role {need} or higher required")
        return user

    def _handle(self, req: dict, origin: str | None) -> dict | None:
        action = req.pop("action", None)
        if origin:
            if action not in REMOTE_ACTIONS:
                raise ValueError("action not allowed for remote origin")
            who = {"origin": origin}
            if action in ("grant", "set"):
                req["source"] = "REMOTE"
        elif action == "login":
            user, password = req.get("user"), req.get("password")
            if user not in USERS or USERS[user][1] != password or user in self.disabled:
                raise ValueError("invalid user or password")
            token = secrets.token_hex(16)
            self.sessions[token] = (user, USERS[user][0])
            self.audit("login", user=user)
            return {"token": token, "user": user, "role": USERS[user][0], "expires_s": 28800}
        elif action == "stop":
            who = {}
        else:
            who = {"user": self._who(req, action)}
        if action == "status":
            return self.status()
        if action == "events":
            if origin:  # broker giả không giới hạn khung
                return {"events": self.events[:200], "schedule": self.schedule}
            out, size = [], 200 + len(json.dumps(self.schedule))
            for event in self.events:  # LocalApi: một khung tối đa 4 KB, như Core thật
                size += len(json.dumps(event, default=str)) + 2
                if size > 3800:
                    break
                out.append(event)
            return {"events": out, "schedule": self.schedule}
        if action == "whoami":
            user, role = self.sessions[req["token"]]
            return {"user": user, "role": role}
        if action == "logout":
            self.sessions.pop(req["token"], None)
            return {}
        if action == "stop":
            self.enabled = False
            self.audit("operator", action="stop", **who)
            self._stop("operator_stop")
            return {}
        if action == "mode":
            mode = req.get("mode")
            if mode not in ("AUTO", "LOCAL", "REMOTE", "MAINTENANCE"):
                raise ValueError("invalid mode")
            self._stop("mode_changed")
            self.mode, self.enabled, self.lease = mode, False, None
            self.audit("mode", mode=mode)
            self.audit("operator", action="mode", **who)
            return {}
        if action == "grant":
            source = req.get("source")
            if source not in ("LOCAL", "REMOTE") or source != self.mode:
                raise ValueError("source forbidden in current mode")
            seconds = float(req.get("seconds") or 0)
            if not 1 <= seconds <= 3600:
                raise ValueError("seconds 1..3600")
            renew = req.get("lease")
            self.audit("operator", action="grant", **who)
            if renew:
                if not self.lease or self.lease.token != renew:
                    raise ValueError("lease to renew is no longer valid")
                self.lease.expires = time.monotonic() + seconds
                self.audit("lease_renewed", source=source, seconds=seconds)
                return {"lease": renew, "expires_monotonic": self.lease.expires, "renewed": True}
            self._stop("lease_handover")
            self.lease = Lease(source, seconds, origin or "local")
            self.audit("lease_granted", source=source, seconds=seconds)
            return {"lease": self.lease.token, "expires_monotonic": self.lease.expires, "renewed": False}
        if action == "revoke":
            if origin and (not self.lease or self.lease.source != "REMOTE"):
                raise ValueError("remote origin can only revoke a REMOTE lease")
            self.audit("operator", action="revoke", **who)
            self.lease = None
            self.enabled = False if self.mode != "AUTO" else self.enabled
            self._stop("lease_revoked")
            return {}
        if action == "enable":
            if self.fault or self.mode == "MAINTENANCE":
                raise ValueError("clear FAULT, choose operating mode and check guard")
            if self.mode in ("LOCAL", "REMOTE") and not self.lease:
                raise ValueError("active lease required")
            self.enabled = True
            self.audit("enable_requested", **who)
            return {}
        if action == "reset":
            if self._cause():
                raise ValueError("fault cause still present: " + self._cause())
            if self.fault:
                self.fault = None
                self.audit("fault_reset")
                self.audit("alarm_cleared", code="FAULT", level="critical")
            return {}
        if action == "set":
            source, power, ttl = req.get("source"), req.get("power_w"), float(req.get("ttl") or 0)
            if (type(power) is not int or not self.lease or self.lease.token != req.get("lease")
                    or self.lease.source != source or not self.enabled or not 0 < ttl <= 60):
                self.audit("manual_rejected", source=source, requested_w=power)
                raise ValueError("command locked, invalid, or lease denied")
            if power != self.setpoint_w:
                self.audit("manual_request", source=source, requested_w=power, ttl=ttl)
            self.setpoint_w, self.setpoint_source = power, source
            self.setpoint_until = time.monotonic() + ttl
            return {}
        if action == "schedule":
            windows = []
            for start, end, power in req.get("windows") or []:
                if not (0 <= start < end <= 1440 and abs(power) <= LIMIT_W):
                    raise ValueError("invalid schedule window")
                windows.append({"start_minute": start, "end_minute": end, "power_w": power})
            self.schedule = windows
            self.audit("schedule_changed", windows=len(windows), **who)
            return {}
        if action == "update_status":
            return {"active": self.active_slot, "slots": dict(self.slots), "trusted_keys": ["0f030791184661c2 (demo)"],
                    "pending": self.update_pending, "result": self.update_result, "history": self.update_history[-8:],
                    "idle": not self.enabled and self.p_ac == 0, "max_bytes": 32 * 1024 * 1024}
        if action in ("update_begin", "update_stage", "update_rollback"):
            user, role = self.sessions[req["token"]]
            if role != "admin":
                raise ValueError("role admin or higher required")
            if self.update_pending:
                raise ValueError("an update request is already in progress")
            if self.enabled or self.p_ac:
                raise ValueError("update only while the PCS is stopped and not enabled (STOP, MAINTENANCE)")
            if action == "update_begin":
                return {}
            other = "b" if self.active_slot == "a" else "a"
            if action == "update_rollback" and not self.slots[other]:
                raise ValueError("no other slot to roll back to")
            self.update_pending = {"action": "install" if action == "update_stage" else "rollback", "by": user,
                                   "utc": time.time()}
            self.audit("update_requested", action=self.update_pending["action"], by=user)
            threading.Timer(6, self._finish_update).start()
            return {"status": "requested"}
        if action == "users":
            return {"users": [{"user": u, "role": r, "disabled": u in self.disabled} for u, (r, _) in USERS.items()]}
        if action == "config_list":
            return {"versions": [{"version": 1, "status": "applied", "author": "root", "approver": "root",
                                  "note": "cấu hình demo", "safety": False, "utc": time.time() - 3600}],
                    "applied": 1, "managed": True, "drafts": 0, "approved": 0, "apply_pending": None}
        raise ValueError("Bản DEMO không hỗ trợ thao tác này (chỉ có trên Pi thật)")

    def _finish_update(self) -> None:
        """Như zoe-ems-update-apply: đọc manifest, cài vào slot trống (demo không kiểm chữ ký)."""
        with self.lock:
            request, self.update_pending = self.update_pending, None
            other = "b" if self.active_slot == "a" else "a"
            current = self.slots[self.active_slot]
            try:
                if request["action"] == "rollback":
                    self.active_slot = other
                    entry = {"event": "manual_rollback", "version": self.slots[other], "slot": other}
                    message = f"now running slot {other} ({self.slots[other]})"
                else:
                    package = self.upload_dir / "upload.zpkg"
                    try:
                        with tarfile.open(package) as tar:
                            manifest = json.load(tar.extractfile("manifest.json"))
                    except (OSError, tarfile.TarError, KeyError, ValueError, TypeError):
                        raise ValueError("not a .zpkg package (manifest.json missing)") from None
                    finally:
                        package.unlink(missing_ok=True)
                    version = str(manifest.get("version"))
                    def key(v):
                        return tuple(int(x) for x in v.split(".")) if v.replace(".", "").isdigit() else (0,)
                    if key(version) <= key(current):
                        raise ValueError(f"version {version} is not newer than {current}")
                    self.slots[other], self.active_slot = version, other
                    entry = {"event": "installed", "version": version, "slot": other, "key_id": manifest.get("key_id")}
                    message = f"installed {version} in slot {other}"
                self.update_history.append({"utc": time.time(), **entry})
                self.update_result = {"ok": True, "message": message, "action": request["action"], "utc": time.time()}
            except ValueError as exc:
                self.update_result = {"ok": False, "message": str(exc), "action": request["action"], "utc": time.time()}
            self.audit("update_result", ok=self.update_result["ok"], action=request["action"],
                       message=self.update_result["message"])

    def status(self) -> dict:
        def ch(v):
            return {"value": v, "quality": "GOOD", "age_ms": 50}
        lim_c = LIMIT_W if self.soc <= 85 else int(LIMIT_W * (100 - self.soc) / 15)
        lim_d = LIMIT_W if self.soc >= 20 else max(0, int(LIMIT_W * (self.soc - 5) / 15))
        channels = {"pcs.status": ch(int(self.p_ac != 0)), "pcs.g2": ch(self.p_ac), "pcs.g4": ch(self.p_ac),
                    "pcs.p_ac": ch(self.p_ac), "pcs.p_dc": ch(self.p_ac), "pcs.pack_v": ch(760.0),
                    "pcs.pack_i": ch(round(self.p_ac / 760, 1)), "pcs.command_echo": ch(self.cycles % 65536),
                    "bms.allow_charge": ch(bool(self.bms & 1)), "bms.allow_discharge": ch(bool(self.bms & 2)),
                    "bms.trip": ch(bool(self.bms & 4)), "bms.soc": ch(round(self.soc, 1)),
                    "bms.min_cell": ch(3000 + int(self.soc * 4)), "bms.max_cell": ch(3200 + int(self.soc * 4)),
                    "bms.temp": ch(26.0), "bms.limit_charge": ch(lim_c), "bms.limit_discharge": ch(lim_d),
                    "bms.min_temp": ch(24.0), "meter.p_grid": ch(self.load_w - self.p_ac),
                    "meter.sequence": ch(self.cycles % 65536), "meter.sign_ok": ch(True),
                    **{f"di.{n}": ch(bool(self.di >> i & 1)) for i, n in enumerate(DI)},
                    "hvac.temp": ch(round(self.cab_temp, 1)), "hvac.humidity": ch(round(self.humidity, 1)),
                    "hvac.cooling": ch(self.cooling), "hvac.dehum": ch(self.dehum), "hvac.fault": ch(bool(self.hvac_fault)),
                    "hvac.command": ch(int(self.cooling) | int(self.dehum) << 1)}
        alarms = list(self.alarms.values())
        if self.fault:
            alarms.insert(0, {"code": "FAULT", "level": "critical", "detail": self.fault, "since": time.time()})
        return {"mode": self.mode, "lease_source": self.lease.source if self.lease else None,
                "lease_id": self.lease.id if self.lease else None, "fault": self.fault, "nmag": False, "reconciled": True,
                "enabled": self.enabled, "guard_armed": self.enabled and not self.fault, "started": self.p_ac != 0,
                "last_result": self.last_result, "storage_error": None,
                "health": {"cpu_pct": 5.0, "memory_mib": 20.0, "host_available_mib": 2600.0, "temperature_c": 40.0,
                           "disk_free_mib": 20000.0, "database_mib": 1.0, "clock_synced": True},
                "reduced": False, "cycles": self.cycles, "missed_cycles": 0,
                "config": {"site.yaml": "demo", "safety.yaml": "demo"},
                "poll_errors": {"pcs": 0, "bms": 0, "meter": 0, "di": 0, "hvac": 0}, "keepalive_lost": 0,
                "guard_waiver": None, "alarms": alarms,
                "hvac": {"temp": round(self.cab_temp, 1), "humidity": round(self.humidity, 1), "cooling": self.cooling,
                         "dehum": self.dehum, "fault": bool(self.hvac_fault), "writes": 0, "write_errors": 0},
                "profile": "DEMO (tủ giả lập trên laptop)", "unit_failures": [],
                "configver": {"applied": 1, "managed": True, "drafts": 0, "approved": 0, "apply_pending": None},
                "storage": {"audit_rows": len(self.events), "audit_removed": 0, "utc": time.time()},
                "connects": {"pcs": 1, "di": 1, "bms": 1}, "tolerate_poll_errors": True,
                "strategy": {"rule": getattr(self, "rule", "idle"), "target_w": None, "proposed_w": None,
                             "peak_target_w": PEAK_TARGET_W, "ramp_w_per_cycle": 10000,
                             "schedule_windows": len(self.schedule),
                             "schedule_source": "runtime" if self.schedule else "site.yaml",
                             "recharge": False, "soc_taper_pct": 3},
                "decision": self.decision,
                "limits": {"min_soc": MIN_SOC, "max_soc": MAX_SOC, "lease_max_s": 3600, "manual_ttl_max_s": 60,
                           "device_age_s": 1.5},
                "max_cycle_lateness_ms": 1.0, "channels": channels}

    # -- phía ESP (cho Bench) ------------------------------------------------------------------
    def esp_status(self) -> dict:
        with self.lock:
            run = self.enabled and not self.fault
            return {"ip": "DEMO", "do3": "HIGH" if run else "LOW", "bypass": "0", "pcs_status": str(int(self.p_ac != 0)),
                    "p_ac": str(self.p_ac), "p_grid": str(self.load_w - self.p_ac), "di_flags": str(self.di),
                    "bms_flags": str(self.bms), "soc": f"{self.soc:.1f}%", "cab_temp": f"{self.cab_temp:.1f}",
                    "hum": f"{self.humidity:.1f}", "cooling": str(int(self.cooling)), "dehum": str(int(self.dehum)),
                    "hvac_fault": str(self.hvac_fault)}

    def esp_command(self, name: str, value: int) -> None:
        with self.lock:
            if name == "di":
                self.di = value
            elif name == "bms":
                self.bms = value
            elif name == "heat":
                self.heat = value
            elif name == "humidity":
                self.amb_hum = float(value)
            elif name == "hvac_fault":
                self.hvac_fault = value
            elif name == "soc":
                self.soc = float(value)
            elif name == "load":
                self.load_w = value
