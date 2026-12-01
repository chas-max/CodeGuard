"""编排 QA 审计、历史溯源与 Coder 的 FixDirective 对齐校验。"""
from __future__ import annotations

import logging
from typing import Any

from ..engine.diff import patch_paths
from ..errors import OrchestrationEscalationError
from ..models import (
    FixDirective,
    OrchestrationErrorItem,
    OrchestrationErrorSeverity,
    QACheckReport,
    QAItemCheck,
)
from ..models_v2 import OrchestrationRootCause
from ..prompts.qa_checker import orchestration_history_messages, orchestration_qa_messages, qa_checker_prompt
from ..prompts.tools import tool_protocol_block
from ..tools.spec import ToolBox, ToolLimits
from .base import call_json, call_json_with_tools

_log = logging.getLogger(__name__)
_SEVERITY_ORDER: dict[str, int] = {
    "none": 0,
    "minor": 1,
    "major": 2,
    "critical": 3,
}
_PROTECTED_PREFIXES = (".github/workflows/", ".codeguard/")


def _max_severity(a: str, b: str) -> OrchestrationErrorSeverity:
    winner = a if _SEVERITY_ORDER.get(a, 0) >= _SEVERITY_ORDER.get(b, 0) else b
    if winner in ("none", "minor", "major", "critical"):
        return winner  # type: ignore[return-value]
    return "minor"


def _detect_deterministic_orchestration_errors(
    audited_window: list[dict[str, Any]],
    *,
    patch_authorized_files: list[str] | None,
    actual_patch: str,
) -> list[OrchestrationErrorItem]:
    """确定性前置编排护栏：捕获受保护/未授权路径越界修改与连续死循环。"""
    found: list[OrchestrationErrorItem] = []

    # 1. 受保护路径与未授权文件修改校验
    if (actual_patch or "").strip():
        try:
            touched = patch_paths(actual_patch)
        except Exception as exc:  # noqa: BLE001
            touched = []
            found.append(
                OrchestrationErrorItem(
                    round_no=int((audited_window[-1] if audited_window else {}).get("round_no") or 0),
                    error_type="scope_drift",
                    severity="major",
                    description="工作区补丁路径解析失败",
                    evidence=str(exc),
                )
            )
        for path in touched:
            if any(path.startswith(prefix) for prefix in _PROTECTED_PREFIXES):
                found.append(
                    OrchestrationErrorItem(
                        round_no=int((audited_window[-1] if audited_window else {}).get("round_no") or 0),
                        error_type="policy_violation",
                        severity="critical",
                        description=f"补丁越界修改受保护路径: {path}",
                        evidence=f"touched={path}",
                    )
                )
        if patch_authorized_files is not None:
            allowed = set(patch_authorized_files)
            for path in touched:
                if path not in allowed:
                    found.append(
                        OrchestrationErrorItem(
                            round_no=int((audited_window[-1] if audited_window else {}).get("round_no") or 0),
                            error_type="scope_drift",
                            severity="major",
                            description=f"补丁修改了当轮 FixDirective 未授权的文件: {path}",
                            evidence=f"allowed={sorted(allowed)}, touched={path}",
                        )
                    )

    # 2. 连续同动作同目标无进展死循环检测（连续 >= 3 轮同 action+targets 且全部 failed/blocked/needs_action）
    if len(audited_window) >= 3:
        streak = 1
        prev_sig: tuple[str, tuple[str, ...]] | None = None
        streak_statuses: list[str] = []
        last_round = 0
        for rec in audited_window:
            action = str(rec.get("action") or "")
            targets = tuple(str(t) for t in (rec.get("targets") or []))
            sig = (action, targets)
            status = str(rec.get("result_status") or "")
            rno = int(rec.get("round_no") or 0)
            if sig == prev_sig and action:
                streak += 1
                streak_statuses.append(status)
                last_round = rno
            else:
                if streak >= 3 and all(s in ("failed", "blocked", "needs_action", "pending") for s in streak_statuses):
                    found.append(
                        OrchestrationErrorItem(
                            round_no=last_round,
                            error_type="loop_stall",
                            severity="critical",
                            description=f"编排器连续 {streak} 轮重复执行 {prev_sig[0]}({list(prev_sig[1])}) 且无实质推进",
                            evidence=f"statuses={streak_statuses}",
                        )
                    )
                streak = 1
                prev_sig = sig
                streak_statuses = [status]
                last_round = rno
        if streak >= 3 and prev_sig and all(s in ("failed", "blocked", "needs_action", "pending") for s in streak_statuses):
            found.append(
                OrchestrationErrorItem(
                    round_no=last_round,
                    error_type="loop_stall",
                    severity="critical",
                    description=f"编排器连续 {streak} 轮重复执行 {prev_sig[0]}({list(prev_sig[1])}) 且无实质推进",
                    evidence=f"statuses={streak_statuses}",
                )
            )

    return found


