"""config · configver: versioned site.yaml + safety.yaml with draft / approved / applied and rollback.

Core cannot write /etc/zoe-ems (ProtectSystem=strict). An approved version is staged in
<database>/config-apply/; the root-only zoe-ems-config-apply.path unit validates it, installs it into
/etc/zoe-ems and restarts Core, which boots locked (MAINTENANCE) and recognises the version by hash.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import tempfile
import threading
from pathlib import Path
from time import time
from typing import Any

import yaml

from zoe_ems.config import load

FILES = ("site", "safety")
MAX_CHANGES = 40


def digest(text: str) -> str:
    """Same 12-hex short hash as config.fingerprint, so /etc files map back to a version."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def flatten(data: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(data, dict):
        return {prefix: data}
    flat: dict[str, Any] = {}
    for key, value in data.items():
        flat.update(flatten(value, f"{prefix}.{key}" if prefix else str(key)))
    return flat


def set_path(data: dict, path: str, value: Any) -> None:
    keys = path.split(".")
    for key in keys[:-1]:
        child = data.setdefault(key, {})
        if not isinstance(child, dict):
            raise ValueError(f"{path}: {key} is not a section")
        data = child
    data[keys[-1]] = value


def validate(site: dict, safety: dict) -> tuple[dict, dict]:
    """Run the exact Phase 1 schema on a copy (load() fills defaults); return the filled copies."""
    with tempfile.TemporaryDirectory() as directory:
        for name, data in (("site", site), ("safety", safety)):
            Path(directory, f"{name}.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        return load(Path(directory))


class ConfigVer:
    def __init__(self, database: Path, etc: Path):
        self.path = database / "config.db"
        self.etc = etc
        self.apply_dir = database / "config-apply"
        self.lock = threading.Lock()
        self.db: sqlite3.Connection | None = None
        self.applied: int | None = None  # version id matching /etc now; None = unmanaged edit

    # -- storage --------------------------------------------------------------------------------
    def open(self) -> list[tuple[str, dict]]:
        """Open config.db, import /etc on first use, find the running version. Returns audit events."""
        events: list[tuple[str, dict]] = []
        with self.lock:
            self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=1)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            with self.db:
                self.db.execute("""CREATE TABLE IF NOT EXISTS versions (
                    id INTEGER PRIMARY KEY, created REAL NOT NULL, author TEXT NOT NULL, note TEXT NOT NULL,
                    base INTEGER, status TEXT NOT NULL, approver TEXT, decided REAL, reason TEXT,
                    site TEXT NOT NULL, safety TEXT NOT NULL, site_sha TEXT NOT NULL, safety_sha TEXT NOT NULL,
                    changes TEXT NOT NULL, safety_changed INTEGER NOT NULL)""")
                self.db.execute("""CREATE TABLE IF NOT EXISTS users (
                    name TEXT PRIMARY KEY, role TEXT NOT NULL, salt BLOB NOT NULL, hash BLOB NOT NULL,
                    created REAL NOT NULL, disabled INTEGER NOT NULL DEFAULT 0)""")
            texts = {name: (self.etc / f"{name}.yaml").read_text(encoding="utf-8") for name in FILES}
            shas = {name: digest(text) for name, text in texts.items()}
            row = self.db.execute("SELECT id, status FROM versions WHERE site_sha=? AND safety_sha=? "
                                  "AND status IN ('approved','applied','superseded') ORDER BY id DESC LIMIT 1",
                                  (shas["site"], shas["safety"])).fetchone()
            first = self.db.execute("SELECT COUNT(*) FROM versions").fetchone()[0] == 0
            if row is None and first:
                with self.db:
                    cursor = self.db.execute(
                        "INSERT INTO versions (created, author, note, base, status, approver, decided, site, safety,"
                        " site_sha, safety_sha, changes, safety_changed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (time(), "system", "imported from /etc/zoe-ems", None, "applied", "system", time(),
                         texts["site"], texts["safety"], shas["site"], shas["safety"], "[]", 0))
                self.applied = cursor.lastrowid
                events.append(("config_imported", {"version": self.applied, **shas}))
            elif row is not None:
                self.applied = row[0]
                if row[1] != "applied":
                    with self.db:
                        self.db.execute("UPDATE versions SET status='superseded' WHERE status='applied'")
                        self.db.execute("UPDATE versions SET status='applied' WHERE id=?", (self.applied,))
                    events.append(("config_applied", {"version": self.applied, **shas}))
            else:
                self.applied = None
                events.append(("config_unmanaged", shas))
        return events

    def adopt(self, author: str, note: str) -> dict:
        """Root on the gateway: make the files running in /etc a new applied version (after a manual
        or deploy edit left the config unmanaged). Audited by the caller."""
        if not isinstance(note, str) or not 0 < len(note) <= 200:
            raise ValueError("note must be 1..200 characters")
        with self.lock:
            texts = {name: (self.etc / f"{name}.yaml").read_text(encoding="utf-8") for name in FILES}
            validate(*(yaml.safe_load(texts[name]) for name in FILES))
            shas = {name: digest(text) for name, text in texts.items()}
            with self.db:
                self.db.execute("UPDATE versions SET status='superseded' WHERE status='applied'")
                cursor = self.db.execute(
                    "INSERT INTO versions (created, author, note, base, status, approver, decided, site, safety,"
                    " site_sha, safety_sha, changes, safety_changed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (time(), author, note, self.applied, "applied", author, time(), texts["site"], texts["safety"],
                     shas["site"], shas["safety"], "[]", 0))
            self.applied = cursor.lastrowid
            return {"version": self.applied, **shas}

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None

    def _row(self, version: int) -> dict:
        self.db.row_factory = sqlite3.Row
        try:
            row = self.db.execute("SELECT * FROM versions WHERE id=?", (version,)).fetchone()
        finally:
            self.db.row_factory = None
        if row is None:
            raise ValueError("unknown config version")
        return dict(row)

    def _parsed(self, row: dict) -> tuple[dict, dict]:
        return yaml.safe_load(row["site"]), yaml.safe_load(row["safety"])

    # -- versions -------------------------------------------------------------------------------
    def draft(self, author: str, changes: Any, note: str, base: int | None = None) -> dict:
        """changes = [[file, "dotted.key", value], ...] applied on top of base (default: running)."""
        if not isinstance(changes, list) or not 0 < len(changes) <= MAX_CHANGES:
            raise ValueError(f"changes must be a list of 1..{MAX_CHANGES} [file, key, value]")
        if not isinstance(note, str) or not 0 < len(note) <= 200:
            raise ValueError("note must be 1..200 characters")
        with self.lock:
            base = self.applied if base is None else base
            if base is None:
                raise ValueError("running config is unmanaged: roll back to a version first")
            source = self._row(base)
            site, safety = self._parsed(source)
            known = {name: flatten(data) for name, data in zip(FILES, validate(*self._parsed(source)))}
            data = {"site": copy.deepcopy(site), "safety": copy.deepcopy(safety)}
            for change in changes:
                if not (isinstance(change, list) and len(change) == 3 and change[0] in FILES
                        and isinstance(change[1], str) and 0 < len(change[1]) <= 80):
                    raise ValueError("each change is [site|safety, dotted.key, value]")
                name, key, value = change
                if key == "version" or (key not in known[name] and not any(k.startswith(key + ".") for k in known[name])):
                    raise ValueError(f"{name}.{key} is not a known setting")
                set_path(data[name], key, value)
            return self._insert(author, note, base, data["site"], data["safety"], site, safety)

    def rollback(self, author: str, version: int, note: str) -> dict:
        """A draft whose content is an older version; it goes through approval like any draft."""
        with self.lock:
            target = self._row(version)
            if target["status"] not in ("applied", "superseded"):
                raise ValueError("only a version that has run before can be restored")
            current = self._row(self.applied) if self.applied is not None else None
            before = self._parsed(current) if current else ({}, {})
            return self._insert(author, note or f"rollback to v{version}", self.applied, *self._parsed(target), *before)

    def _insert(self, author: str, note: str, base: int | None, site: dict, safety: dict,
                old_site: dict, old_safety: dict) -> dict:
        filled = validate(copy.deepcopy(site), copy.deepcopy(safety))
        old = (flatten(old_site), flatten(old_safety))
        diff = []
        for name, new, previous in zip(FILES, (flatten(site), flatten(safety)), old):
            for key in sorted(set(new) | set(previous)):
                if new.get(key) != previous.get(key):
                    diff.append([name, key, previous.get(key), new.get(key)])
        if not diff:
            raise ValueError("draft does not change anything")
        texts = {"site": yaml.safe_dump(site, sort_keys=False, allow_unicode=True),
                 "safety": yaml.safe_dump(safety, sort_keys=False, allow_unicode=True)}
        safety_changed = any(item[0] == "safety" for item in diff)
        with self.db:
            cursor = self.db.execute(
                "INSERT INTO versions (created, author, note, base, status, site, safety, site_sha, safety_sha,"
                " changes, safety_changed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (time(), author, note, base, "draft", "", "", "", "", json.dumps(diff), int(safety_changed)))
            version = cursor.lastrowid
            header = f"# Managed by ZOE configver: v{version} ({note[:60]}). Change it through configapi.\n"
            final = {name: header + text for name, text in texts.items()}
            self.db.execute("UPDATE versions SET site=?, safety=?, site_sha=?, safety_sha=? WHERE id=?",
                            (final["site"], final["safety"], digest(final["site"]), digest(final["safety"]), version))
        del filled
        return {"version": version, "changes": diff, "safety_changed": safety_changed}

    def decide(self, version: int, approver: str, approve: bool, reason: str = "") -> dict:
        with self.lock:
            row = self._row(version)
            if row["status"] != "draft":
                raise ValueError(f"version {version} is {row['status']}, not a draft")
            status = "approved" if approve else "rejected"
            with self.db:
                self.db.execute("UPDATE versions SET status=?, approver=?, decided=?, reason=? WHERE id=?",
                                (status, approver, time(), reason[:200], version))
            return {"version": version, "status": status}

    def stage(self, version: int) -> dict:
        """Write an approved version for zoe-ems-config-apply. request.json is written last: the trigger."""
        with self.lock:
            row = self._row(version)
            if row["status"] != "approved":
                raise ValueError(f"version {version} is {row['status']}; only approved versions are applied")
            self.apply_dir.mkdir(mode=0o750, exist_ok=True)
            (self.apply_dir / "result.json").unlink(missing_ok=True)
            for name in FILES:
                temporary = self.apply_dir / f".{name}.yaml"
                temporary.write_text(row[name], encoding="utf-8")
                temporary.replace(self.apply_dir / f"{name}.yaml")
            request = {"version": version, "site_sha": row["site_sha"], "safety_sha": row["safety_sha"], "utc": time()}
            temporary = self.apply_dir / ".request.json"
            temporary.write_text(json.dumps(request), encoding="utf-8")
            temporary.replace(self.apply_dir / "request.json")
            return request

    def result(self) -> dict | None:
        """Failure report left by zoe-ems-config-apply (success restarts Core instead)."""
        path = self.apply_dir / "result.json"
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        path.unlink(missing_ok=True)
        return report if isinstance(report, dict) else {"error": "invalid result"}

    def listing(self, limit: int = 8) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT id, status, author, approver, note, safety_changed, created FROM versions "
                                   "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"version": r[0], "status": r[1], "author": r[2], "approver": r[3], "note": r[4][:60],
                 "safety": bool(r[5]), "utc": round(r[6])} for r in rows]

    def show(self, version: int) -> dict:
        with self.lock:
            row = self._row(version)
        changes = json.loads(row["changes"])
        return {"version": version, "status": row["status"], "author": row["author"], "approver": row["approver"],
                "note": row["note"], "base": row["base"], "reason": row["reason"],
                "safety_changed": bool(row["safety_changed"]), "changes": changes[:MAX_CHANGES],
                "truncated": len(changes) > MAX_CHANGES}

    def summary(self) -> dict:
        with self.lock:
            drafts = self.db.execute("SELECT COUNT(*) FROM versions WHERE status='draft'").fetchone()[0]
            approved = self.db.execute("SELECT COUNT(*) FROM versions WHERE status='approved'").fetchone()[0]
        return {"applied": self.applied, "managed": self.applied is not None, "drafts": drafts, "approved": approved}
