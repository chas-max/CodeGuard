"""Project LangGraph runtime events into safe job telemetry."""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .job_journal import JobJournal, now
from .llm import PRICE_PER_1K_CNY, ROLE_MODELS
from .models import SandboxStatus

logger = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_MODEL_NAMES = {"gpt-4o", "gpt-4o-mini", *PRICE_PER_1K_CNY, *(model for _, model in ROLE_MODELS.values())}
_TOOL_NAMES = frozenset(
    "read_file list_dir grep related_files ast_symbols find_symbol_usages diff_base_head get_pr_metadata "
    "inspect_tests query_findings check_patch_guard search_procedural_memory run_tests run_check "
    "run_command edit_file apply_patch write_file".split()
)
_TOOL_STATUSES = frozenset({"ok", "failed", "timeout", "denied", "invalid_args", "infra_error"})
_SANDBOX_STATUSES = {status.value for status in SandboxStatus}
_ERROR_CATEGORIES = {
    "TimeoutError": "timeout", "LLMTimeoutError": "timeout", "RateLimitError": "rate_limit",
    "GraphRecursionError": "recursion_limit", "ValidationError": "validation",
    "GitHubError": "github", "SandboxError": "sandbox", "ConfigError": "configuration",
}


def valid_identifier(value: str) -> bool:
    return bool(_IDENTIFIER.fullmatch(value))


def error_category(error: object) -> str:
    """Use only a known class prefix, including for stringified LangGraph errors."""
    name = type(error).__name__ if not isinstance(error, str) else re.split(r"[:(\s]", error, maxsplit=1)[0]
    return _ERROR_CATEGORIES.get(name, "execution_error")


def topology(graph: Any) -> dict:
    """Export readable node IDs and structural edges only."""
    drawable = graph.get_graph()
    return {
        "nodes": [{"id": node} for node in sorted(drawable.nodes)],
        "edges": sorted(
            ({"source": edge.source, "target": edge.target, "conditional": bool(edge.conditional)}
             for edge in drawable.edges),
            key=lambda edge: (edge["source"], edge["target"], edge["conditional"]),
        ),
    }


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def summaries(result: object) -> dict:
    """Select fields from node deltas without retaining tool I/O or free text."""
    if not isinstance(result, dict):
        return {}
    data: dict = {}
    models = [
        {
            "model": item["model"] if isinstance(item.get("model"), str) and item["model"] in _MODEL_NAMES
            else "other",
            "input_tokens": _count(item.get("input_tokens")),
            "output_tokens": _count(item.get("output_tokens")),
        }
        for item in result.get("budget_events") or [] if isinstance(item, dict)
    ]
    tools = [
        {
            "tool": item["tool"] if isinstance(item.get("tool"), str) and item["tool"] in _TOOL_NAMES else "other",
            "status": item["status"] if isinstance(item.get("status"), str) and item["status"] in _TOOL_STATUSES
            else "unknown",
            "duration_ms": _count(item.get("duration_ms")),
        }
        for item in result.get("tool_events") or [] if isinstance(item, dict)
    ]
    if models:
        data["models"] = models
    if tools:
        data["tools"] = tools
    report = result.get("validation_report")
    if isinstance(report, dict) and isinstance(report.get("status"), str) and report["status"] in _SANDBOX_STATUSES:
        data["sandbox_status"] = report["status"]
    return data


class RunObserver:
    """Record a single invocation, including one approval-resume segment."""

    def __init__(self, journal: JobJournal, job_id: str, *, resumed: bool) -> None:
        self.journal = journal
        self.job_id = job_id
        self.run_id = str(uuid4())
        self.trigger = "resume" if resumed else "start"
        self.enabled = valid_identifier(job_id)
        self._names: set[str] = set()
        self._outgoing: dict[str, list[dict]] = {}
        self._started: dict[str, float] = {}
        self._finished: set[str] = set()
        self._incoming: dict[str, list[dict]] = {}
        self._first_step = not resumed

    def _event(
        self, kind: str, *, level: str = "info", node: str | None = None, task_id: str | None = None,
        data: dict | None = None,
    ) -> dict:
        return {
            "job_id": self.job_id, "run_id": self.run_id, "at": now(), "kind": kind,
            "level": level, "node": node, "task_id": task_id, "data": data or {},
        }

    def _disable(self) -> None:
        logger.warning("Job telemetry recording became unavailable")
        self.enabled = False

    def begin(self, graph: Any) -> None:
        if not self.enabled:
            return
        try:
            self.journal.prune_if_due()
            structure = topology(graph)
            self._names = {item["id"] for item in structure["nodes"]}
            for edge in structure["edges"]:
                self._outgoing.setdefault(edge["source"], []).append(edge)
            kind = "run_resumed" if self.trigger == "resume" else "run_started"
            self.journal.begin(self._event(kind), structure, self.trigger)
        except Exception:
            self._disable()

    def consume(self, part: dict) -> None:
        if not self.enabled or part["ns"]:
            return
        try:
            if part["type"] == "tasks":
                self._task(part["data"])
            elif part["type"] == "checkpoints":
                self._checkpoint(part["data"]["next"])
        except Exception:
            self._disable()

    def _edge(self, edge: dict) -> None:
        self.journal.append(self._event("edge_taken", data=edge))

    def _checkpoint(self, upcoming: list[str]) -> None:
        if upcoming == ["__start__"]:
            return
        sources = {"__start__"} if self._first_step else self._finished
        self._first_step = False
        self._incoming = {}
        for source in sorted(sources):
            for edge in self._outgoing.get(source, []):
                target = edge["target"]
                if target in upcoming or (target == "__end__" and not upcoming):
                    self._incoming.setdefault(target, []).append(edge)
        for target, candidates in self._incoming.items():
            # A scheduled node proves one of its incoming branches fired. With
            # several candidates, only unconditional predecessors are certain.
            if len(candidates) > 1:
                self._incoming[target] = [edge for edge in candidates if not edge["conditional"]]
        for edge in self._incoming.pop("__end__", []):
            self._edge(edge)
        self._finished.clear()

    def _task(self, payload: dict) -> None:
        name, task_id = payload["name"], payload["id"]
        if name not in self._names or name in {"__start__", "__end__"} or not valid_identifier(task_id):
            return
        if "triggers" in payload:
            self._started[task_id] = time.monotonic()
            self.journal.append(self._event("node_started", node=name, task_id=task_id))
            for edge in self._incoming.pop(name, []):
                self._edge(edge)
            return
        started = self._started.pop(task_id, None)
        if started is None:
            return
        data = {"duration_ms": max(0, int((time.monotonic() - started) * 1000))}
        level = "info"
        if payload.get("error"):
            kind, level = "node_failed", "error"
            data["error_category"] = error_category(payload["error"])
        elif payload.get("interrupts"):
            kind = "node_paused"
        else:
            kind = "node_completed"
            data.update(summaries(payload.get("result")))
            self._finished.add(name)
        self.journal.append(self._event(kind, level=level, node=name, task_id=task_id, data=data))

    def finish(self, status: str, *, error: Exception | None = None, trace_pending: bool = False) -> bool:
        if not self.enabled:
            return False
        kind = f"run_{status}"
        level = "error" if status == "failed" else "info"
        category = error_category(error) if error else "workflow_failed"
        data = {"error_category": category} if status == "failed" else {}
        try:
            self.journal.finish(self._event(kind, level=level, data=data), status, trace_pending)
        except (OSError, sqlite3.Error):
            self._disable()
            return False
        return True
