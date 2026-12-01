"""Read-only job telemetry endpoints."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Callable, Literal

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute

from .run_observer import valid_identifier
from .runtime import CodeGuardRuntime

_BATCH = 100


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"success": False, "data": None, "error": {"code": code, "message": message}},
        status_code=status,
    )


def _ok(data: dict) -> dict:
    return {"success": True, "data": data, "error": None}


class JournalRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def wrapped(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                return _error(422, "invalid_query", "日志查询参数无效")

        return wrapped


def make_observability_router(
    get_runtime: Callable[[], CodeGuardRuntime], known_job: Callable[[str], bool],
) -> APIRouter:
    """Build routes that share the existing console's job access boundary."""
    router = APIRouter(prefix="/api/jobs/{job_id}", route_class=JournalRoute)

    def availability(runtime: CodeGuardRuntime, job_id: str) -> str | None:
        if not valid_identifier(job_id):
            return None
        runtime.journal.prune_if_due()
        if runtime.journal.has_job(job_id):
            return "recorded"
        if not known_job(job_id):
            return None
        return "history_only"

    @router.get("/workflow")
    def workflow(job_id: str):
        runtime = get_runtime()
        try:
            available = availability(runtime, job_id)
            if available is None:
                return _error(404, "job_not_found", "任务不存在")
            view = runtime.journal.workflow(job_id)
        except (OSError, sqlite3.Error):
            return _error(503, "journal_unavailable", "执行日志暂不可用")
        for run in view["runs"]:
            if run["status"] == "running" and run["run_id"] not in runtime.active_observation_runs:
                run["status"] = "incomplete"
            if run["trace_status"] == "pending" and not (
                runtime.langsmith and runtime.langsmith.pending(run["run_id"])
            ):
                run["trace_status"] = "unavailable"
        return _ok({"availability": available, **view})

    @router.get("/events")
    def events(
        job_id: str, limit: int = Query(100, ge=1, le=250), before: int | None = Query(None, ge=1, lt=2**63),
        node: str | None = None, level: Literal["info", "error"] | None = None, run_id: str | None = None,
    ):
        runtime = get_runtime()
        try:
            available = availability(runtime, job_id)
            if available is None:
                return _error(404, "job_not_found", "任务不存在")
            page = runtime.journal.events(job_id, limit=limit, before=before, node=node, level=level, run_id=run_id)
        except (OSError, sqlite3.Error):
            return _error(503, "journal_unavailable", "执行日志暂不可用")
        return _ok({"availability": available, **page})

    @router.get("/events/stream")
    async def stream(job_id: str, request: Request, after: int = Query(0, ge=0)):
        runtime = get_runtime()
        last_id = request.headers.get("last-event-id", "")
        if last_id:
            if not last_id.isascii() or not last_id.isdigit() or len(last_id) > 19 or int(last_id) >= 2**63:
                return _error(400, "invalid_cursor", "无效的日志游标")
            after = int(last_id)
        if after >= 2**63:
            return _error(400, "invalid_cursor", "无效的日志游标")
        try:
            available = await asyncio.to_thread(availability, runtime, job_id)
        except (OSError, sqlite3.Error):
            return _error(503, "journal_unavailable", "执行日志暂不可用")
        if available is None:
            return _error(404, "job_not_found", "任务不存在")

        async def replay():
            cursor = after
            idle = 0
            while True:
                try:
                    batch, latest = await asyncio.to_thread(runtime.journal.tail, job_id, cursor, _BATCH)
                except (OSError, sqlite3.Error):
                    return
                for event in batch:
                    cursor = event["id"]
                    encoded = json.dumps(event, ensure_ascii=False)
                    yield f"id: {cursor}\nevent: job_event\ndata: {encoded}\n\n"
                if len(batch) == _BATCH:
                    continue
                if latest and (
                    latest["status"] in {"completed", "failed"}
                    or latest["status"] == "running" and latest["run_id"] not in runtime.active_observation_runs
                ):
                    yield "event: stream_end\ndata: {}\n\n"
                    return
                idle = 0 if batch else idle + 1
                if idle == 15:
                    yield ": heartbeat\n\n"
                    idle = 0
                await asyncio.sleep(1)

        return StreamingResponse(
            replay(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router
