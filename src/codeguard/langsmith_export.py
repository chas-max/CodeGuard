"""Optional LangSmith exporter for already projected job metrics."""
from __future__ import annotations

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import BoundedSemaphore, Lock
from urllib.parse import urlparse
from uuid import UUID

from langsmith import Client, RunTree
from urllib3.util import Retry

from .config import Settings
from .job_journal import JobJournal

logger = logging.getLogger(__name__)


class LangSmithExporter:
    """Upload closed runs off the review thread, with bounded backpressure."""

    def __init__(self, journal: JobJournal, settings: Settings) -> None:
        self.journal = journal
        self.settings = settings
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="codeguard-langsmith")
        self._slots = BoundedSemaphore(8)
        self._lock = Lock()
        self._pending: set[str] = set()

    @classmethod
    def configured(cls, journal: JobJournal, settings: Settings) -> LangSmithExporter | None:
        if not settings.langsmith_enabled:
            return None
        try:
            endpoint = urlparse(settings.langsmith_endpoint)
            valid_url = endpoint.scheme == "https" and endpoint.hostname and not endpoint.username and not endpoint.password
        except ValueError:
            valid_url = False
        if not (settings.langsmith_api_key and settings.langsmith_project and valid_url):
            logger.warning("LangSmith export requires a key, project, and HTTPS endpoint")
            return None
        return cls(journal, settings)

    def pending(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._pending

    def reserve(self, run_id: str) -> bool:
        if not self._slots.acquire(blocking=False):
            logger.warning("LangSmith export queue is full")
            return False
        with self._lock:
            self._pending.add(run_id)
        return True

    def discard(self, run_id: str) -> None:
        with self._lock:
            self._pending.remove(run_id)
        self._slots.release()

    def submit(self, run_id: str) -> None:
        try:
            self._executor.submit(self._upload, run_id)
        except RuntimeError:
            self._complete(run_id, None)

    def close(self) -> None:
        self._executor.shutdown(wait=False)

    def _complete(self, run_id: str, url: str | None) -> None:
        try:
            self.journal.record_trace(run_id, url)
        except (OSError, sqlite3.Error):
            logger.warning("Could not persist LangSmith export status")
        finally:
            self.discard(run_id)

    def _upload(self, run_id: str) -> None:
        url = None
        client = None
        try:
            settings = self.settings
            client = Client(
                api_url=settings.langsmith_endpoint, api_key=settings.langsmith_api_key,
                auto_batch_tracing=False, timeout_ms=(2000, 4000), retry_config=Retry(total=0),
                hide_inputs=True, hide_outputs=True, hide_metadata=False, omit_traced_runtime_info=True,
                tracing_sampling_rate=1, tracing_mode="langsmith",
            )
            root = self._tree(client, run_id)
            root.post(exclude_child_runs=False)
            candidate = root.get_url()
            if urlparse(candidate).scheme == "https":
                url = candidate
        except Exception:
            logger.warning("LangSmith metrics export failed")
        finally:
            try:
                if client is not None:
                    client.close()
            finally:
                self._complete(run_id, url)

    def _tree(self, client: Client, run_id: str) -> RunTree:
        with self.journal.connect(snapshot=True) as db:
            run = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            events = db.execute(
                """SELECT node, task_id, kind, at, data
                   FROM events WHERE run_id = ? AND kind <> 'edge_taken' ORDER BY id""", (run_id,)
            ).fetchall()
        root_data = json.loads(events[-1]["data"])
        root = RunTree(
            id=UUID(run_id), name=f"CodeGuard {run['trigger']}", run_type="chain",
            project_name=self.settings.langsmith_project, ls_client=client,
            start_time=datetime.fromisoformat(run["started_at"]),
            end_time=datetime.fromisoformat(run["ended_at"]), inputs={}, outputs={},
            error=root_data.get("error_category"),
            extra={"metadata": {"job_id": run["job_id"], "run_id": run_id, "status": run["status"]}},
        )
        starts = {}
        for event in events:
            if event["kind"] == "node_started":
                starts[event["task_id"]] = event["at"]
            elif event["kind"].startswith("node_") and event["task_id"] in starts:
                data = json.loads(event["data"])
                root.create_child(
                    event["node"], inputs={}, outputs={}, start_time=datetime.fromisoformat(starts[event["task_id"]]),
                    end_time=datetime.fromisoformat(event["at"]), error=data.get("error_category"),
                    extra={"metadata": {**data, "status": event["kind"].removeprefix("node_")}},
                )
        return root
