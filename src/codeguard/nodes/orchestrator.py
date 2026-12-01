"""中央编排节点（orchestrator_node）与子 Agent 结果回传辅助函数。"""
from __future__ import annotations

from typing import Any

from ..agents.orchestrator import run_orchestrator
from ..errors import AgentError
from ..models import REVIEWER_ROLES, OrchestrationRecord, OrchestratorDecision
from ..state import ReviewState
from ._helpers import (
    build_role_toolbox,
    cost_update,
    emit_event,
    load_state_policy,
    make_issue,
    now_iso,
    repo_root_path,
    safe_tree_hash,
    tier_from_state,
    tool_limits_for,
    tool_update,
    update_progress,
)


def record_agent_result(
    state: ReviewState,
    *,
    agent: str,
    status: str,
    summary: str,
    detail: dict[str, Any] | None = None,
    update_record: bool = True,
) -> dict[str, Any]:
    """将子 Agent 的执行结果回传给编排 Agent，并同步更新当轮 OrchestrationRecord。"""
    payload = {
        "agent": agent,
        "status": status,
        "summary": summary,
        "detail": dict(detail or {}),
        "timestamp": now_iso(),
    }
    update: dict[str, Any] = {"last_agent_result": payload}
    round_no = int(state.get("orchestration_round", 0) or 0)
    if update_record and round_no > 0:
        update["orchestration_records"] = [{
            "round_no": round_no,
            "result_summary": summary[:500],
            "result_status": status,
            "result_detail": dict(detail or {}),
        }]
    return update


