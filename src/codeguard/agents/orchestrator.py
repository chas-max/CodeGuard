"""中央编排 Agent（orchestrator）执行层。"""
from __future__ import annotations

from typing import Any

from ..models import OrchestratorDecision
from ..prompts.orchestrator import orchestrator_messages
from ..prompts.tools import tool_protocol_block
from ..tools.spec import ToolBox, ToolLimits
from .base import call_json_with_tools


def run_orchestrator(
    ctx: Any,
    *,
    pr_brief: dict[str, Any] | None,
    code_partition: dict[str, Any],
    importance_level: str,
    risk_tier: dict[str, Any] | None,
    deterministic_findings: list[dict[str, Any]],
    findings: list[dict[str, Any]],
    fix_directive: dict[str, Any] | None,
    fix_result: dict[str, Any] | None,
    validation_report: dict[str, Any] | None,
    orchestration_records: list[dict[str, Any]],
    last_agent_result: dict[str, Any] | None,
    qa_feedback: dict[str, Any] | None,
    orchestration_round: int,
    max_orchestration_rounds: int,
    reviewer_strategy: str,
    review_round: int,
    fix_round: int,
    escalation_reason: str = "",
    needs_rereview: bool = False,
    tools: ToolBox | None = None,
    limits: ToolLimits | None = None,
    tier: str = "T1",
) -> tuple[OrchestratorDecision, list[dict], list[dict]]:
    """运行中央编排 Agent，决定下一步调用哪个子 Agent 或结束编排。"""
    limits = limits or ToolLimits()
    tools_block = tool_protocol_block(tools.specs(), limits) if tools else ""
    messages = orchestrator_messages(
        pr_brief=pr_brief,
        code_partition=code_partition,
        importance_level=importance_level,
        risk_tier=risk_tier,
        deterministic_findings=deterministic_findings,
        findings=findings,
        fix_directive=fix_directive,
        fix_result=fix_result,
        validation_report=validation_report,
        orchestration_records=orchestration_records,
        last_agent_result=last_agent_result,
        qa_feedback=qa_feedback,
        orchestration_round=orchestration_round,
        max_orchestration_rounds=max_orchestration_rounds,
        reviewer_strategy=reviewer_strategy,
        review_round=review_round,
        fix_round=fix_round,
        escalation_reason=escalation_reason,
        needs_rereview=needs_rereview,
        tools_block=tools_block,
    )
    decision, costs, events = call_json_with_tools(
        ctx,
        "orchestrator",
        messages,
        OrchestratorDecision,
        tools=tools,
        limits=limits,
        temperature=0.1,
        tier=tier,
    )
    return decision, costs, events


__all__ = ["run_orchestrator"]
