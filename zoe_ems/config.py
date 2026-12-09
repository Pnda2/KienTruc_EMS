"""Phase 1 configuration schema."""
from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml


def number(data: dict[str, Any], key: str, low: float, high: float) -> float:
    value = data.get(key)
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{key} must be in [{low}, {high}]")
    return value


def integer(data: dict[str, Any], key: str, low: int, high: int) -> int:
    value = number(data, key, low, high)
    if type(value) is not int:
        raise ValueError(f"{key} must be an integer")
    return value


def nonempty(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value or len(value) > 255:
        raise ValueError(f"{key} must be a nonempty string")
    return value


def mapping(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be a mapping")
    return value


def gpio(data: dict[str, Any]) -> None:
    nonempty(data, "chip")
    integer(data, "line", 0, 4095)
    if type(data.get("active_low")) is not bool:
        raise ValueError("active_low must be a boolean")


def endpoint(data: dict[str, Any]) -> None:
    nonempty(data, "host")
    integer(data, "port", 1, 65535)
    integer(data, "unit", 1, 247)


def load_file(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as source:
        data = yaml.safe_load(source)
    if not isinstance(data, dict) or integer(data, "version", 1, 1) != 1:
        raise ValueError(f"unsupported configuration: {path}")
    return data


def fingerprint(directory: Path) -> dict[str, str]:
    """Short SHA-256 of each YAML file, recorded at boot so audit shows which parameters ran."""
    return {name: hashlib.sha256((directory / name).read_bytes()).hexdigest()[:12]
            for name in ("site.yaml", "safety.yaml")}


def validate_schedule(schedule: Any) -> list[dict[str, Any]]:
    """Shared by YAML loading and the runtime schedule command, so both accept the same windows."""
    if not isinstance(schedule, list) or len(schedule) > 24:
        raise ValueError("schedule must contain at most 24 windows")
    covered: set[int] = set()
    for window in schedule:
        if not isinstance(window, dict):
            raise ValueError("invalid schedule window")
        start = integer(window, "start_minute", 0, 1439)
        end = integer(window, "end_minute", 1, 1440)
        number(window, "power_w", -2_000_000, 2_000_000)
        minutes = set(range(start, end))
        if not minutes or covered & minutes:
            raise ValueError("schedule windows must be nonoverlapping and within one day")
        covered.update(minutes)
    return schedule


def load(directory: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    site = load_file(directory / "site.yaml")
    limits = load_file(directory / "safety.yaml")
    for key in ("pcs", "bms"):
        endpoint(mapping(site, key))
    di = mapping(site, "di")
    if di.get("type") == "modbus":
        endpoint(di)
    elif di.get("type") == "gpio":
        nonempty(di, "chip")
        lines = []
        for key in ("fire", "gas", "flood", "mccb"):
            signal = mapping(di, key)
            gpio({**signal, "chip": di["chip"]})
            lines.append(signal["line"])
        if len(set(lines)) != 4:
            raise ValueError("DI lines must be distinct")
        if di["chip"] == mapping(site, "gpio")["chip"] and site["gpio"]["line"] in lines:
            raise ValueError("DO3 must be distinct from DI lines")
    else:
        raise ValueError("di.type must be modbus or gpio")
    meter = mapping(site, "meter")
    meter_port = nonempty(meter, "port")
    if meter.get("parity", "E") != "E" and (meter.get("parity") != "N" or not meter_port.startswith("/dev/pts/")):
        raise ValueError("meter parity N is provided for Linux PTY only")
    if meter.get("baud") not in (9600, 19200, 38400, 57600, 115200):
        raise ValueError("unsupported meter baud")
    integer(meter, "unit", 1, 247)
    gpio(mapping(site, "gpio"))
    for key in ("runtime", "database"):
        nonempty(mapping(site, "paths"), key)
    for key in ("core_user", "guard_user"):
        nonempty(mapping(site, "ipc"), key)
    audit = site.setdefault("audit", {})
    if not isinstance(audit, dict):
        raise ValueError("audit must be a mapping")
    for key, default, low, high in (("routine_days", 3, 1, 365), ("keep_days", 90, 7, 3650),
                                    ("max_rows", 300_000, 10_000, 10_000_000), ("interval_s", 3600, 60, 86400)):
        audit.setdefault(key, default)
        integer(audit, key, low, high)
    # M5: device profile and the optional cabinet cooling/dehumidifier on the meter's RS485 bus.
    from zoe_ems.core.profile import load_profile
    load_profile(str(site.setdefault("profile", "zoe261_bench")))
    if "hvac" in site:
        hvac = mapping(site, "hvac")
        integer(hvac, "unit", 1, 247)
        if hvac["unit"] == meter["unit"]:
            raise ValueError("hvac.unit must differ from meter.unit (same RS485 bus)")
        for key, default in (("cooling_on_c", 32), ("cooling_off_c", 28), ("dehum_on_pct", 70),
                             ("dehum_off_pct", 60), ("interval_s", 2)):
            hvac.setdefault(key, default)
        if number(hvac, "cooling_off_c", 0, 80) >= number(hvac, "cooling_on_c", 0, 80):
            raise ValueError("hvac.cooling_off_c must be below cooling_on_c")
        if number(hvac, "dehum_off_pct", 0, 100) >= number(hvac, "dehum_on_pct", 0, 100):
            raise ValueError("hvac.dehum_off_pct must be below dehum_on_pct")
        number(hvac, "interval_s", 1, 60)
    strategy = mapping(site, "strategy")
    ZoneInfo(nonempty(strategy, "timezone"))
    number(strategy, "peak_target_w", 0, 2_000_000)
    number(strategy, "ramp_w_per_cycle", 1, 2_000_000)
    strategy.setdefault("soc_taper_pct", 3)
    strategy.setdefault("recharge", False)
    strategy.setdefault("recharge_band_w", 5000)
    strategy.setdefault("recharge_max_w", 10000)
    number(strategy, "soc_taper_pct", 1, 20)
    if type(strategy["recharge"]) is not bool:
        raise ValueError("strategy.recharge must be a boolean")
    number(strategy, "recharge_band_w", 0, 2_000_000)
    number(strategy, "recharge_max_w", 0, 2_000_000)
    validate_schedule(strategy.get("schedule"))
    number(limits, "cycle_s", 1, 1)
    number(limits, "meter_age_s", 1, 1)
    number(limits, "poll_s", .03, .3)
    number(limits, "io_timeout_s", .05, .3)
    number(limits, "device_age_s", .35, 2)
    number(limits, "guard_period_s", .03, .25)
    number(limits, "guard_timeout_s", .15, 1)
    number(limits, "lease_max_s", 1, 3600)
    number(limits, "command_ttl_s", .1, 5)
    limits.setdefault("derate_grace_s", 1.0)
    number(limits, "derate_grace_s", .2, 3)
    limits.setdefault("manual_ttl_max_s", 60)
    number(limits, "manual_ttl_max_s", 1, 600)
    for key in ("backflow_ref_w", "backflow_trip_w", "nmag_abs_w"):
        number(limits, key, 0, 100_000)
    number(limits, "max_current_a", 1, 3276)
    number(limits, "nmag_rel", 0, 1)
    for lo, hi, minimum, maximum in (
        ("min_pack_v", "max_pack_v", 1, 1500),
        ("min_cell_v", "max_cell_v", 1, 6),
        ("min_temp_c", "max_temp_c", -40, 100),
        ("min_soc", "max_soc", 0, 100),
    ):
        if number(limits, lo, minimum, maximum) >= number(limits, hi, minimum, maximum):
            raise ValueError(f"{lo} must be below {hi}")
    limits.setdefault("cabinet_temp_warn_c", 40)
    limits.setdefault("cabinet_temp_trip_c", 50)
    if number(limits, "cabinet_temp_warn_c", 20, 90) >= number(limits, "cabinet_temp_trip_c", 25, 95):
        raise ValueError("cabinet_temp_warn_c must be below cabinet_temp_trip_c")
    if type(limits.setdefault("tolerate_poll_errors", False)) is not bool:
        raise ValueError("tolerate_poll_errors must be a boolean")
    number(limits, "disk_min_mib", 8, 100_000)
    number(limits, "memory_reduce_mib", 16, 150)
    number(limits, "temp_reduce_c", 40, 85)
    progress = mapping(limits, "progress_s")
    if set(progress) != {"cycle", "safety", "writer"}:
        raise ValueError("progress_s must define cycle, safety and writer")
    for key, minimum in (("cycle", 1.1), ("safety", .25), ("writer", .3)):
        number(progress, key, minimum, 3)
    if limits["guard_period_s"] * 2 >= limits["guard_timeout_s"]:
        raise ValueError("guard period requires headroom below guard timeout")
    if limits["poll_s"] + limits["io_timeout_s"] >= min(limits["device_age_s"], 1):
        raise ValueError("poll and timeout exceed freshness budget")
    return site, limits