def orchestrator_node(state: ReviewState, ctx: Any) -> dict[str, Any]:
    """中央编排节点：根据前序结果与全局状态选择性调度子 Agent 或结束编排。"""
    job_id = state.get("job_id", "")
    cur_round = int(state.get("orchestration_round", 0) or 0)
    max_rounds = int(getattr(ctx.cfg, "max_orchestration_rounds", 20) or 20)
    update_progress(ctx, job_id, f"Orchestrator: 第 {cur_round + 1} 轮调度决策中...", 25)

    # 达到最大编排轮次上限：安全收敛至 finish 并标记人工介入
    if cur_round >= max_rounds:
        escalation = str(state.get("escalation_reason") or "") or (
            f"达到最大编排轮次上限（{max_rounds} 轮），仍未收敛，需人工介入"
        )
        decision = OrchestratorDecision(
            action="finish",
            reason=escalation,
            finish_reason=escalation,
            confidence=1.0,
        )
        return {
            "orchestrator_decision": decision.model_dump(mode="json"),
            "orchestrator_selected_reviewers": [],
            "orchestrator_dispatch_mode": "",
            "escalation_reason": escalation,
            "status": "orchestration_finished",
            "events": [{
                "event": "orchestrator_finish",
                "round": cur_round,
                "reason": "max_orchestration_rounds",
                "timestamp": now_iso(),
            }],
        }

    root = repo_root_path(state)
    policy = load_state_policy(state)
    tier = tier_from_state(state)
    tools = build_role_toolbox(ctx, "orchestrator", state, root)
    limits = tool_limits_for(policy, tier=tier)
    qa_feedback = state.get("orchestration_qa_feedback")

    current_hash = str(state.get("fix_tree_hash") or "") or safe_tree_hash(state)
    reviewed_hash = str(state.get("reviewed_tree_hash") or "")
    needs_rereview = bool(
        state.get("candidate") == "fix"
        and (not reviewed_hash or reviewed_hash != current_hash)
    )

    costs: list[dict] = []
    tool_events: list[dict] = []
    try:
        decision, costs, tool_events = run_orchestrator(
            ctx,
            pr_brief=state.get("pr_brief"),
            code_partition=state.get("code_partition") or {},
            importance_level=str(state.get("importance_level") or "medium"),
            risk_tier=state.get("risk_tier"),
            deterministic_findings=list((state.get("deterministic_report") or {}).get("findings") or []),
            findings=list(state.get("findings") or []),
            fix_directive=state.get("fix_directive"),
            fix_result=state.get("fix_result"),
            validation_report=state.get("validation_report"),
            orchestration_records=list(state.get("orchestration_records") or []),
            last_agent_result=state.get("last_agent_result"),
            qa_feedback=qa_feedback,
            orchestration_round=cur_round,
            max_orchestration_rounds=max_rounds,
            reviewer_strategy=str(state.get("reviewer_strategy") or "full"),
            review_round=int(state.get("review_round", 0) or 0),
            fix_round=int(state.get("fix_round", 0) or 0),
            escalation_reason=str(state.get("escalation_reason") or ""),
            needs_rereview=needs_rereview,
            tools=tools,
            limits=limits,
            tier=tier,
        )
    except (AgentError, Exception) as exc:  # noqa: BLE001
        return {
            "status": "failed",
            "error": f"orchestrator 调度失败: {exc}",
            "agent_issues": [make_issue("orchestrator", "llm_error", str(exc))],
            **tool_update(tool_events),
            **cost_update(state, costs, ctx.cfg),
        }

    if decision.action == "finish":
        update: dict[str, Any] = {
            "orchestrator_decision": decision.model_dump(mode="json"),
            "orchestrator_selected_reviewers": [],
            "orchestrator_dispatch_mode": "",
            "status": "orchestration_finished",
            "events": [{
                "event": "orchestrator_decision",
                "round": cur_round,
                "action": "finish",
                "reason": decision.finish_reason or decision.reason,
                "timestamp": now_iso(),
            }],
        }
        update.update(tool_update(tool_events))
        update.update(cost_update(state, costs, ctx.cfg))
        emit_event(ctx, job_id, "orchestrator_decision", {
            "round": cur_round,
            "action": "finish",
            "reason": (decision.finish_reason or decision.reason)[:160],
        })
        return update

    next_round = cur_round + 1
    if decision.action == "call_pr_reader":
        targets = ["pr_reader"]
        dispatch_mode = "single"
        selected_reviewers: list[str] = []
    elif decision.action == "call_coder":
        targets = ["coder"]
        dispatch_mode = "single"
        selected_reviewers = []
    else:
        selected_reviewers = [r for r in decision.selected_reviewers if r in REVIEWER_ROLES]
        if not selected_reviewers:
            selected_reviewers = list(REVIEWER_ROLES)
        targets = list(selected_reviewers)
        dispatch_mode = (
            "single"
            if len(selected_reviewers) == 1
            else ("parallel_all" if len(selected_reviewers) == len(REVIEWER_ROLES) else "subset")
        )

    qa_applied = ""
    if isinstance(qa_feedback, dict) and qa_feedback.get("verdict") == "revise":
        qa_applied = str(qa_feedback.get("summary") or "applied_qa_redirect")[:200]

    rec = OrchestrationRecord(
        round_no=next_round,
        action=decision.action,
        targets=targets,
        dispatch_mode=dispatch_mode,
        reason=decision.reason,
        expected_goal=decision.expected_goal,
        result_summary="",
        result_status="pending",
        qa_feedback_applied=qa_applied,
        timestamp=now_iso(),
    )

    update = {
        "orchestration_round": next_round,
        "orchestration_records": [rec.model_dump(mode="json")],
        "orchestrator_decision": decision.model_dump(mode="json"),
        "orchestrator_selected_reviewers": selected_reviewers,
        "orchestrator_dispatch_mode": dispatch_mode,
        "orchestration_qa_feedback": None,
        "status": f"orchestrated_{decision.action}",
        "events": [{
            "event": "orchestrator_decision",
            "round": next_round,
            "action": decision.action,
            "targets": targets,
            "dispatch_mode": dispatch_mode,
            "reason": decision.reason,
            "timestamp": now_iso(),
        }],
    }
    update.update(tool_update(tool_events))
    update.update(cost_update(state, costs, ctx.cfg))
    emit_event(ctx, job_id, "orchestrator_decision", {
        "round": next_round,
        "action": decision.action,
        "targets": targets,
        "dispatch_mode": dispatch_mode,
    })
    return update


__all__ = ["orchestrator_node", "record_agent_result"]