def run_orchestration_qa_checker(
    ctx: Any,
    *,
    orchestration_records: list[dict[str, Any]],
    audited_window: list[dict[str, Any]],
    pr_brief: dict[str, Any] | None,
    findings: list[dict[str, Any]],
    fix_directive: FixDirective | dict[str, Any] | None,
    fix_result: dict[str, Any] | None,
    actual_patch: str,
    validation_report: dict[str, Any] | None,
    orchestration_round: int,
    qa_audit_count: int = 0,
    qa_revision_count: int = 0,
    max_qa_revisions: int = 2,
    patch_authorized_files: list[str] | None = None,
    finish_context: dict[str, Any] | None = None,
    pending_feedback: dict[str, Any] | None = None,
    tools: ToolBox | None = None,
    limits: ToolLimits | None = None,
    tier: str = "T1",
    raise_on_critical: bool = True,
) -> tuple[QACheckReport, list[dict], list[dict]]:
    """Audit new decisions and trace confirmed problems with earlier records."""
    directive: FixDirective | None = None
    if fix_directive:
        directive = (
            fix_directive
            if isinstance(fix_directive, FixDirective)
            else FixDirective.model_validate(fix_directive)
        )
    limits = limits or ToolLimits()
    tools_block = tool_protocol_block(tools.specs(), limits) if tools else ""

    det_errors = _detect_deterministic_orchestration_errors(
        audited_window,
        patch_authorized_files=patch_authorized_files,
        actual_patch=actual_patch,
    )

    messages = orchestration_qa_messages(
        audited_window=audited_window,
        pr_brief=pr_brief,
        findings=findings,
        fix_directive=directive.model_dump(mode="json") if directive else None,
        fix_result=fix_result,
        actual_patch=actual_patch,
        validation_report=validation_report,
        patch_authorized_files=patch_authorized_files,
        orchestration_round=orchestration_round,
        qa_audit_count=qa_audit_count,
        qa_revision_count=qa_revision_count,
        max_qa_revisions=max_qa_revisions,
        finish_context=finish_context,
        pending_feedback=pending_feedback,
        tools_block=tools_block,
    )
    report, costs, events = call_json_with_tools(
        ctx,
        "qa_checker",
        messages,
        QACheckReport,
        tools=tools,
        limits=limits,
        temperature=0.0,
        tier=tier,
    )

    window_rounds = [int(r.get("round_no") or 0) for r in audited_window if r.get("round_no")]
    merged_errors = list(report.orchestration_errors) + det_errors
    eff_severity: OrchestrationErrorSeverity = report.error_severity
    for err in merged_errors:
        eff_severity = _max_severity(eff_severity, err.severity)
    if eff_severity == "none" and (report.has_orchestration_error or report.verdict in ("revise", "escalate")):
        eff_severity = "critical" if report.verdict == "escalate" else "major"

    has_error = bool(merged_errors) or report.has_orchestration_error or eff_severity != "none"
    merged_drifts = list(dict.fromkeys(
        list(report.drift_details) + [e.description for e in det_errors if e.description]
    ))
    merged_redirects = list(report.redirect_instructions)
    if det_errors and eff_severity != "critical":
        merged_redirects = list(dict.fromkeys(
            [f"修正以下编排错误: {e.description}" for e in det_errors] + merged_redirects
        ))

    if eff_severity == "critical" or report.verdict == "escalate":
        eff_severity = "critical"
        next_verdict = "escalate"
    elif has_error or not report.is_aligned or report.has_scope_drift:
        if qa_revision_count >= max_qa_revisions:
            eff_severity = "critical"
            next_verdict = "escalate"
        else:
            next_verdict = "revise"
    else:
        next_verdict = "pass"

    report = report.model_copy(update={
        "audit_scope": "orchestration",
        "audited_rounds": window_rounds,
        "has_orchestration_error": has_error,
        "error_severity": eff_severity,
        "orchestration_errors": merged_errors,
        "root_cause": None,
        "verdict": next_verdict,
        "is_aligned": not has_error and report.is_aligned,
        "has_scope_drift": bool(merged_drifts) or report.has_scope_drift,
        "drift_details": merged_drifts,
        "redirect_instructions": merged_redirects,
        "alignment_score": min(report.alignment_score, 0.1 if next_verdict == "escalate" else (0.5 if has_error else 1.0)),
        "summary": report.summary or ("；".join(e.description for e in merged_errors) if merged_errors else "编排审计通过"),
    })

    if report.verdict != "pass":
        first_new_round = min(window_rounds, default=orchestration_round + 1)
        historical_records = [
            record for record in orchestration_records
            if record.get("action") == "finish" or 0 < int(record.get("round_no") or 0) < first_new_round
        ]
        if historical_records:
            try:
                history_messages = orchestration_history_messages(
                    historical_records=historical_records,
                    audited_window=audited_window,
                    finish_context=finish_context,
                    audit_report=report.model_dump(mode="json"),
                )
                root_cause, _ = call_json(
                    ctx, "qa_checker", history_messages, OrchestrationRootCause,
                    tier=tier, usage_sink=costs,
                )
            except Exception:  # noqa: BLE001 - the primary audit remains authoritative
                _log.warning("QA Checker 历史溯源调用失败，沿用增量审计结论")
            else:
                known_rounds = set(window_rounds) | {int(record["round_no"]) for record in historical_records}
                if (
                    root_cause.round_no in known_rounds
                    and root_cause.description.strip()
                    and root_cause.evidence.strip()
                ):
                    report = report.model_copy(update={"root_cause": root_cause})

    if raise_on_critical and (report.verdict == "escalate" or report.error_severity == "critical"):
        raise OrchestrationEscalationError(
            report.summary or "QA Checker 检测到严重编排错误，需人工审核并修改 PR",
            severity=report.error_severity,
            errors=[e.model_dump(mode="json") for e in report.orchestration_errors],
            qa_report=report.model_dump(mode="json"),
        )

    return report, costs, events


