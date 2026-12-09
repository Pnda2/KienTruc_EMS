"""zoe-ems-failed@<unit> (M7): record a failed ZOE EMS unit and report it to Core's audit."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import syslog
import time
from pathlib import Path

from zoe_ems.cli import request


def main() -> None:
    unit = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    result = subprocess.run(["systemctl", "show", unit, "-p", "Result", "--value"], capture_output=True, text=True,
                            timeout=5).stdout.strip() or "unknown"
    record = {"unit": unit, "result": result, "utc": round(time.time())}
    syslog.openlog("zoe-ems-failed")
    syslog.syslog(syslog.LOG_CRIT, f"{unit} failed (result={result})")
    state = Path(os.environ.get("STATE_DIRECTORY", "/var/lib/zoe-ems-failed"))
    with open(state / "failures.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    if unit != "zoe-ems-core.service":
        try:
            asyncio.run(request(Path("/run/zoe-ems/core.sock"),
                                {"action": "unit_failed", "unit": unit, "result": result}))
        except (OSError, EOFError, ValueError, TimeoutError):
            pass


if __name__ == "__main__":
    main()
