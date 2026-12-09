"""Device samples and immutable control snapshots."""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
from time import monotonic
from types import MappingProxyType
from typing import Mapping

from .profile import Profile, load_profile


class Quality(StrEnum):
    GOOD = "GOOD"
    STALE = "STALE"
    BAD = "BAD"


@dataclass(frozen=True, slots=True)
class Channel:
    value: int | float | bool
    unit: str
    sign_convention: str
    timestamp_monotonic: float
    quality: Quality = Quality.GOOD


@dataclass(frozen=True, slots=True)
class ProcessImage:
    timestamp_monotonic: float
    channels: Mapping[str, Channel]

    def value(self, name: str) -> int | float | bool:
        return self.channels[name].value


DI_NAMES = ("fire", "gas", "flood", "mccb")


# M5: register maps come from the device profile (zoe_ems/profiles/*.yaml), not from code.
PROFILE = load_profile()


def decode(name: str, registers: tuple[int, ...]) -> dict[str, tuple[int | float | bool, str, str]]:
    return PROFILE.decode(name, registers)


# Safety-critical components (L3 needs all of them GOOD) and their read sizes.
COUNTS: dict[str, int] = {}


def set_profile(profile: Profile) -> None:
    """Select the site's profile before Core starts (COUNTS is shared by reference)."""
    global PROFILE
    PROFILE = profile
    COUNTS.clear()
    COUNTS.update({name: c.count for name, c in profile.components.items() if c.critical})


set_profile(PROFILE)


class Component:
    def __init__(self, name: str, max_age: float):
        self.name = name
        self.max_age = max_age
        self.channels: dict[str, Channel] = {}

    def update(self, registers: tuple[int, ...], now: float) -> None:
        values = decode(self.name, registers)
        if self.name == "meter":
            previous = self.channels.get("sequence")
            if previous is not None:
                difference = (int(values["sequence"][0]) - int(previous.value)) & 65535
                if difference == 0 and values["sign_ok"][0]:
                    return
                if difference == 0:
                    self.channels["sign_ok"] = Channel(False, "bool", "true polarity verified",
                                                       previous.timestamp_monotonic, previous.quality)
                    return
                if difference >= 32768 and previous.quality == Quality.GOOD and now - previous.timestamp_monotonic < self.max_age:
                    return
        self.channels = {key: Channel(value, unit, sign, now)
                         for key, (value, unit, sign) in values.items()}

    def mark_bad(self) -> None:
        self.channels = {key: replace(channel, quality=Quality.BAD) for key, channel in self.channels.items()}

    def snapshot(self, now: float) -> dict[str, Channel]:
        return {f"{self.name}.{key}": replace(channel, quality=Quality.STALE)
                if channel.quality == Quality.GOOD and now - channel.timestamp_monotonic >= self.max_age else channel
                for key, channel in self.channels.items()}


class Model:
    def __init__(self, limits: dict, auxiliary: dict[str, float] | None = None):
        """auxiliary: non-critical components (M5: hvac) with their own max age."""
        self.components = {name: Component(name, limits["meter_age_s" if name == "meter" else "device_age_s"])
                           for name in COUNTS}
        for name, max_age in (auxiliary or {}).items():
            self.components[name] = Component(name, max_age)

    def image(self, now: float | None = None) -> ProcessImage:
        now = monotonic() if now is None else now
        channels = {key: channel for component in self.components.values()
                    for key, channel in component.snapshot(now).items()}
        return ProcessImage(now, MappingProxyType(channels))
