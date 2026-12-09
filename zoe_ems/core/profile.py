"""Device profile (M5): register maps from a YAML file instead of code ("hồ sơ ZOE 261")."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from zoe_ems.modbus import signed16, signed32

PROFILES = Path(__file__).resolve().parents[1] / "profiles"
TYPES = {"u16", "s16", "s32", "bits"}


@dataclass(frozen=True)
class Component:
    name: str
    critical: bool
    address: int
    count: int
    fields: dict[str, dict]
    write: dict | None


class Profile:
    def __init__(self, data: dict, source: str):
        self.name, self.source = str(data.get("name", source)), source
        self.components: dict[str, Component] = {}
        for name, item in (data.get("components") or {}).items():
            fields = item.get("fields") or {}
            count = int(item["count"])
            for key, field in fields.items():
                if field.get("type") not in TYPES:
                    raise ValueError(f"profile {name}.{key}: type must be one of {sorted(TYPES)}")
                width = 2 if field["type"] == "s32" else 1
                if not 0 <= int(field["offset"]) <= count - width:
                    raise ValueError(f"profile {name}.{key}: offset outside count")
            self.components[name] = Component(name, bool(item.get("critical", True)), int(item.get("address", 0)),
                                              count, fields, item.get("write"))
        for required in ("pcs", "bms", "meter", "di"):
            if required not in self.components:
                raise ValueError(f"profile lacks component {required}")
        if not (self.components["pcs"].write or {}).get("codes"):
            raise ValueError("profile pcs.write.codes required")

    def decode(self, name: str, registers: tuple[int, ...]) -> dict[str, tuple[Any, str, str]]:
        component = self.components.get(name)
        if component is None:
            raise ValueError(f"unknown component {name}")
        if len(registers) < component.count:
            raise ValueError(f"{name}: short read")
        values: dict[str, tuple[Any, str, str]] = {}
        for key, field in component.fields.items():
            offset, kind = int(field["offset"]), field["type"]
            raw = registers[offset]
            if kind == "bits":
                if raw & ~int(field["mask"]):
                    raise ValueError(f"unknown {name.upper()} flag")
                for bit_name, (bit, sign) in field["bits"].items():
                    values[bit_name] = (bool(raw & (1 << int(bit))), "bool", str(sign))
                continue
            if kind == "s32":
                raw = signed32(registers, offset)
            elif kind == "s16":
                raw = signed16(raw)
            if "allowed" in field and raw not in field["allowed"]:
                raise ValueError(f"unknown {name.upper()} {key}")
            value = raw / field["div"] if "div" in field else raw
            if "min" in field and value < field["min"]:
                raise ValueError(f"{name.upper()} {key} below {field['min']}")
            values[key] = (value, str(field.get("unit", "")), str(field.get("sign", "")))
        return values


def load_profile(name: str = "zoe261_bench") -> Profile:
    path = Path(name) if "/" in name or name.endswith(".yaml") else PROFILES / f"{name}.yaml"
    return Profile(yaml.safe_load(path.read_text(encoding="utf-8")), path.stem)
