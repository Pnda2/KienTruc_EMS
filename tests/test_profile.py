"""M5: the device profile decodes exactly like the former hard-coded map; hvac and supervise rules."""
import random
import unittest

from zoe_ems.core.model import decode
from zoe_ems.core.profile import load_profile
from zoe_ems.modbus import signed16, signed32


# Former hard-coded decoder (Phase 1), kept as the reference for the provisional ZOE 261 profile.
def legacy_decode(name: str, registers: tuple[int, ...]) -> dict[str, tuple[int | float | bool, str, str]]:
    r = registers
    match name:
        case "pcs":
            if r[0] not in (0, 1, 2):
                raise ValueError("unknown PCS status")
            return {
                "status": (r[0], "code", "0 stopped, 1 running, 2 fault"),
                "g2": (signed32(r, 1), "W", "+ discharge"),
                "g4": (signed32(r, 3), "W", "+ discharge"),
                "p_ac": (signed32(r, 5), "W", "+ discharge"),
                "p_dc": (signed32(r, 7), "W", "+ discharge"),
                "pack_v": (r[9] / 10, "V", "magnitude"),
                "pack_i": (signed16(r[10]) / 10, "A", "+ discharge"),
                "command_echo": (r[11], "count", "uint16"),
            }
        case "bms":
            if r[0] & ~7:
                raise ValueError("unknown BMS flag")
            charge, discharge = signed32(r, 5), signed32(r, 7)
            if min(charge, discharge) < 0:
                raise ValueError("negative BMS power limit")
            return {
                "allow_charge": (bool(r[0] & 1), "bool", "true permitted"),
                "allow_discharge": (bool(r[0] & 2), "bool", "true permitted"),
                "trip": (bool(r[0] & 4), "bool", "true trip"),
                "soc": (r[1] / 10, "%", "magnitude"),
                "min_cell": (r[2] / 1000, "V", "magnitude"),
                "max_cell": (r[3] / 1000, "V", "magnitude"),
                "temp": (signed16(r[4]) / 10, "°C", "signed"),
                "limit_charge": (charge, "W", "magnitude"),
                "limit_discharge": (discharge, "W", "magnitude"),
                "min_temp": (signed16(r[9]) / 10, "°C", "signed"),
            }
        case "meter":
            if r[3] & ~1:
                raise ValueError("unknown meter flag")
            return {
                "p_grid": (signed32(r, 0), "W", "+ import"),
                "sequence": (r[2], "count", "uint16 sample counter"),
                "sign_ok": (bool(r[3] & 1), "bool", "true polarity verified"),
            }
        case "di":
            if r[0] & ~15:
                raise ValueError("unknown DI flag")
            return {signal: (bool(r[0] & (1 << offset)), "bool", "true trip")
                    for offset, signal in enumerate(("fire", "gas", "flood", "mccb"))}
        case _:
            raise ValueError(f"unknown component {name}")




class ProfileTests(unittest.TestCase):
    def test_profile_matches_former_decoder(self):
        rng = random.Random(261)
        sizes = {"pcs": 12, "bms": 10, "meter": 4, "di": 1}
        for name, size in sizes.items():
            for _ in range(3000):
                registers = tuple(rng.choice((0, 1, 2, 3, 7, 15, 255, 32767, 32768, 65535, rng.randrange(65536)))
                                  for _ in range(size))
                try:
                    expected = legacy_decode(name, registers)
                except ValueError:
                    expected = ValueError
                try:
                    actual = decode(name, registers)
                except ValueError:
                    actual = ValueError
                self.assertEqual(actual, expected, (name, registers))

    def test_hvac_and_bad_profiles(self):
        profile = load_profile()
        values = profile.decode("hvac", (65286, 655, 5, 1))
        self.assertEqual(values["temp"][0], -25.0)
        self.assertEqual(values["humidity"][0], 65.5)
        self.assertEqual((values["cooling"][0], values["dehum"][0], values["fault"][0]), (True, False, True))
        with self.assertRaises(ValueError):
            profile.decode("hvac", (0, 0, 8, 0))
        from zoe_ems.core.profile import Profile
        with self.assertRaisesRegex(ValueError, "lacks component"):
            Profile({"components": {}}, "x")


class SuperviseTests(unittest.IsolatedAsyncioTestCase):
    def image(self, **values):
        from types import MappingProxyType
        from zoe_ems.core.model import Channel, ProcessImage
        return ProcessImage(0, MappingProxyType({key.replace("__", "."): Channel(value, "", "", 0)
                                                 for key, value in values.items()}))

    def setUp(self):
        from pathlib import Path
        from zoe_ems.config import load
        site, self.limits = load(Path("config"))
        site["hvac"] = {"unit": 3, "cooling_on_c": 32, "cooling_off_c": 28, "dehum_on_pct": 70,
                        "dehum_off_pct": 60, "interval_s": 2}
        self.audits = []
        from zoe_ems.core.supervise import Supervisor
        self.sup = Supervisor(site, self.limits, lambda kind, **d: self.audits.append((kind, d.get("code"))))

    def hvac(self, temp, humidity, cooling=False, dehum=False, fault=False, command=0):
        return dict(hvac__temp=temp, hvac__humidity=humidity, hvac__cooling=cooling, hvac__dehum=dehum,
                    hvac__fault=fault, hvac__command=command)

    def test_hysteresis(self):
        self.assertEqual(self.sup.decide(self.image(**self.hvac(33, 50))), 1)              # hot: cooling on
        self.assertEqual(self.sup.decide(self.image(**self.hvac(30, 50, cooling=True))), 1)  # inside band: keep
        self.assertEqual(self.sup.decide(self.image(**self.hvac(27.5, 50, cooling=True))), 0)
        self.assertEqual(self.sup.decide(self.image(**self.hvac(25, 72))), 2)              # humid: dehum on
        self.assertIsNone(self.sup.decide(self.image(hvac__temp=40)))                      # incomplete data
        # A poll older than our last command must not undo it inside the band (bench finding).
        self.sup.wanted = 2
        self.assertEqual(self.sup.decide(self.image(**self.hvac(26, 63, dehum=False))), 2)

    async def test_alarms_raise_clear_and_write(self):
        writes = []

        class Io:
            async def write_single(self, address, value):
                writes.append((address, value))
        self.sup.hvac_io = Io()
        hot = self.image(bms__soc=50, bms__temp=25, **self.hvac(42, 82, fault=True))
        self.sup.evaluate(hot, None)
        self.assertEqual({a["code"] for a in self.sup.listing()}, {"CABINET_TEMP_HIGH", "HUMIDITY_HIGH", "HVAC_FAULT"})
        await self.sup.control(hot)
        self.assertEqual(writes, [(3, 3)])
        self.sup.evaluate(self.image(bms__soc=50, bms__temp=25, **self.hvac(26, 50)), "DI_FIRE")
        self.assertEqual([a["code"] for a in self.sup.listing()], ["FAULT"])
        self.assertIn(("alarm_cleared", "HVAC_FAULT"), self.audits)
