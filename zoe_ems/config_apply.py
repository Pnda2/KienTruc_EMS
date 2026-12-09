"""zoe-ems-config-apply (root, oneshot, started by zoe-ems-config-apply.path).

Installs a version that configapi approved and Core staged in <database>/config-apply/:
check the hashes in request.json, validate with the Phase 1 schema, install both files into
/etc/zoe-ems atomically (0640 root:zoe-ems), keep the previous files as .prev, restart Core.
On any error nothing is installed, result.json explains why, and Core keeps running.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
import subprocess
import sys
from pathlib import Path

from zoe_ems.config import load
from zoe_ems.core.configver import FILES, digest


def apply(staging: Path, etc: Path, restart: bool = True) -> dict:
    request = json.loads((staging / "request.json").read_text(encoding="utf-8"))
    texts = {name: (staging / f"{name}.yaml").read_text(encoding="utf-8") for name in FILES}
    for name in FILES:
        if digest(texts[name]) != request.get(f"{name}_sha"):
            raise ValueError(f"{name}.yaml does not match the approved hash")
    load(staging)
    group = grp.getgrnam("zoe-ems").gr_gid
    for name in FILES:
        target = etc / f"{name}.yaml"
        if target.exists():
            os.replace(target, etc / f"{name}.yaml.prev")
        temporary = etc / f".{name}.yaml.new"
        temporary.write_text(texts[name], encoding="utf-8")
        os.chown(temporary, 0, group)
        temporary.chmod(0o640)
        os.replace(temporary, target)
    for name in (*(f"{n}.yaml" for n in FILES), "request.json"):
        (staging / name).unlink(missing_ok=True)
    if restart:
        subprocess.run(["systemctl", "restart", "zoe-ems-core.service"], check=True, timeout=30)
    return {"version": request.get("version"), "ok": True}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--staging", type=Path, default=Path("/var/lib/zoe-ems/config-apply"))
    parser.add_argument("--etc", type=Path, default=Path("/etc/zoe-ems"))
    args = parser.parse_args()
    if not (args.staging / "request.json").exists():
        return
    try:
        print(json.dumps(apply(args.staging, args.etc)))
    except Exception as exc:  # noqa: BLE001 - every failure must be reported to Core
        (args.staging / "request.json").unlink(missing_ok=True)
        (args.staging / "result.json").write_text(json.dumps({"ok": False, "error": str(exc)}), encoding="utf-8")
        print(f"config apply failed: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
