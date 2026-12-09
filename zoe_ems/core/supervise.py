"""Alarm + supervise (M5), the "alarm · supervise" part of the device model in the mentor's diagram.

Alarms are named conditions with a level (info, warn, critical) raised and cleared from the process
image; every transition is audited. Safety trips stay in Safety L3 (a FAULT is also shown here as a
critical alarm). Supervise drives auxiliary devices that are not on the PCS write path: the cabinet
cooling and dehumidifier on RS485, with hysteresis. These writes never touch the PCS, so they do not
go through the Arbiter (the single PCS write door).
"""
from __future__ import annotations

from time import time
from typing import Callable

from . import model
from .model import ProcessImage, Quality

LEVELS = ("info", "warn", "critical")


class Supervisor:
    def __init__(self, site: dict, limits: dict, audit: Callable[..., None], hvac_io=None):
        self.limits, self.audit, self.hvac_io = limits, audit, hvac_io
        self.hvac = site.get("hvac")
        self.alarms: dict[str, dict] = {}
        self.wanted: int | None = None  # command bits last decided
        self.writes = self.write_errors = 0

    # -- alarms --------------------------------------------------------------------------------
    def conditions(self, image: ProcessImage, fault: str | None) -> dict[str, tuple[str, str]]:
        c, l = image.channels, self.limits

        def good(key: str):
            channel = c.get(key)
            return channel.value if channel is not None and channel.quality == Quality.GOOD else None

        found: dict[str, tuple[str, str]] = {}
        if fault:
            found["FAULT"] = ("critical", fault)
        soc, temp = good("bms.soc"), good("bms.temp")
        if soc is not None and soc <= l["min_soc"] + 2:
            found["SOC_LOW"] = ("info", f"SOC {soc:.1f}%")
        if soc is not None and soc >= l["max_soc"] - 2:
            found["SOC_HIGH"] = ("info", f"SOC {soc:.1f}%")
        if temp is not None and temp >= l["max_temp_c"] - 5:
            found["BATTERY_TEMP_HIGH"] = ("warn", f"{temp:.1f} °C")
        if self.hvac is not None:
            cabinet, humidity, hvac_fault = good("hvac.temp"), good("hvac.humidity"), good("hvac.fault")
            if cabinet is None:
                found["HVAC_DATA_LOST"] = ("warn", "no cooling/dehumidifier data")
            else:
                if cabinet >= l["cabinet_temp_trip_c"]:
                    found["CABINET_TEMP_TRIP"] = ("critical", f"{cabinet:.1f} °C")
                elif cabinet >= l["cabinet_temp_warn_c"]:
                    found["CABINET_TEMP_HIGH"] = ("warn", f"{cabinet:.1f} °C")
                if humidity is not None and humidity >= self.hvac["dehum_on_pct"] + 10:
                    found["HUMIDITY_HIGH"] = ("warn", f"{humidity:.1f} %")
                if hvac_fault:
                    found["HVAC_FAULT"] = ("warn", "cooling/dehumidifier reports a fault")
        return found

    def evaluate(self, image: ProcessImage, fault: str | None) -> None:
        found = self.conditions(image, fault)
        for code in list(self.alarms):
            if code not in found:
                alarm = self.alarms.pop(code)
                self.audit("alarm_cleared", code=code, level=alarm["level"])
        for code, (level, detail) in found.items():
            alarm = self.alarms.get(code)
            if alarm is None:
                self.alarms[code] = {"level": level, "detail": detail, "since": round(time())}
                self.audit("alarm_raised", code=code, level=level, detail=detail)
            else:
                alarm["detail"] = detail

    def listing(self) -> list[dict]:
        return sorted(({"code": code, **alarm} for code, alarm in self.alarms.items()),
                      key=lambda a: (-LEVELS.index(a["level"]), a["since"]))

    # -- supervise: cooling + dehumidifier -----------------------------------------------------
    def decide(self, image: ProcessImage) -> int | None:
        """Hysteresis on the cabinet air: returns command bits (bit0 cooling, bit1 dehum) or None."""
        c = image.channels
        keys = ("hvac.temp", "hvac.humidity", "hvac.cooling", "hvac.dehum")
        if self.hvac is None or any(k not in c or c[k].quality != Quality.GOOD for k in keys):
            return None
        h = self.hvac
        if self.wanted is not None:  # our last command is the hysteresis state (a poll may predate it)
            cooling, dehum = bool(self.wanted & 1), bool(self.wanted & 2)
        else:
            cooling, dehum = c["hvac.cooling"].value, c["hvac.dehum"].value
        temp, humidity = c["hvac.temp"].value, c["hvac.humidity"].value
        if temp >= h["cooling_on_c"]:
            cooling = True
        elif temp <= h["cooling_off_c"]:
            cooling = False
        if humidity >= h["dehum_on_pct"]:
            dehum = True
        elif humidity <= h["dehum_off_pct"]:
            dehum = False
        return int(cooling) | int(dehum) << 1

    async def control(self, image: ProcessImage) -> None:
        bits = self.decide(image)
        if bits is None or self.hvac_io is None:
            return
        reported = int(image.channels["hvac.command"].value) if "hvac.command" in image.channels else None
        if bits == reported:
            self.wanted = bits
            return
        address = int(model.PROFILE.components["hvac"].write["address"])
        try:
            await self.hvac_io.write_single(address, bits)
            self.writes += 1
            if bits != self.wanted:
                self.audit("hvac_command", cooling=bool(bits & 1), dehum=bool(bits & 2))
            self.wanted = bits
        except OSError:
            self.write_errors += 1

    def status(self, image: ProcessImage) -> dict | None:
        if self.hvac is None:
            return None
        c = image.channels
        value = lambda key: c[key].value if key in c and c[key].quality == Quality.GOOD else None  # noqa: E731
        return {"temp": value("hvac.temp"), "humidity": value("hvac.humidity"), "cooling": value("hvac.cooling"),
                "dehum": value("hvac.dehum"), "fault": value("hvac.fault"), "writes": self.writes,
                "write_errors": self.write_errors}