def run_qa_checker(
    ctx: Any,
    *,
    fix_directive: FixDirective | dict[str, Any],
    fix_result: dict[str, Any],
    actual_patch: str,
    round_no: int,
    max_fix_rounds: int,
    tools: ToolBox | None = None,
    limits: ToolLimits | None = None,
    tier: str = "T1",
) -> tuple[QACheckReport, list[dict], list[dict]]:
    """兼容旧单轮 Coder 对齐校验接口：对照 FixDirective 与工作区真实 Diff 判定是否一致。"""
    directive = (
        fix_directive
        if isinstance(fix_directive, FixDirective)
        else FixDirective.model_validate(fix_directive)
    )
    limits = limits or ToolLimits()
    tools_block = tool_protocol_block(tools.specs(), limits) if tools else ""

    # 确定性前置护栏：先检查空补丁与未授权路径越界
    det_drifts: list[str] = []
    if directive.needs_modification and not (actual_patch or "").strip():
        det_drifts.append("FixDirective 要求修改代码，但真实工作区 Diff 为空。")
    try:
        touched_paths = patch_paths(actual_patch) if (actual_patch or "").strip() else []
    except Exception as exc:  # noqa: BLE001
        touched_paths = []
        det_drifts.append(f"补丁路径解析失败: {exc}")

    allowed = set(directive.allowed_source_files) | set(directive.allowed_test_addition_files)
    if allowed:
        for path in touched_paths:
            if path not in allowed:
                det_drifts.append(f"补丁修改了 FixDirective 未授权的文件: {path}")

    prompt = qa_checker_prompt(
        fix_directive=directive.model_dump(mode="json"),
        fix_result=fix_result,
        actual_patch=actual_patch,
        round_no=round_no,
        max_fix_rounds=max_fix_rounds,
        tools_block=tools_block,
    )
    report, costs, events = call_json_with_tools(
        ctx,
        "qa_checker",
        prompt,
        QACheckReport,
        tools=tools,
        limits=limits,
        temperature=0.0,
        tier=tier,
    )

    if det_drifts:
        merged_drifts = list(dict.fromkeys(det_drifts + list(report.drift_details)))
        merged_redirects = list(dict.fromkeys(
            [f"修正以下硬性问题: {d}" for d in det_drifts] + list(report.redirect_instructions)
        ))
        next_verdict = "escalate" if round_no >= max_fix_rounds else "revise"
        report = report.model_copy(update={
            "verdict": next_verdict,
            "is_aligned": False,
            "has_scope_drift": True,
            "alignment_score": min(report.alignment_score, 0.3),
            "drift_details": merged_drifts,
            "redirect_instructions": merged_redirects,
            "summary": report.summary or "；".join(det_drifts),
        })
    elif report.verdict == "revise" and round_no >= max_fix_rounds:
        report = report.model_copy(update={
            "verdict": "escalate",
            "summary": (report.summary + "（已达到最大修复轮次上限，升级人工处理）").strip(),
        })

    if not report.item_checks and directive.target_findings:
        checks = [
            QAItemCheck(
                finding_id=str(item.get("directive_item_id") or item.get("id") or f"F-{idx:03d}"),
                addressed=(report.verdict == "pass"),
                aligned=report.is_aligned,
            )
            for idx, item in enumerate(directive.target_findings, start=1)
        ]
        report = report.model_copy(update={"item_checks": checks})

    return report, costs, events


__all__ = ["run_orchestration_qa_checker", "run_qa_checker"]
