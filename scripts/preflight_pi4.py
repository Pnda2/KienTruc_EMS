"""Bench checks before a demo. Run on the Pi:  sudo /opt/zoe-ems/venv/bin/python scripts/preflight_pi4.py  (config is root:zoe-ems 0640)

Read-only. While Core runs it owns the RS485 port, so device checks come from Core's status (LocalApi socket; the Web now needs a login);
when Core is stopped the ESP is probed directly over Modbus TCP.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zoe_ems.cli import request  # noqa: E402
from zoe_ems.config import load  # noqa: E402
from zoe_ems.core.health import clock_synced  # noqa: E402
from zoe_ems.modbus import Endpoint, Tcp  # noqa: E402

results: list[tuple[bool, str, str]] = []


def check(ok: bool, name: str, detail: str = "") -> None:
    results.append((ok, name, detail))


def active(unit: str) -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


async def probe(name: str, config: dict) -> None:
    tcp = Tcp(Endpoint(config["host"], config["port"], config["unit"]), 1.0)
    try:
        await tcp.read(0, 1)
        check(True, f"{name} Modbus TCP", f"{config['host']}:{config['port']} unit {config['unit']}")
    except OSError as exc:
        check(False, f"{name} Modbus TCP", f"{config['host']}: {exc}. ESP IP changed? Reserve it in DHCP.")
    finally:
        tcp.close()


def main() -> int:
    directory = Path(sys.argv[1] if len(sys.argv) > 1 else "/etc/zoe-ems")
    try:
        site, limits = load(directory)
        check(True, "config", str(directory))
    except (OSError, ValueError) as exc:
        check(False, "config", str(exc))
        return report()
    for unit in ("zoe-ems-guard", "zoe-ems-core", "zoe-ems-web"):
        check(active(unit), unit, "active" if active(unit) else "not running")
    synced = clock_synced()
    check(synced is not False, "clock (NTP)", "synchronized" if synced else "NOT synchronized: schedule windows are skipped")
    controllers = Path("/sys/fs/cgroup/cgroup.controllers")
    memory = controllers.exists() and "memory" in controllers.read_text().split()
    check(memory, "memory cgroup", "MemoryMax enforced" if memory else "add cgroup_enable=memory to cmdline.txt")
    check(Path(site["gpio"]["chip"]).exists(), "GPIO chip (DO3)", site["gpio"]["chip"])
    check(Path(site["meter"]["port"]).exists(), "RS485 port", site["meter"]["port"])
    if active("zoe-ems-core"):
        check(active("zoe-ems-web"), "Web service", "https://<IP_PI>:8443")
        check(active("zoe-ems-cloud"), "Cloud adapter", "MQTT zoe/<site>/ (optional: needs mosquitto)")
        try:
            status = asyncio.run(request(Path("/run/zoe-ems/core.sock"), {"action": "status"}))
            for name in ("pcs", "bms", "meter", "di"):
                qualities = {value["quality"] for key, value in status["channels"].items() if key.startswith(name + ".")}
                check(qualities == {"GOOD"}, f"{name} data", ",".join(sorted(qualities)) or "no channels")
            check(status["fault"] is None, "FAULT latch", status["fault"] or "clear")
        except (OSError, ValueError, KeyError, EOFError) as exc:
            check(False, "Core status", str(exc))
    else:
        asyncio.run(asyncio.wait_for(asyncio.gather(*(probe(name, site[name]) for name in ("pcs", "bms"))), 5))
    return report()


def report() -> int:
    width = max(len(name) for _, name, _ in results)
    for ok, name, detail in results:
        print(f"[{'OK ' if ok else 'ERR'}] {name.ljust(width)}  {detail}")
    failed = sum(not ok for ok, _, _ in results)
    print("READY" if not failed else f"{failed} problem(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
