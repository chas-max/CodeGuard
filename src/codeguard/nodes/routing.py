"""CodeGuard 多 Agent 编排条件路由表（编排 Agent 中心调度 + 每 5 轮 QA Checker 审计）。"""
from __future__ import annotations

from typing import Any

from ..github.merge import valid_approvals
from ..models import Outcome, SandboxStatus
from ..state import ReviewState
from ._helpers import needs_finish_audit, safe_tree_hash

_FIN = "persist_memory_and_finalize"


def _should_run_qa_audit(state: ReviewState, ctx: Any) -> bool:
    interval = max(1, int(getattr(ctx.cfg, "qa_audit_interval", 5) or 5))
    cur = int(state.get("orchestration_round", 0) or 0)
    last = int(state.get("last_qa_audited_round", 0) or 0)
    return cur > 0 and cur > last and (cur % interval == 0)


def route_after_prepare(state: ReviewState, ctx: Any) -> str:
    del ctx
    if state.get("budget_exceeded"):
        return _FIN
    if state.get("status") in ("failed", "skipped") or state.get("outcome"):
        return _FIN
    return "orchestrator"


def route_after_orchestrator(state: ReviewState, ctx: Any) -> str:
    del ctx
    if state.get("budget_exceeded") or state.get("status") == "failed" or state.get("outcome"):
        return _FIN
    decision = state.get("orchestrator_decision") or {}
    action = decision.get("action")
    if action == "call_pr_reader":
        return "pr_reader"
    if action == "call_reviewers":
        return "dispatch_reviewers"
    if action == "call_coder":
        return "coder_agent"
    return "qa_checker" if action == "finish" else _FIN


def _route_after_finish_audit(state: ReviewState) -> str:
    """Resolve delivery after QA has accepted the current finish decision."""
    directive = state.get("fix_directive") or {}
    non_fixable = directive.get("non_fixable_blockers") or []
    blocking_open = [
        f for f in (state.get("findings") or [])
        if f.get("lifecycle", "open") == "open" and f.get("blocking")
    ]
    if (
        state.get("escalation_reason")
        or state.get("orchestration_escalated")
        or non_fixable
        or blocking_open
    ):
        return "summary_and_submit"
    current_hash = safe_tree_hash(state)
    verified_hash = str(state.get("verified_tree_hash") or "")
    if verified_hash and current_hash and verified_hash == current_hash:
        return "summary_and_submit"
    return "verify_gate"


def route_after_pr_reader(state: ReviewState, ctx: Any) -> str:
    if state.get("budget_exceeded") or state.get("status") == "failed" or state.get("outcome"):
        return _FIN
    if _should_run_qa_audit(state, ctx):
        return "qa_checker"
    return "orchestrator"


def route_after_synthesize(state: ReviewState, ctx: Any) -> str:
    if state.get("budget_exceeded") or state.get("status") == "failed" or state.get("outcome"):
        return _FIN
    if _should_run_qa_audit(state, ctx):
        return "qa_checker"
    return "orchestrator"


def route_after_coder(state: ReviewState, ctx: Any) -> str:
    if state.get("budget_exceeded"):
        return _FIN
    if state.get("status") == "fixed" and state.get("fix_patch"):
        return "verify_gate"
    if _should_run_qa_audit(state, ctx):
        return "qa_checker"
    return "orchestrator"


def route_after_verify_gate(state: ReviewState, ctx: Any) -> str:
    if state.get("budget_exceeded"):
        return _FIN
    report = state.get("validation_report") or {}
    status = report.get("status")
    if status == SandboxStatus.infra_error.value:
        return _FIN

    decision = state.get("orchestrator_decision") or {}
    action = str(decision.get("action") or "")
    if action == "finish" and status == SandboxStatus.passed.value:
        return "qa_checker" if needs_finish_audit(state) else "summary_and_submit"
    if _should_run_qa_audit(state, ctx):
        return "qa_checker"
    return "orchestrator"


def route_after_qa(state: ReviewState, ctx: Any) -> str:
    del ctx
    if state.get("budget_exceeded") or state.get("status") == "qa_failed":
        return _FIN
    verdict = str((state.get("qa_report") or {}).get("verdict") or "")
    if verdict == "escalate" or state.get("orchestration_escalated"):
        return "summary_and_submit"
    if verdict == "pass" and (state.get("orchestrator_decision") or {}).get("action") == "finish":
        return _route_after_finish_audit(state)
    return "orchestrator"


def route_after_summary(state: ReviewState, ctx: Any) -> str:
    del ctx
    if state.get("budget_exceeded") or state.get("status") == "submit_failed":
        return _FIN
    outcome = state.get("outcome")
    if outcome and outcome != Outcome.blocked_human.value:
        return _FIN
    if needs_finish_audit(state):
        return "qa_checker"
    return "merge_gate"


def route_after_merge_gate(state: ReviewState, ctx: Any) -> str:
    del ctx
    if state.get("budget_exceeded"):
        return _FIN
    decision = state.get("merge_decision") or {}
    if decision.get("requires_human"):
        return "human_approval"
    if decision.get("outcome") in (Outcome.merged.value, Outcome.merge_ready.value):
        return "merge"
    return _FIN


def route_after_human(state: ReviewState, ctx: Any) -> str:
    del ctx
    human = state.get("human_decision") or {}
    if not human.get("approved"):
        return _FIN
    risk = state.get("risk_tier") or {}
    required = int(risk.get("min_human_approvals", 1))
    approvals = valid_approvals(
        state.get("human_approvals") or [],
        head_sha=state.get("head_sha", ""),
        current_tree_hash=safe_tree_hash(state),
    )
    if len(approvals) < required:
        return "human_approval"
    if risk.get("require_non_author"):
        author = str(state.get("author", "")).strip().lower()
        approvers = {str(item.get("approver", "")).strip().lower() for item in approvals}
        if author and not (approvers - {author}):
            return "human_approval"
    return "merge_gate"


__all__ = [
    "route_after_prepare",
    "route_after_orchestrator",
    "route_after_pr_reader",
    "route_after_synthesize",
    "route_after_coder",
    "route_after_verify_gate",
    "route_after_qa",
    "route_after_summary",
    "route_after_merge_gate",
    "route_after_human",
]
