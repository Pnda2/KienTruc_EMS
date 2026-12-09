"""Independent L2 GPIO keeper and progress watchdog."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Protocol

from zoe_ems.config import load
from zoe_ems.ipc import notify, peer_uid, receive, send, shutdown_event, unix_server

LOG = logging.getLogger(__name__)


class StopLine(Protocol):
    def set_stop(self, active: bool) -> None: ...


class GpioStop:
    def __init__(self, config: dict):
        import gpiod
        from gpiod.line import Direction, Value

        self.value = Value
        self.offset = config["line"]
        self.request = gpiod.request_lines(config["chip"], consumer="zoe-ems-guard", config={
            self.offset: gpiod.LineSettings(direction=Direction.OUTPUT, active_low=config["active_low"],
                                            output_value=Value.ACTIVE),
        })

    def set_stop(self, active: bool) -> None:
        self.request.set_value(self.offset, self.value.ACTIVE if active else self.value.INACTIVE)

    def close(self) -> None:
        try:
            self.set_stop(True)
        finally:
            self.request.release()


class BenchStop:
    def set_stop(self, active: bool) -> None:
        LOG.warning("BENCH DO3 %s", "STOP" if active else "PERMIT")

    def close(self) -> None:
        self.set_stop(True)


class Guard:
    def __init__(self, output: StopLine, progress: dict, timeout: float, core_uid: int | None):
        self.output, self.progress, self.timeout, self.core_uid = output, progress, timeout, core_uid
        self.active = True
        self.connected = False
        self.armed: str | None = None
        self.blocked: str | None = None
        output.set_stop(True)

    def _output(self, stop: bool) -> None:
        if self.active != stop:
            self.output.set_stop(stop)
            self.active = stop

    def _disarm(self, token: str | None) -> None:
        if token:
            self.blocked = token
        self.armed = None
        self._output(True)

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted = False
        try:
            if self.connected or self.core_uid is not None and peer_uid(writer) != self.core_uid:
                return
            self.connected = accepted = True
            sequence = -1
            run = None
            deadline = monotonic() + self.timeout
            previous: dict = {}
            while True:
                try:
                    frame = await receive(reader, max(.001, deadline - monotonic()))
                except TimeoutError:
                    self._disarm(self.armed)
                    # Keep handling valid messages after a path deadline, but bound IPC silence.
                    frame = await receive(reader, self.timeout)
                now = monotonic()
                if now >= deadline:
                    self._disarm(self.armed)
                token = frame.get("arm")
                marks = frame.get("progress")
                current_run = frame.get("run")
                current_seq = frame.get("seq")
                if (not isinstance(current_run, str) or not 1 <= len(current_run) <= 64
                        or run is not None and current_run != run
                        or type(current_seq) is not int or current_seq <= sequence
                        or token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 64)
                        or not isinstance(marks, dict) or marks.keys() != self.progress.keys()
                        or any(type(mark) not in (float, int) or not math.isfinite(mark) or not 0 <= mark <= now
                               or mark < previous.get(key, 0) for key, mark in marks.items())):
                    raise ValueError("invalid heartbeat")
                run, sequence, previous = current_run, current_seq, marks
                progress_deadline = min(marks[key] + age for key, age in self.progress.items())
                fresh = now < progress_deadline
                permitted = token is not None and token != self.blocked and fresh
                if token is None:
                    self._disarm(self.armed)
                elif permitted:
                    self.armed = token
                    self._output(False)
                else:
                    self._disarm(token)
                await send(writer, {"seq": sequence, "armed": self.armed, "denied": token is not None and not permitted},
                           min(self.timeout, .1))
                deadline = min(now + self.timeout, progress_deadline) if self.armed else now + self.timeout
        except (EOFError, OSError, ValueError) as exc:
            if accepted:
                LOG.info("guard IPC closed: %s", exc)
        finally:
            if accepted:
                self._disarm(self.armed)
                self.connected = False
            writer.close()


WAIVER = Path("/etc/zoe-ems/guard-waiver.json")


def read_waiver(path: Path, hostname: str, now: float) -> dict | None:
    """M7 bench waiver: lets Guard run without a real DO3 line. Root-written file, all fields required:
    {"reason": "...", "host": "<hostname>", "expires": "YYYY-MM-DD", "by": "<name>"}; max 30 days ahead."""
    try:
        waiver = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(waiver, dict) or not all(isinstance(waiver.get(k), str) and waiver[k]
                                               for k in ("reason", "host", "expires", "by")):
        LOG.error("guard waiver ignored: reason, host, expires and by are required")
        return None
    try:
        expires = datetime.strptime(waiver["expires"], "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() + 86400
    except ValueError:
        LOG.error("guard waiver ignored: expires must be YYYY-MM-DD")
        return None
    if waiver["host"] != hostname:
        LOG.error("guard waiver ignored: written for host %s", waiver["host"])
        return None
    if not now < expires <= now + 31 * 86400:
        LOG.error("guard waiver ignored: expired or more than 30 days ahead")
        return None
    return {**waiver, "expires_utc": expires}


async def run(directory: Path, bench_gpio: bool) -> None:
    import pwd

    site, limits = load(directory)
    runtime = Path(site["paths"]["runtime"])
    marker = runtime / "guard-waiver.json"
    marker.unlink(missing_ok=True)
    waiver = read_waiver(WAIVER, socket.gethostname(), time.time())
    if bench_gpio:
        if waiver is None:
            raise SystemExit("--bench-gpio needs a valid /etc/zoe-ems/guard-waiver.json (bench only)")
        output: StopLine = BenchStop()
    else:
        try:
            output = GpioStop(site["gpio"])
        except OSError as exc:
            if waiver is None:
                raise
            LOG.critical("DO3 line unavailable (%s): running on bench WAIVER '%s' until %s", exc,
                         waiver["reason"], waiver["expires"])
            output = BenchStop()
    if isinstance(output, BenchStop):
        marker.write_text(json.dumps(waiver), encoding="utf-8")
        marker.chmod(0o644)
    path = runtime / "guard.sock"
    server = None
    clients: set[asyncio.Task] = set()
    try:
        uid = pwd.getpwnam(site["ipc"]["core_user"]).pw_uid
        guard = Guard(output, limits["progress_s"], limits["guard_timeout_s"], uid)
        shutdown = shutdown_event()

        def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            if len(clients) >= 4:
                writer.close()
                return
            task = asyncio.create_task(guard.handle(reader, writer))
            clients.add(task)
            task.add_done_callback(clients.discard)

        server = await unix_server(path, connect)
        notify("READY=1")
        if isinstance(output, BenchStop):
            while not shutdown.is_set():  # an expired waiver ends the bench run (systemd: failed@)
                try:
                    await asyncio.wait_for(shutdown.wait(), 60)
                except TimeoutError:
                    if time.time() >= waiver["expires_utc"]:
                        raise SystemExit("guard waiver expired")
        else:
            await shutdown.wait()
    finally:
        if server is not None:
            server.close()
            await server.wait_closed()
            for task in clients:
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            path.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        output.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("/etc/zoe-ems"))
    parser.add_argument("--bench-gpio", action="store_true", help="log DO3 instead of claiming a real line")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run(args.config, args.bench_gpio))


if __name__ == "__main__":
    main()
