"""Static L4 strategy order and final ramp."""
from datetime import datetime
from zoneinfo import ZoneInfo

from .model import ProcessImage, Quality


class Scheduler:
    def __init__(self, config: dict, limits: dict | None = None):
        self.config = config
        self.limits = limits or {"min_soc": 0, "max_soc": 100}
        # The Pi has no RTC: after an offline boot the wall clock is wrong, so time windows are skipped
        # until NTP has synchronized. Peak shaving does not depend on the clock and keeps running.
        self.clock_ok = True
        self.zone = ZoneInfo(config["timezone"])
        # Last decision, published read-only through status: L4 only proposes, never writes.
        self.last: dict = {"rule": "idle", "target_w": None, "proposed_w": None}

    def propose(self, image: ProcessImage, manual: int | None, automatic: bool) -> int | None:
        grid = image.channels.get("meter.p_grid")
        actual = image.channels.get("pcs.p_ac")
        applied = image.channels.get("pcs.g4")
        if any(channel is None or channel.quality != Quality.GOOD for channel in (grid, actual, applied)):
            self.last = {"rule": "no_data", "target_w": None, "proposed_w": None}
            return None
        target, rule = manual, "manual"
        if target is None and automatic:
            now = datetime.now(self.zone)
            minute = now.hour * 60 + now.minute
            for window in self.config["schedule"] if self.clock_ok else ():
                if window["start_minute"] <= minute < window["end_minute"]:
                    target, rule = int(window["power_w"]), "schedule"
                    break
            if target is None:
                target = self._peak(actual.value + grid.value)
                rule = "peak_shaving" if self.clock_ok or not self.config["schedule"] else "peak_shaving+clock_unsynced"
        if target is None:
            self.last = {"rule": "idle", "target_w": None, "proposed_w": None}
            return None
        baseline = int(applied.value)
        ramp = int(self.config["ramp_w_per_cycle"])
        proposed = max(baseline - ramp, min(baseline + ramp, target))
        soc = image.channels.get("bms.soc")
        if soc is None or soc.quality != Quality.GOOD:
            proposed, rule = 0, "no_soc"
        else:
            # Soft SOC stop: L4 winds power down to 0 before L3's hard min/max SOC is reached,
            # so a long charge "until full" ends in a calm 0 W instead of a FAULT. Not ramp-limited.
            discharge_cap, charge_cap = self._soc_caps(float(soc.value), abs(target), abs(baseline))
            capped = max(-charge_cap, min(discharge_cap, proposed))
            if capped != proposed:
                proposed, rule = capped, rule + "+soc_taper"
        self.last = {"rule": rule, "target_w": target, "proposed_w": proposed}
        return proposed

    def _peak(self, load: float) -> int:
        """Discharge above the peak target; optionally recharge well below it (hysteresis band)."""
        peak = self.config["peak_target_w"]
        if load > peak:
            return int(load - peak)
        floor = peak - self.config.get("recharge_band_w", 0)
        if self.config.get("recharge") and load < floor:
            return -int(min(self.config.get("recharge_max_w", 0), floor - load))
        return 0

    def _soc_caps(self, soc: float, *powers: float) -> tuple[int, int]:
        """Linear cap: full power at limit +/- taper, 0 W half a percent before the limit."""
        taper = float(self.config.get("soc_taper_pct", 3))
        full = int(max(powers + (0,)))

        def fraction(distance: float) -> float:
            return min(1.0, max(0.0, (distance - .5) / max(taper - .5, .1)))

        return (int(full * fraction(soc - self.limits["min_soc"])),
                int(full * fraction(self.limits["max_soc"] - soc)))
