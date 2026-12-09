"""Linux smoke test with three separate processes and a real PTY."""
from __future__ import annotations

import asyncio
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from time import monotonic

import yaml

from zoe_ems.cli import request
from zoe_ems.config import load


async def wait_for(test, timeout: float = 5):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            if result := await test():
                return result
        except (OSError, EOFError):
            pass
        await asyncio.sleep(.05)
    raise RuntimeError("smoke test condition timed out")


async def run(directory: Path) -> None:
    import pwd

    processes: list[subprocess.Popen] = []

    def launch(module: str, *args: str, stdout=None) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-m", module, *args], stdout=stdout, text=True)
        processes.append(process)
        return process

    try:
        endpoint_file = directory / "endpoints"
        with (directory / "bench.log").open("w+") as bench_log:
            bench = launch("scripts.bench_sim", "--port", "0", "--endpoint-file", str(endpoint_file), stdout=bench_log)

            async def endpoint():
                if bench.poll() is not None:
                    raise RuntimeError(f"bench exited {bench.returncode}")
                if endpoint_file.exists():
                    bench_log.seek(0)
                    line = bench_log.readline().strip()
                    serial_path = endpoint_file.read_text().strip()
                    if line and serial_path:
                        return int(line.split("|")[0].strip().rsplit(":", 1)[1]), serial_path
                return None

            port, serial_port = await wait_for(endpoint)
            site, _ = load(Path("config"))
            for name in ("pcs", "bms", "di"):
                site[name].update(host="127.0.0.1", port=port)
            site["meter"]["port"] = serial_port
            site["meter"]["parity"] = "N"
            site["paths"] = {"runtime": str(directory / "run"), "database": str(directory / "db")}
            user = pwd.getpwuid(os.getuid()).pw_name
            site["ipc"] = {"core_user": user, "guard_user": user}
            (directory / "site.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
            shutil.copyfile("config/safety.yaml", directory / "safety.yaml")
            launch("zoe_ems.guard.daemon", "--config", str(directory), "--bench-gpio")
            launch("zoe_ems.core.daemon", "--config", str(directory))
            socket_path = directory / "run" / "core.sock"

            async def cli(action: str, **arguments):
                result = await request(socket_path, {"action": action, **arguments})
                if not result["ok"]:
                    raise RuntimeError(result["error"])
                return result

            async def reconciled():
                status = await cli("status")
                return status["reconciled"] and status["channels"].get("meter.p_grid", {}).get("quality") == "GOOD"

            await wait_for(reconciled)
            await cli("mode", mode="LOCAL")
            lease = (await cli("grant", source="LOCAL", seconds=30))["lease"]
            await wait_for(reconciled)
            await cli("enable")
            for requested, applied in ((50_000, 30_000), (-50_000, -30_000)):
                await cli("set", source="LOCAL", lease=lease, power_w=requested, ttl=8)

                async def matched():
                    return (await cli("status"))["last_result"].get("g4") == applied

                await wait_for(matched)
                print(f"Requested {requested} W, G4 confirmed {applied} W", flush=True)
            await cli("stop")
            await wait_for(reconciled)
            print("Smoke test passed: TCP/RTU/IPC, both power directions and STOP.")
    finally:
        for process in reversed(processes):
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    await asyncio.to_thread(process.wait, 5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait)


if __name__ == "__main__":
    if sys.platform != "linux":
        raise SystemExit("Use Linux or the Raspberry Pi for the PTY and Unix peer credential smoke test.")
    with tempfile.TemporaryDirectory(prefix="zoe-") as temporary:
        asyncio.run(run(Path(temporary)))
