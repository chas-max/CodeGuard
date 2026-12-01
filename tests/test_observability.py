"""Integration tests for job traces produced by the compiled graph."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from urllib.parse import urlparse
from threading import Barrier
from typing import Annotated, TypedDict
from operator import add

import pytest
from fastapi.testclient import TestClient
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from codeguard.models import PullRequestContext
from tests.test_runtime import _runtime


class JobState(TypedDict, total=False):
    job_id: str
    outcome: str
    counter: int
    budget_events: Annotated[list[dict], add]
    tool_events: Annotated[list[dict], add]
    validation_report: dict


def _workflow(rt):
    parallel = Barrier(2, timeout=3)
    graph = StateGraph(JobState)
    graph.add_node("prepare", lambda state: {"counter": 0})

    def review(state):
        parallel.wait()
        return {"budget_events": [{"model": "gpt-4o", "input_tokens": 7, "output_tokens": 2,
                                   "prompt": "private-body"}],
                "tool_events": [{"tool": "read_file", "status": "ok", "duration_ms": 12,
                                 "args": {"path": "private-body"}, "error": "private-body"}]}

    graph.add_node("review_a", review)
    graph.add_node("review_b", review)
    graph.add_node("repair", lambda state: {"counter": state["counter"] + 1})
    graph.add_node("approval", lambda state: {"outcome": interrupt({"body": "private-body"})})
    graph.add_edge(START, "prepare")
    graph.add_edge("prepare", "review_a")
    graph.add_edge("prepare", "review_b")
    graph.add_edge(["review_a", "review_b"], "repair")
    graph.add_conditional_edges("repair", lambda s: "repair" if s["counter"] < 2 else "approval",
                                {"repair": "repair", "approval": "approval"})
    graph.add_edge("approval", END)
    rt.graph = graph.compile(checkpointer=rt.checkpointer)
    return rt


def test_workflow_history_preserves_parallelism_loops_and_approval(monkeypatch, tmp_path):
    from codeguard import server

    runtime = _workflow(_runtime(tmp_path))
    monkeypatch.setattr(server, "rt", runtime)
    pr = PullRequestContext(repo="private/repository", number=1, body="private-body")
    assert runtime.start(pr, "job-observe")["interrupt"]
    assert runtime.resume("job-observe", "DONE")["done"]

    # A second runtime reads the same journal after a restart.
    restarted = _workflow(_runtime(tmp_path))
    monkeypatch.setattr(server, "rt", restarted)
    client = TestClient(server.app)
    workflow = client.get("/api/jobs/job-observe/workflow")
    assert workflow.status_code == 200
    view = workflow.json()["data"]
    first, resumed = view["runs"]
    assert first["status"] == "paused"
    assert resumed["status"] == "completed"
    first_attempts = first["attempts"]
    assert len([item for item in first_attempts if item["node"] == "repair"]) == 2
    assert ("repair", "repair") in {(edge["source"], edge["target"]) for edge in first["taken_edges"]}
    assert {("review_a", "repair"), ("review_b", "repair")} <= {
        (edge["source"], edge["target"]) for edge in first["taken_edges"]
    }
    assert resumed["attempts"][0]["task_id"] == first_attempts[-1]["task_id"]
    assert first["run_id"] != resumed["run_id"]

    response = client.get("/api/jobs/job-observe/events", params={"node": "review_a", "limit": 1}).json()["data"]
    event = response["events"][0]
    assert event["kind"] == "node_completed"
    assert event["data"]["models"][0]["input_tokens"] == 7
    assert event["data"]["tools"][0]["duration_ms"] == 12
    assert event["data"]["duration_ms"] >= 0
    older = client.get("/api/jobs/job-observe/events",
                       params={"node": "review_a", "before": response["next_before"]}).json()["data"]
    assert [item["kind"] for item in older["events"]] == ["node_started"]
    for contents in (view, response, older):
        assert "private-body" not in json.dumps(contents)
        assert "private/repository" not in json.dumps(contents)

    path = "/api/jobs/job-observe/events/stream"
    with client.stream("GET", path, params={"after": response["high_watermark"] - 2}) as stream:
        texts = list(stream.iter_lines())
    ids = [int(line[4:]) for line in texts if line.startswith("id: ")]
    assert ids == sorted(set(ids))
    assert ids[-1] == response["high_watermark"]
    with client.stream("GET", path, params={"after": 0},
                       headers={"Last-Event-ID": str(ids[-2])}) as stream:
        assert [line for line in stream.iter_lines() if line.startswith("id: ")] == [f"id: {ids[-1]}"]


def test_observability_failure_does_not_fail_review(tmp_path):
    rt = _workflow(_runtime(tmp_path))
    store_path = rt.cfg.data_dir / "observability.db"
    # An initialized journal has no open connection between operations.
    if store_path.exists():
        store_path.unlink()
    store_path.mkdir(parents=True)
    assert rt.start(PullRequestContext(repo="a/b", number=1), "job-disk-error")["interrupt"]
    assert rt.resume("job-disk-error", "DONE")["done"]


def test_graph_error_is_recorded_without_raw_error(monkeypatch, tmp_path):
    from codeguard import server

    runtime = _runtime(tmp_path)

    def fail(state):
        raise TimeoutError("raw-secret-from-provider")

    runtime.graph = (
        StateGraph(JobState).add_node("fail", fail).add_edge(START, "fail")
        .add_edge("fail", END).compile(checkpointer=runtime.checkpointer)
    )
    monkeypatch.setattr(server, "rt", runtime)
    with pytest.raises(TimeoutError):
        runtime.start(PullRequestContext(repo="a/b", number=1), "job-failed")

    client = TestClient(server.app)
    response = client.get("/api/jobs/job-failed/events", params={"level": "error"})
    assert response.status_code == 200
    events = response.json()["data"]["events"]
    assert {event["kind"] for event in events} == {"node_failed", "run_failed"}
    assert all(event["data"]["error_category"] == "timeout" for event in events)
    assert "raw-secret-from-provider" not in response.text
    assert client.get("/api/jobs/unknown/events").status_code == 404


@pytest.mark.parametrize("enabled, success", [(False, True), (True, True), (True, False)])
def test_langsmith_transport_is_opt_in_and_receives_only_safe_metrics(
    enabled, success, monkeypatch, tmp_path,
):
    from langsmith import RunTree
    from requests import Response, Session

    from codeguard.runtime import CodeGuardRuntime

    bodies = []
    endpoint = "https://langsmith.example.invalid"
    fake_url = "https://smith.langchain.com/o/test/r/run"

    def intercept(session, request, **kwargs):
        assert urlparse(request.url).netloc == "langsmith.example.invalid"
        assert request.method == "POST" and urlparse(request.url).path == "/runs"
        bodies.append(json.loads(request.body))
        response = Response()
        response.status_code = 200 if success else 503
        response._content = b"{}"
        response.request = request
        return response

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setattr(Session, "send", intercept)
    monkeypatch.setattr(RunTree, "get_url", lambda _: fake_url)
    seed = _runtime(tmp_path)
    cfg = replace(seed.cfg, langsmith_enabled=enabled, langsmith_api_key="test-cloud-secret",
                  langsmith_project="codeguard-test", langsmith_endpoint=endpoint)
    rt = _workflow(CodeGuardRuntime(cfg, nodes=seed.nodes, checkpointer=seed.checkpointer))
    assert rt.start(PullRequestContext(repo="private/repository", number=1, body="private-body"),
                    "job-cloud")["interrupt"]
    assert rt.resume("job-cloud", "DONE")["done"]

    deadline = monotonic() + 5
    while monotonic() < deadline:
        runs = rt.journal.workflow("job-cloud")["runs"]
        if all(run["trace_status"] != "pending" for run in runs):
            break
        sleep(0.02)

    if not enabled:
        assert not bodies
        assert all(run["trace_status"] is None for run in runs)
        return
    if not success:
        assert all(run["trace_status"] == "unavailable" and not run["trace_url"] for run in runs)
        return
    assert all(run["trace_url"] == fake_url and run["trace_status"] == "ready" for run in runs)
    assert {body["session_name"] for body in bodies} == {"codeguard-test"}
    assert all(not body["inputs"] and not body["outputs"] for body in bodies)
    assert len([body for body in bodies if not body.get("parent_run_id")]) == 2
    payload = json.dumps(bodies)
    assert "gpt-4o" in payload and "input_tokens" in payload
    for value in ("private/repository", "private-body", "test-cloud-secret", "env"):
        assert value not in payload


def test_incomplete_run_stops_live_replay(monkeypatch, tmp_path):
    from starlette.requests import Request

    from codeguard import server

    runtime = _workflow(_runtime(tmp_path))
    monkeypatch.setattr(server, "rt", runtime)

    def unavailable(_event):
        raise sqlite3.OperationalError("test I/O failure")

    monkeypatch.setattr(runtime.journal, "append", unavailable)
    assert runtime.start(PullRequestContext(repo="a/b", number=1), "job-incomplete")["interrupt"]
    from codeguard.observability_api import make_observability_router

    router = make_observability_router(lambda: runtime, lambda _: False)
    route = next(route for route in router.routes if route.path.endswith("/events/stream"))

    async def collect():
        response = await route.endpoint("job-incomplete", Request({"type": "http", "headers": []}), after=0)
        stream = response.body_iterator
        try:
            assert "run_started" in await anext(stream)
            assert "stream_end" in await asyncio.wait_for(anext(stream), 0.5)
        finally:
            await stream.aclose()

    asyncio.run(collect())


def test_retention_and_report_only_history(monkeypatch, tmp_path):
    from codeguard import server

    runtime = _workflow(_runtime(tmp_path))
    monkeypatch.setattr(server, "rt", runtime)
    pr = PullRequestContext(repo="a/b", number=1)
    runtime.start(pr, "job-expired")
    old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
    with runtime.journal.connect() as db:
        db.execute("UPDATE runs SET ended_at = ?", (old,))
    runtime.journal._next_prune = 0
    runtime.start(pr, "job-new")

    client = TestClient(server.app)
    assert client.get("/api/jobs/job-expired/events").json()["data"]["availability"] == "history_only"
    assert client.get("/api/jobs/job-new/events").json()["data"]["events"]
    reports = runtime.cfg.reports_dir / "jobs"
    reports.mkdir(parents=True)
    (reports / "report-only.json").write_text('{"job_id": "report-only"}', encoding="utf-8")
    assert client.get("/api/jobs/report-only/workflow").json()["data"] == {
        "availability": "history_only", "graphs": {}, "runs": [],
    }
    invalid = client.get("/api/jobs/job-new/events", params={"before": 2**63})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "invalid_query"


def test_invalid_langsmith_endpoint_leaves_local_reviews_available(tmp_path):
    from codeguard.runtime import CodeGuardRuntime

    seed = _runtime(tmp_path)
    cfg = replace(seed.cfg, langsmith_enabled=True, langsmith_api_key="fake", langsmith_project="dev",
                  langsmith_endpoint="https://[")
    runtime = _workflow(CodeGuardRuntime(cfg, nodes=seed.nodes, checkpointer=seed.checkpointer))
    assert runtime.start(PullRequestContext(repo="a/b", number=1), "job-invalid-endpoint")["interrupt"]
    assert runtime.langsmith is None


def test_model_threads_do_not_auto_trace(monkeypatch):
    from langsmith.utils import tracing_is_enabled

    from codeguard.agents.base import _invoke_llm, stream_llm_response

    monkeypatch.setenv("LANGSMITH_TRACING", "true")

    class Model:
        def invoke(self, messages):
            assert tracing_is_enabled() is False
            return "ok"

        def stream(self, messages):
            assert tracing_is_enabled() is False
            yield "o"
            yield "k"

    assert _invoke_llm(Model(), "test", []) == "ok"
    assert stream_llm_response(Model(), "test", [], ttft_timeout=1, idle_timeout=1, hard_timeout=2) == "ok"
