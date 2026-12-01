"""On-disk job event journal and workflow read models."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from threading import Lock
from time import monotonic
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS graphs (
    version TEXT PRIMARY KEY, topology TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, version TEXT NOT NULL,
    started_at TEXT NOT NULL, ended_at TEXT, trigger TEXT NOT NULL,
    status TEXT NOT NULL, trace_url TEXT, trace_status TEXT
);
CREATE INDEX IF NOT EXISTS runs_job ON runs(job_id, started_at);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, run_id TEXT NOT NULL,
    at TEXT NOT NULL, kind TEXT NOT NULL, level TEXT NOT NULL, node TEXT, task_id TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id, id);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
"""


def now() -> str:
    """Return a sortable UTC timestamp."""
    return datetime.now(timezone.utc).isoformat()


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _event(row: sqlite3.Row) -> dict:
    event = dict(row)
    event["data"] = json.loads(event["data"])
    return event


class JobJournal:
    """Persist each event before it becomes visible to a reader."""

    def __init__(self, path: Path, retention_days: int) -> None:
        self.path = path
        self.retention_days = max(1, retention_days)
        self._next_prune = 0.0
        self._prune_lock = Lock()

    @contextmanager
    def connect(self, *, snapshot: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.2)) as db, db:
            db.row_factory = sqlite3.Row
            if snapshot:
                db.execute("BEGIN")
            yield db

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @staticmethod
    def _append(db: sqlite3.Connection, event: dict) -> None:
        db.execute(
            """INSERT INTO events (job_id, run_id, at, kind, level, node, task_id, data)
               VALUES (:job_id, :run_id, :at, :kind, :level, :node, :task_id, :data)""",
            {**event, "data": _json(event["data"])},
        )

    def begin(self, event: dict, topology: dict, trigger: str) -> None:
        encoded = _json(topology)
        version = hashlib.sha256(encoded.encode()).hexdigest()[:16]
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO graphs VALUES (?, ?)", (version, encoded))
            db.execute(
                """INSERT INTO runs (run_id, job_id, version, started_at, trigger, status)
                   VALUES (?, ?, ?, ?, ?, 'running')""",
                (event["run_id"], event["job_id"], version, event["at"], trigger),
            )
            self._append(db, event)

    def append(self, event: dict) -> None:
        with self.connect() as db:
            self._append(db, event)

    def finish(self, event: dict, status: str, trace_pending: bool) -> None:
        with self.connect() as db:
            self._append(db, event)
            db.execute(
                "UPDATE runs SET ended_at = ?, status = ?, trace_status = ? WHERE run_id = ?",
                (event["at"], status, "pending" if trace_pending else None, event["run_id"]),
            )

    def record_trace(self, run_id: str, url: str | None) -> None:
        with self.connect() as db:
            db.execute(
                "UPDATE runs SET trace_url = ?, trace_status = ? WHERE run_id = ?",
                (url, "ready" if url else "unavailable", run_id),
            )

    def prune_if_due(self) -> None:
        with self._prune_lock:
            if monotonic() >= self._next_prune:
                self._prune()
                self._next_prune = monotonic() + 86400

    def _prune(self) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.retention_days)).isoformat()
        with self.connect() as db:
            db.execute("DELETE FROM runs WHERE coalesce(ended_at, started_at) < ?", (cutoff,))
            db.execute("DELETE FROM events WHERE run_id NOT IN (SELECT run_id FROM runs)")
            db.execute("DELETE FROM graphs WHERE version NOT IN (SELECT version FROM runs)")

    def has_job(self, job_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM runs WHERE job_id = ? LIMIT 1", (job_id,)).fetchone() is not None

    def events(
        self, job_id: str, *, limit: int, before: int | None = None, node: str | None = None,
        level: str | None = None, run_id: str | None = None,
    ) -> dict:
        conditions = ["job_id = ?"]
        params: list = [job_id]
        for column, value in (("node", node), ("level", level), ("run_id", run_id)):
            if value is not None:
                conditions.append(f"{column} = ?")
                params.append(value)
        if before is not None:
            conditions.append("id < ?")
            params.append(before)
        where = " AND ".join(conditions)
        with self.connect(snapshot=True) as db:
            high = db.execute(
                "SELECT coalesce(max(id), 0) FROM events WHERE job_id = ?", (job_id,),
            ).fetchone()[0]
            rows = db.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ?", (*params, limit + 1),
            ).fetchall()
        items = [_event(row) for row in rows[:limit]]
        return {
            "events": items, "high_watermark": high,
            "next_before": items[-1]["id"] if len(rows) > limit else None,
        }

    def tail(self, job_id: str, after: int, limit: int) -> tuple[list[dict], dict | None]:
        with self.connect(snapshot=True) as db:
            rows = db.execute(
                "SELECT * FROM events WHERE job_id = ? AND id > ? ORDER BY id LIMIT ?",
                (job_id, after, limit),
            ).fetchall()
            latest = db.execute(
                "SELECT run_id, status FROM runs WHERE job_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        return [_event(row) for row in rows], dict(latest) if latest else None

    def workflow(self, job_id: str) -> dict:
        with self.connect(snapshot=True) as db:
            runs = [dict(row) for row in db.execute(
                "SELECT * FROM runs WHERE job_id = ? ORDER BY started_at, rowid", (job_id,),
            )]
            graphs = {
                row["version"]: json.loads(row["topology"])
                for row in db.execute(
                    "SELECT * FROM graphs WHERE version IN (SELECT version FROM runs WHERE job_id = ?)",
                    (job_id,),
                )
            }
            events = [_event(row) for row in db.execute(
                """SELECT * FROM events WHERE job_id = ?
                   AND kind IN ('node_started', 'node_completed', 'node_failed', 'node_paused', 'edge_taken')
                   ORDER BY id""", (job_id,),
            )]
        by_run = {run["run_id"]: run for run in runs}
        attempts: dict[tuple[str, str], dict] = {}
        for run in runs:
            run["attempts"] = []
            run["taken_edges"] = []
        for event in events:
            run = by_run[event["run_id"]]
            data = event["data"]
            if event["kind"] == "edge_taken":
                if data not in run["taken_edges"]:
                    run["taken_edges"].append(data)
                continue
            key = (event["run_id"], event["task_id"])
            if event["kind"] == "node_started":
                attempt = {
                    "task_id": event["task_id"], "node": event["node"], "started_at": event["at"],
                    "ended_at": None, "duration_ms": None, "status": "running",
                }
                attempts[key] = attempt
                run["attempts"].append(attempt)
            elif key in attempts:
                attempts[key].update(
                    ended_at=event["at"], duration_ms=data["duration_ms"],
                    status=event["kind"].removeprefix("node_"),
                )
        return {"graphs": graphs, "runs": runs}
