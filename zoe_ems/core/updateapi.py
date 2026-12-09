"""Web "Cập nhật" tab (M6 over the web): Core authorizes, root installs.

Same split as configuration apply (M1): the Web (DynamicUser, no privileges) stores the uploaded .zpkg
in its own state directory, Core checks the session (admin) and that the PCS is stopped, then writes
<database>/update-apply/request.json. zoe-ems-update-apply.path starts the root oneshot
`python -m zoe_ems.update apply-request`, which checks the upload hash, verifies the signature, installs
into the inactive slot with health check and automatic rollback, and leaves result.json.

Actions (LocalApi, with the Web session token):
  update_status    viewer   slots, versions, trusted keys, pending request, last result, history
  update_begin     admin    pre-check before the Web accepts an upload (PCS stopped, nothing pending)
  update_stage     admin    {sha256, size}: request an install of the uploaded package
  update_rollback  admin    request a switch back to the other slot
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from time import time
from typing import Callable

SLOTS_ROOT = Path("/opt/zoe-ems")
UPDATE_STATE = Path("/var/lib/zoe-ems-update/state.json")
TRUST = Path("/etc/zoe-ems/trust")
MAX_PACKAGE = 32 * 1024 * 1024
SHA = re.compile(r"^[0-9a-f]{64}$")


class UpdateApi:
    ACTIONS = frozenset({"update_status", "update_begin", "update_stage", "update_rollback"})

    def __init__(self, database: Path, check: Callable[[object, str], tuple[str, str]],
                 audit: Callable[..., None], idle: Callable[[], bool], slots_root: Path = SLOTS_ROOT,
                 state_file: Path = UPDATE_STATE, trust: Path = TRUST):
        self.apply_dir = Path(database) / "update-apply"
        self.check, self.audit, self.idle = check, audit, idle
        self.slots_root, self.state_file, self.trust = slots_root, state_file, trust
        self._events: list[tuple[str, dict]] = []  # dispatch runs in a worker thread

    # -- helpers ---------------------------------------------------------------------------------
    def _read(self, path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def pending(self) -> dict | None:
        return self._read(self.apply_dir / "request.json")

    def _active(self) -> str | None:
        link = self.slots_root / "zoe_ems"
        return Path(os.readlink(link)).parts[-2] if link.is_symlink() else None

    def _version(self, slot: str) -> str | None:
        try:
            return (self.slots_root / "slots" / slot / "VERSION").read_text().strip()
        except OSError:
            return None

    def _ready(self) -> None:
        if self.pending() is not None:
            raise ValueError("an update request is already in progress")
        if not self.idle():
            raise ValueError("update only while the PCS is stopped and not enabled (STOP, MAINTENANCE)")

    def _request(self, **fields) -> dict:
        self.apply_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
        (self.apply_dir / "result.json").unlink(missing_ok=True)
        request = {**fields, "utc": time()}
        temporary = self.apply_dir / ".request.json"
        temporary.write_text(json.dumps(request), encoding="utf-8")
        temporary.replace(self.apply_dir / "request.json")  # written last: the trigger
        return request

    # -- dispatch --------------------------------------------------------------------------------
    def dispatch(self, action: str, request: dict) -> dict:
        if action == "update_status":
            self.check(request.get("token"), "viewer")
            active = self._active()
            trusted = sorted(p.stem for p in self.trust.glob("*.pem")) if self.trust.is_dir() else []
            history = (self._read(self.state_file) or {}).get("history", [])[-8:]
            return {"active": active, "slots": {s: self._version(s) for s in ("a", "b")}, "trusted_keys": trusted,
                    "pending": self.pending(), "result": self._read(self.apply_dir / "result.json"),
                    "history": history, "idle": self.idle(), "max_bytes": MAX_PACKAGE}
        who, _ = self.check(request.get("token"), "admin")
        if action == "update_begin":
            self._ready()
            return {"max_bytes": MAX_PACKAGE}
        if action == "update_stage":
            sha, size = request.get("sha256"), request.get("size")
            if not isinstance(sha, str) or not SHA.match(sha) or type(size) is not int or not 0 < size <= MAX_PACKAGE:
                raise ValueError("sha256 and size of the uploaded package required")
            self._ready()
            self._request(action="install", sha256=sha, size=size, by=who)
            self._events.append(("update_requested", dict(action="install", by=who, sha256=sha[:16], size=size)))
            return {"status": "install requested: services restart, Web reconnects in about a minute"}
        if action == "update_rollback":
            active = self._active()
            other = "b" if active == "a" else "a"
            if active is None or self._version(other) is None:
                raise ValueError("no other slot to roll back to")
            self._ready()
            self._request(action="rollback", by=who)
            self._events.append(("update_requested", dict(action="rollback", by=who, to_slot=other)))
            return {"status": f"rollback to slot {other} requested"}
        raise ValueError("unknown action")

    async def handle(self, action: str, request: dict) -> dict:
        try:
            return await asyncio.to_thread(self.dispatch, action, request)
        finally:
            events, self._events = self._events, []
            for kind, details in events:
                self.audit(kind, **details)

    def poll_result(self) -> None:
        """Audit the root helper's result once (Core may have been restarted in between)."""
        path = self.apply_dir / "result.json"
        result = self._read(path)
        if result is None or result.get("audited"):
            return
        self.audit("update_result", ok=bool(result.get("ok")), action=result.get("action"),
                   message=str(result.get("message"))[:200])
        try:  # mark as reported so a later Core restart does not audit it again
            temporary = self.apply_dir / ".result.json"
            temporary.write_text(json.dumps({**result, "audited": True}), encoding="utf-8")
            temporary.replace(path)
        except OSError:
            pass
