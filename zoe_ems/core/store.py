"""Bounded writer with a replayable state-to-audit outbox."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import time
from typing import Any, Callable
from uuid import uuid4


# High-volume, low-value audit kinds; protection events (fault, mode, enable, lease, boot) are kept longer.
ROUTINE_KINDS = frozenset({"pcs_result", "manual_request", "manual_rejected", "operator", "lease_renewed",
                           "stop_requested", "enable_requested", "derate"})


class Store:
    def __init__(self, directory: Path):
        self.directory = directory
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self.pending: asyncio.Queue = asyncio.Queue(maxsize=128)
        self.failed: str | None = None
        self.on_failure: Callable[[str], None] = lambda _: None
        # Read-only view of recent events for status; the database stays the record.
        self.recent: deque[dict] = deque(maxlen=50)

    def _connect(self, name: str) -> sqlite3.Connection:
        db = sqlite3.connect(self.directory / name, timeout=.5)
        try:
            journal = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if journal.lower() != "wal":
                raise sqlite3.OperationalError(f"{name} did not enter WAL mode")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA cache_size=-2048")
            # WAL file is truncated back to this size after each checkpoint (SD card space and wear).
            db.execute("PRAGMA journal_size_limit=4194304")
        except BaseException:
            db.close()
            raise
        return db

    def _open(self) -> dict[str, Any]:
        self.directory.mkdir(parents=True, exist_ok=True)
        self.state = self._connect("state.db")
        self.audit = self._connect("audit.db")
        with self.state:
            self.state.execute("CREATE TABLE IF NOT EXISTS recovery (id INTEGER PRIMARY KEY CHECK(id=1), snapshot TEXT NOT NULL)")
            self.state.execute("CREATE TABLE IF NOT EXISTS outbox (seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE NOT NULL, utc REAL NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL)")
        with self.audit:
            self.audit.execute("CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, utc REAL NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL)")
            self.audit.execute("CREATE INDEX IF NOT EXISTS events_utc ON events(utc)")
        self._replay()
        row = self.state.execute("SELECT snapshot FROM recovery WHERE id=1").fetchone()
        state = json.loads(row[0]) if row else {}
        if not isinstance(state, dict) or state.get("fault") is not None and not isinstance(state["fault"], str):
            raise ValueError("invalid persisted recovery state")
        return state

    def _replay(self) -> None:
        while rows := self.state.execute("SELECT seq,event_id,utc,kind,payload FROM outbox ORDER BY seq LIMIT 64").fetchall():
            with self.audit:
                self.audit.executemany("INSERT OR IGNORE INTO events VALUES (?,?,?,?)", [row[1:] for row in rows])
            with self.state:
                self.state.execute("DELETE FROM outbox WHERE seq <= ?", (rows[-1][0],))

    async def open(self) -> dict[str, Any]:
        return await asyncio.get_running_loop().run_in_executor(self.executor, self._open)

    def _commit(self, kind: str, payload: dict, recovery: dict | None) -> None:
        with self.state:
            if recovery is not None:
                self.state.execute("INSERT OR REPLACE INTO recovery VALUES (1,?)", (json.dumps(recovery),))
            self.state.execute("INSERT INTO outbox (event_id,utc,kind,payload) VALUES (?,?,?,?)",
                               (uuid4().hex, time(), kind, json.dumps(payload, allow_nan=False)))
        self._replay()

    def _maintain(self, retention: dict) -> dict:
        """Delete expired audit rows, routine kinds first, then checkpoint and shrink both WAL files."""
        now = time()
        routine = tuple(ROUTINE_KINDS)
        marks = ",".join("?" * len(routine))
        with self.audit:
            removed = self.audit.execute(f"DELETE FROM events WHERE kind IN ({marks}) AND utc < ?",
                                         (*routine, now - retention["routine_days"] * 86400)).rowcount
            removed += self.audit.execute("DELETE FROM events WHERE utc < ?",
                                          (now - retention["keep_days"] * 86400,)).rowcount
            rows = self.audit.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            excess = rows - retention["max_rows"]
            if excess > 0:
                removed += self.audit.execute(
                    f"DELETE FROM events WHERE event_id IN (SELECT event_id FROM events WHERE kind IN ({marks}) "
                    "ORDER BY utc LIMIT ?)", (*routine, excess)).rowcount
                rows = self.audit.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        for db in (self.audit, self.state):
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"audit_rows": rows, "audit_removed": removed}

    async def maintain(self, retention: dict) -> dict:
        return await asyncio.get_running_loop().run_in_executor(self.executor, self._maintain, retention)

    def _fail(self, message: str) -> None:
        if self.failed is None:
            self.failed = message
            self.on_failure(message)

    def record(self, kind: str, payload: dict, recovery: dict | None = None) -> None:
        self.recent.append({"utc": time(), "kind": kind, **payload})
        if self.failed:
            return
        try:
            self.pending.put_nowait((kind, payload, recovery))
        except asyncio.QueueFull:
            self._fail("audit queue exhausted")

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while (item := await self.pending.get()) is not None:
            try:
                await loop.run_in_executor(self.executor, self._commit, *item)
            except (OSError, sqlite3.Error, ValueError) as exc:
                self._fail(str(exc))
            finally:
                self.pending.task_done()

    def _close(self) -> None:
        for name in ("audit", "state"):
            if connection := getattr(self, name, None):
                connection.close()

    async def close(self, worker: asyncio.Task | None) -> None:
        if worker is not None and not worker.done():
            await self.pending.put(None)
            await worker
        await asyncio.get_running_loop().run_in_executor(self.executor, self._close)
        self.executor.shutdown()
