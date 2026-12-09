"""API · configapi: users, sessions, four-eyes approval and the protection lock for configuration.

Rules
- Roles: viewer < operator < engineer < admin.
- Draft / rollback: engineer or admin.
- Approve / reject: engineer or admin, and never the author of the draft (four eyes).
- Protection lock: a draft that changes safety.yaml can only be approved by an admin.
- Apply: engineer or admin, only while the PCS is stopped and not enabled; Enable is refused
  until the new version runs (Core restarts into MAINTENANCE).
- The first admin is created from the local socket by root (sudo CLI); later users by an admin.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from time import monotonic, time
from typing import Callable

from .configver import ConfigVer

ROLES = {"viewer": 0, "operator": 1, "engineer": 2, "admin": 3}
SESSION_S = 8 * 3600
LOCKOUT_FAILURES, LOCKOUT_S = 5, 60
NAME = re.compile(r"^[a-z][a-z0-9_.-]{1,31}$")


def hash_password(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


class ConfigApi:
    ACTIONS = frozenset({"login", "logout", "whoami", "users", "user_add", "user_disable", "user_password", "config_list",
                         "config_show", "config_draft", "config_rollback", "config_approve", "config_reject",
                         "config_apply", "config_adopt"})

    def __init__(self, configver: ConfigVer, audit: Callable[..., None], idle: Callable[[], bool]):
        self.configver, self.audit, self.idle = configver, audit, idle
        self.sessions: dict[str, tuple[str, str, float]] = {}
        self.failures: dict[str, tuple[int, float]] = {}
        self.apply_pending: int | None = None
        # dispatch() runs in a worker thread; audit records are queued and emitted on the event loop.
        self._events: list[tuple[str, dict]] = []

    def _emit(self, kind: str, **details: object) -> None:
        self._events.append((kind, details))

    # -- users ----------------------------------------------------------------------------------
    def _user(self, name: str) -> tuple | None:
        with self.configver.lock:
            return self.configver.db.execute("SELECT name, role, salt, hash, disabled FROM users WHERE name=?",
                                             (name,)).fetchone()

    def _session(self, request: dict, minimum: str) -> tuple[str, str]:
        return self.check(request.get("token"), minimum)

    def check(self, token: object, minimum: str) -> tuple[str, str]:
        """Non-blocking session lookup; LocalApi uses it to authorize Web control actions."""
        session = self.sessions.get(token) if isinstance(token, str) else None
        if session is None or session[2] <= monotonic():
            self.sessions.pop(token, None) if isinstance(token, str) else None
            raise ValueError("login required")
        name, role, _ = session
        if ROLES[role] < ROLES[minimum]:
            raise ValueError(f"role {minimum} or higher required")
        return name, role

    def _login(self, request: dict) -> dict:
        name, password = request.get("user"), request.get("password")
        if not isinstance(name, str) or not isinstance(password, str) or len(password) > 128:
            raise ValueError("user and password required")
        count, until = self.failures.get(name, (0, 0.0))
        if monotonic() >= until:
            count = 0
        if count >= LOCKOUT_FAILURES:
            raise ValueError("too many failed logins, wait a minute")
        row = self._user(name)
        salt = row[2] if row else b"0" * 16
        ok = hmac.compare_digest(hash_password(password, salt), row[3] if row else b"")
        if not ok or row[4]:
            self.failures[name] = (count + 1, monotonic() + LOCKOUT_S)
            self._emit("login_failed", user=name[:32])
            raise ValueError("invalid user or password")
        self.failures.pop(name, None)
        token = secrets.token_hex(16)
        self.sessions = {key: value for key, value in self.sessions.items() if value[2] > monotonic()}
        self.sessions[token] = (row[0], row[1], monotonic() + SESSION_S)
        self._emit("login", user=row[0], role=row[1])
        return {"token": token, "user": row[0], "role": row[1], "expires_s": SESSION_S}

    def _user_add(self, request: dict, actor_uid: int) -> dict:
        with self.configver.lock:
            existing = self.configver.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if actor_uid == 0 and request.get("token") is None:
            by = "root"  # local sudo on the gateway: bootstrap and recovery
        else:
            by, _ = self._session(request, "admin")
        name, role, password = request.get("user"), request.get("role"), request.get("password")
        if not isinstance(name, str) or not NAME.match(name):
            raise ValueError("user name: 2-32 of a-z 0-9 _ . - starting with a letter")
        if role not in ROLES:
            raise ValueError("role must be viewer, operator, engineer or admin")
        if not isinstance(password, str) or not 8 <= len(password) <= 128:
            raise ValueError("password must be 8-128 characters")
        if existing == 0 and role != "admin":
            raise ValueError("the first user must be an admin")
        salt = os.urandom(16)
        try:
            with self.configver.lock, self.configver.db:
                self.configver.db.execute("INSERT INTO users (name, role, salt, hash, created) VALUES (?,?,?,?,?)",
                                          (name, role, salt, hash_password(password, salt), time()))
        except sqlite3.IntegrityError:
            raise ValueError("user already exists") from None
        self._emit("user_added", user=name, role=role, by=by)
        return {"user": name, "role": role}

    # -- dispatch -------------------------------------------------------------------------------
    def dispatch(self, action: str, request: dict, actor_uid: int) -> dict:
        """Blocking (scrypt, SQLite): LocalApi runs it in a worker thread."""
        configver = self.configver
        if action == "login":
            return self._login(request)
        if action == "user_add":
            return self._user_add(request, actor_uid)
        if action == "logout":
            self.sessions.pop(request.get("token"), None)
            return {}
        if action == "whoami":
            name, role = self._session(request, "viewer")
            return {"user": name, "role": role}
        if action == "users":
            self._session(request, "admin")
            with configver.lock:
                rows = configver.db.execute("SELECT name, role, disabled FROM users ORDER BY name").fetchall()
            return {"users": [{"user": r[0], "role": r[1], "disabled": bool(r[2])} for r in rows[:50]]}
        if action == "user_disable":
            by, _ = self._session(request, "admin")
            name = request.get("user")
            if name == by:
                raise ValueError("an admin cannot disable itself")
            with configver.lock, configver.db:
                changed = configver.db.execute("UPDATE users SET disabled=1 WHERE name=?", (name,)).rowcount
            if not changed:
                raise ValueError("unknown user")
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] != name}
            self._emit("user_disabled", user=name, by=by)
            return {}
        if action == "user_password":
            # Yourself (with the old password) or an admin for anyone; root on the gateway for recovery.
            name, password = request.get("user"), request.get("password")
            if actor_uid == 0 and request.get("token") is None:
                by = "root"
            else:
                by, role = self._session(request, "viewer")
                if name != by and role != "admin":
                    raise ValueError("only an admin can set another user's password")
            if not isinstance(password, str) or not 8 <= len(password) <= 128:
                raise ValueError("password must be 8-128 characters")
            salt = os.urandom(16)
            with configver.lock, configver.db:
                changed = configver.db.execute("UPDATE users SET salt=?, hash=? WHERE name=?",
                                               (salt, hash_password(password, salt), name)).rowcount
            if not changed:
                raise ValueError("unknown user")
            self.sessions = {k: v for k, v in self.sessions.items() if v[0] != name}
            self._emit("user_password_set", user=name, by=by)
            return {}
        if action == "config_adopt":  # root on the gateway only (deploy --bench-config, manual repair)
            if actor_uid != 0 or request.get("token") is not None:
                raise ValueError("config_adopt is reserved for root on the gateway")
            result = configver.adopt("root", request.get("note"))
            self._emit("config_adopted", **result)
            return result
        if action == "config_list":
            self._session(request, "viewer")
            return {"versions": configver.listing(), **configver.summary(), "apply_pending": self.apply_pending}
        if action == "config_show":
            self._session(request, "viewer")
            return configver.show(self._version(request))
        if action == "config_draft":
            author, _ = self._session(request, "engineer")
            base = request.get("base")
            result = configver.draft(author, request.get("changes"), request.get("note"),
                                     None if base is None else self._version({"version": base}))
            self._emit("config_draft", version=result["version"], author=author,
                       safety_changed=result["safety_changed"], changes=len(result["changes"]))
            return result
        if action == "config_rollback":
            author, _ = self._session(request, "engineer")
            note = request.get("note") or ""
            if not isinstance(note, str) or len(note) > 200:
                raise ValueError("note must be at most 200 characters")
            result = configver.rollback(author, self._version(request), note)
            self._emit("config_draft", version=result["version"], author=author, rollback_to=request["version"],
                       safety_changed=result["safety_changed"], changes=len(result["changes"]))
            return result
        if action in ("config_approve", "config_reject"):
            approver, role = self._session(request, "engineer")
            version = self._version(request)
            draft = configver.show(version)
            if draft["author"] == approver:
                raise ValueError("four-eyes rule: the author cannot approve or reject their own draft")
            approve = action == "config_approve"
            if approve and draft["safety_changed"] and role != "admin":
                raise ValueError("protection lock: safety.yaml changes need an admin approval")
            reason = request.get("reason") or ""
            if not isinstance(reason, str):
                raise ValueError("reason must be text")
            result = configver.decide(version, approver, approve, reason)
            self._emit("config_approved" if approve else "config_rejected", version=version, approver=approver,
                       author=draft["author"], safety_changed=draft["safety_changed"])
            return result
        if action == "config_apply":
            who, _ = self._session(request, "engineer")
            if self.apply_pending is not None:
                raise ValueError(f"version {self.apply_pending} is already being applied")
            if not self.idle():
                raise ValueError("apply only while the PCS is stopped and not enabled")
            version = self._version(request)
            request_file = configver.stage(version)
            self.apply_pending = version
            self._emit("config_apply_requested", version=version, by=who,
                       site_sha=request_file["site_sha"], safety_sha=request_file["safety_sha"])
            return {"version": version, "status": "apply requested: Core restarts into MAINTENANCE"}
        raise ValueError("unknown action")

    @staticmethod
    def _version(request: dict) -> int:
        version = request.get("version")
        if type(version) is not int or version < 1:
            raise ValueError("version must be a positive integer")
        return version

    def poll_result(self) -> None:
        """Called periodically: a failed apply leaves result.json and Core keeps running the old version."""
        if self.apply_pending is None:
            return
        report = self.configver.result()
        if report is not None:
            self.audit("config_apply_failed", version=self.apply_pending, error=str(report.get("error"))[:200])
            self.apply_pending = None

    async def handle(self, action: str, request: dict, actor_uid: int) -> dict:
        try:
            return await asyncio.to_thread(self.dispatch, action, request, actor_uid)
        finally:
            events, self._events = self._events, []
            for kind, details in events:
                self.audit(kind, **details)
