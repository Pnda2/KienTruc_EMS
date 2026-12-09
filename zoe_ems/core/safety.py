"""L3 telemetry validation and power envelope."""
from __future__ import annotations

from dataclasses import dataclass

from .model import COUNTS, DI_NAMES, ProcessImage, Quality


@dataclass(frozen=True, slots=True)
class Finding:
    reason: str
    nmag: bool = False


class Safety:
    def __init__(self, limits: dict):
        self.limits = limits

    def inspect(self, image: ProcessImage) -> Finding | None:
        for signal in DI_NAMES:
            channel = image.channels.get(f"di.{signal}")
            if channel and channel.quality == Quality.GOOD and channel.value:
                return Finding(f"DI_{signal.upper()}")
        for name in COUNTS:
            channels = [channel for key, channel in image.channels.items() if key.startswith(name + ".")]
            if not channels or any(channel.quality != Quality.GOOD for channel in channels):
                return Finding(f"{name.upper()}_DATA_INVALID")
        v, l = image.value, self.limits
        if v("pcs.status") == 2 or v("bms.trip"):
            return Finding("DEVICE_TRIP")
        if not v("meter.sign_ok"):
            return Finding("METERSIGN")
        if v("meter.p_grid") < -l["backflow_trip_w"]:
            return Finding("BACKFLOW")
        if not l["min_pack_v"] <= v("pcs.pack_v") <= l["max_pack_v"]:
            return Finding("PACK_VOLTAGE")
        if abs(v("pcs.pack_i")) > l["max_current_a"]:
            return Finding("PACK_CURRENT")
        if not l["min_cell_v"] <= v("bms.min_cell") <= v("bms.max_cell") <= l["max_cell_v"]:
            return Finding("CELL_VOLTAGE")
        if not l["min_temp_c"] <= v("bms.min_temp") <= v("bms.temp") <= l["max_temp_c"]:
            return Finding("BATTERY_TEMPERATURE")
        if not 0 <= v("bms.soc") <= 100:
            return Finding("SOC_INVALID")
        cabinet = image.channels.get("hvac.temp")  # M5: optional cabinet air sensor (supervised device)
        if cabinet is not None and cabinet.quality == Quality.GOOD and cabinet.value >= l["cabinet_temp_trip_c"]:
            return Finding("CABINET_TEMPERATURE")
        measured = v("pcs.p_dc")
        calculated = v("pcs.pack_v") * v("pcs.pack_i")
        absolute = l["nmag_abs_w"]
        if min(abs(measured), abs(calculated)) > absolute and measured * calculated < 0:
            return Finding("N_MAG_SIGN", True)
        if abs(measured - calculated) > max(absolute, l["nmag_rel"] * max(abs(measured), abs(calculated))):
            return Finding("N_MAG_SIZE", True)
        if min(abs(v("pcs.p_ac")), abs(measured)) > absolute and v("pcs.p_ac") * measured < 0:
            return Finding("PCS_POWER_SIGN", True)
        return None

    def envelope(self, image: ProcessImage) -> tuple[int, str, int, str]:
        """Allowed range [-charge, upper] with the binding reason for each side."""
        v, l = image.value, self.limits
        power_limit = int(v("pcs.pack_v") * l["max_current_a"])
        discharge, discharge_reason = int(v("bms.limit_discharge")), "BMS_DISCHARGE_LIMIT"
        if power_limit < discharge:
            discharge, discharge_reason = power_limit, "CURRENT_LIMIT"
        charge, charge_reason = int(v("bms.limit_charge")), "BMS_CHARGE_LIMIT"
        if power_limit < charge:
            charge, charge_reason = power_limit, "CURRENT_LIMIT"
        if not v("bms.allow_charge"):
            charge, charge_reason = 0, "BMS_CHARGE_FORBIDDEN"
        elif v("bms.soc") >= l["max_soc"]:
            charge, charge_reason = 0, "SOC_MAX"
        if not v("bms.allow_discharge"):
            discharge, discharge_reason = 0, "BMS_DISCHARGE_FORBIDDEN"
        elif v("bms.soc") <= l["min_soc"]:
            discharge, discharge_reason = 0, "SOC_MIN"
        grid_headroom = max(0, int(v("meter.p_grid") + v("pcs.p_ac") - l["backflow_ref_w"]))
        if grid_headroom < discharge:
            discharge, discharge_reason = grid_headroom, "BACKFLOW_REF"
        return discharge, discharge_reason, charge, charge_reason

    def clamp(self, image: ProcessImage, power_w: int) -> tuple[int | None, Finding | None, str | None]:
        """Like validate, plus the reason when the request was reduced."""
        finding = self.inspect(image)
        if finding is not None:
            return None, finding, None
        upper, upper_reason, charge, charge_reason = self.envelope(image)
        if power_w > upper:
            return upper, None, upper_reason
        if power_w < -charge:
            return -charge, None, charge_reason
        return power_w, None, None

    def validate(self, image: ProcessImage, power_w: int) -> tuple[int | None, Finding | None]:
        power, finding, _ = self.clamp(image, power_w)
        return power, finding
