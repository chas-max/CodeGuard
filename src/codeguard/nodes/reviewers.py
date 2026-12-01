"""Node 3 (4 路并行审查) 与 Node 4 (规则化综合 + FixDirective 下达)。"""
from __future__ import annotations

from typing import Any

from ..agents.reviewers import run_perspective_review
from ..engine.api_contract import check_api_contract
from ..engine.diff import tree_hash
from ..engine.repo_map import build_repo_map, read_context, related_files
from ..engine.rules import RuleEngine
from ..engine.static_scan import scan_tree
from ..engine.synthesis import finding_fingerprint, synthesize_reviewer_outputs
from ..engine.tests_guard import guard_tests
from ..engine.targeted_review import build_reviewer_plan
from ..errors import AgentError
from ..models import (
    REVIEWER_ROLES,
    DeterministicReport,
    Outcome,
    PerspectiveReviewOutput,
    ReviewDecision,
    ReviewerMemory,
    ReviewerRole,
    ReviewVerdict,
)
from ..orchestration.tasks import Task, TaskStatus
from ..state import ReviewState
from ._helpers import (
    base_root_path,
    build_role_toolbox,
    changed_paths_from_state,
    emit_event,
    load_state_policy,
    make_issue,
    now_iso,
    parallel_cost_update,
    repo_root_path,
    safe_tree_hash,
    tier_from_state,
    tool_limits_for,
    tool_update,
    update_progress,
)
from .orchestrator import record_agent_result


def _refresh_deterministic_report(state: ReviewState, ctx: Any) -> dict[str, Any] | None:
    """修复后树哈希变化时，重跑快速确定性扫描，确保已修复静态/规则项在复审中转为 resolved。"""
    root = repo_root_path(state)
    base = base_root_path(state)
    policy = load_state_policy(state)
    changed_dicts = list(state.get("changed_files") or [])
    known_paths = {item.get("path", "") for item in changed_dicts if isinstance(item, dict) and item.get("path")}
    all_paths = list(dict.fromkeys(changed_paths_from_state(state) + list(state.get("fix_files") or [])))
    for rel in all_paths:
        if rel not in known_paths:
            changed_dicts.append({"path": rel, "status": "modified"})
    pr_dict = dict(state.get("pr_context") or {})
    diff_text = str(state.get("diff_text") or "")

    tasks = [
        Task("static", "dispatch_reviewers", lambda: scan_tree(root, all_paths, base_root=base), timeout_sec=60),
        Task(
            "rules",
            "dispatch_reviewers",
            lambda: RuleEngine(policy).evaluate(pr_dict, changed_dicts, diff_text, base_root=base, head_root=root),
            timeout_sec=60,
        ),
        Task("api", "dispatch_reviewers", lambda: check_api_contract(base, root, all_paths), timeout_sec=60),
        Task("tests_guard", "dispatch_reviewers", lambda: guard_tests(base, root, all_paths), timeout_sec=60),
    ]
    outcome = ctx.coordinator.run_stage(tasks, deadline=None)
    results = dict(outcome.results)
    if any(not results.get(tid) or results[tid].status != TaskStatus.ok for tid in ("static", "rules", "api", "tests_guard")):
        return None
    static_rep: DeterministicReport = results["static"].value
    det_findings = (
        list(static_rep.findings)
        + list(results["rules"].value)
        + list(results["api"].value)
        + list(results["tests_guard"].value)
    )
    det_report = DeterministicReport(
        findings=det_findings,
        tree_hash=tree_hash(root),
        scanned_files=static_rep.scanned_files,
        notes=list(static_rep.notes),
    )
    return det_report.model_dump(mode="json")


def dispatch_reviewers(state: ReviewState, ctx: Any) -> dict[str, Any]:
    """分发节点：切换全量/增量模式、按需刷新修复后确定性扫描并清空当轮 reviewer_outputs。"""
    job_id = state.get("job_id", "")
    next_round = int(state.get("review_round", 0)) + 1
    targeted = state.get("reviewer_strategy") == "targeted"
    incremental = next_round > 1 and bool(state.get("fix_patch")) and (
        not targeted or bool(state.get("reviewer_full_review_done"))
    )
    round_mode = "incremental" if incremental else "full"
    active_diff = str(state.get("fix_patch") or "") if incremental else str(state.get("diff_text") or "")
    update: dict[str, Any] = {
        "review_round": next_round,
        "review_round_mode": round_mode,
        "active_diff": active_diff,
        "reviewer_outputs": {"__reset__": True},
        "events": [{"event": "dispatch_reviewers", "round": next_round, "mode": round_mode, "timestamp": now_iso()}],
    }
    current_hash = safe_tree_hash(state) if targeted or state.get("candidate") == "fix" else ""
    report = state.get("deterministic_report") or {}
    if state.get("candidate") == "fix" and current_hash and report.get("tree_hash") != current_hash:
        refreshed = _refresh_deterministic_report(state, ctx)
        if refreshed is not None:
            update["deterministic_report"] = report = refreshed
    orch_roles = [r for r in (state.get("orchestrator_selected_reviewers") or []) if r in REVIEWER_ROLES]
    orch_mode = str(state.get("orchestrator_dispatch_mode") or "")
    selected = len(orch_roles) if orch_roles else len(REVIEWER_ROLES)
    if targeted:
        plan = build_reviewer_plan(
            state, root=repo_root_path(state), base=base_root_path(state), policy=load_state_policy(state),
            deterministic_report=report, tree_hash=current_hash, round_mode=round_mode, active_diff=active_diff,
        )
        if orch_roles and orch_mode in ("single", "subset") and not plan.get("syntax_blocked"):
            sel_map = dict(plan.get("selection") or {})
            inputs_map = dict(plan.get("inputs") or {})
            skipped_map = dict(plan.get("skipped") or {})
            new_sel = {}
            for r in orch_roles:
                new_sel[r] = sel_map.get(r) or "orchestrator_selected"
                if r not in inputs_map:
                    inputs_map[r] = {
                        "diff_text": active_diff[:35000],
                        "repo_context": "",
                        "rules": [],
                        "incomplete": False,
                    }
                skipped_map.pop(r, None)
            for r in REVIEWER_ROLES:
                if r not in new_sel and r not in skipped_map:
                    skipped_map[r] = "not_selected_by_orchestrator"
            plan = {
                **plan,
                "selection": new_sel,
                "required": [r for r in (plan.get("required") or []) if r in new_sel] or list(new_sel),
                "inputs": inputs_map,
                "skipped": skipped_map,
            }
        known_findings = [
            *(report.get("findings") or []),
            *(item for item in state.get("findings") or [] if item.get("lifecycle", "open") == "open"
              and (item.get("source") != "deterministic" or report.get("tree_hash") != current_hash)),
        ]
        known_findings = list({item.get("id") or item.get("message"): item for item in known_findings}.values())
        plan["known_findings"] = [{
            **{key: item.get(key) for key in ("id", "path", "line", "category", "group", "root_cause")},
            "message": str(item.get("message") or "")[:180],
        } for item in known_findings[:30]]
        update["reviewer_plan"] = plan
        update["reviewer_coverage"] = {
            "status": "pending", "tree_hash": safe_tree_hash(state, exact=True), "completed": [],
        }
        selected = len(plan["selection"])
    update_progress(ctx, job_id, f"Node 3: 第 {next_round} 轮 {selected} 路审查（{round_mode}）", 35)
    return update


def make_reviewer_node(role: ReviewerRole):
    """构造单一审查视角 LangGraph 并行节点；只写入所属 key 与增量指标。"""

    def _node(state: ReviewState, ctx: Any) -> dict[str, Any]:
        root = repo_root_path(state)
        policy = load_state_policy(state)
        targeted_input = None
        if state.get("reviewer_strategy") == "targeted":
            plan = state.get("reviewer_plan") or {}
            targeted_input = dict((plan.get("inputs") or {}).get(role) or {"incomplete": True})
            targeted_input["known_findings"] = plan.get("known_findings") or []
            repo_context = str(targeted_input.get("repo_context") or "")
        else:
            repo_map = state.get("repo_map") or build_repo_map(root)
            changed = changed_paths_from_state(state)
            fix_files = list(state.get("fix_files") or [])
            focus_paths = list(dict.fromkeys(fix_files + changed))
            rel_files = related_files(root, repo_map, focus_paths, limit=16)
            repo_context = read_context(root, rel_files, max_chars_per_file=4000, max_total=24000)

        memories = state.get("reviewer_memories") or {}
        raw_mem = memories.get(role) or {"role": role}
        memory = ReviewerMemory.model_validate({"role": role, **raw_mem})
        round_no = int(state.get("review_round", 1) or 1)
        round_mode = str(state.get("review_round_mode") or "full")
        diff_text = str(
            (state.get("active_diff") or state.get("diff_text") or "")
            if targeted_input is None else targeted_input.get("diff_text") or ""
        )

        tools = build_role_toolbox(ctx, role, state, root)
        limits = tool_limits_for(policy, tier=tier_from_state(state))

        spent: list[dict] = []
        try:
            output, costs, events = run_perspective_review(
                ctx,
                role=role,
                pr_brief=state.get("pr_brief") or {},
                diff_text=diff_text,
                repo_context=repo_context,
                guidance=state.get("review_guidance", ""),
                deterministic_findings=list((state.get("deterministic_report") or {}).get("findings") or []),
                memory=memory,
                round_no=round_no,
                round_mode=round_mode,
                tools=tools,
                limits=limits,
                tier=tier_from_state(state),
                usage_sink=spent,
                **({"targeted_input": targeted_input} if targeted_input is not None else {}),
            )
        except (AgentError, Exception) as exc:  # noqa: BLE001
            # 单个并行分支失败不拖垮其它 3 个分支；交由 synthesize_findings 统一判定降级/失败
            fallback = PerspectiveReviewOutput(
                role=role,
                needs_modification=False,
                summary=f"unavailable: {exc}",
                findings=[],
                confidence=0.0,
                coverage_status="incomplete",
            )
            output, costs, events = fallback, spent, []
            issues = [make_issue(role, "llm_error", str(exc))]
        else:
            issues = []

        new_fps = list(dict.fromkeys(
            list(memory.raised_fingerprints)
            + [finding_fingerprint(item) for item in output.findings]
        ))[-100:]
        new_notes = list(dict.fromkeys(
            list(memory.notes) + list(output.memory_notes)
        ))[-30:]
        updated_memory = memory.model_copy(update={
            "rounds_completed": memory.rounds_completed + 1,
            "raised_fingerprints": new_fps,
            "notes": new_notes,
        })

        serialized = output.model_dump(mode="json")
        serialized["usage"] = {
            "calls": len(costs),
            **{name: (sum(item[name] for item in costs)
                      if all(type(item.get(name)) is int for item in costs) else None)
               for name in ("input_tokens", "output_tokens")},
        }
        update: dict[str, Any] = {
            "reviewer_outputs": {role: serialized},
        }
        if issues:
            update["agent_issues"] = issues
        else:
            update["reviewer_memories"] = {role: updated_memory.model_dump(mode="json")}
        update.update(tool_update(events))
        update.update(parallel_cost_update(costs))
        return update

    _node.__name__ = role
    return _node


def _sync_resolved_memories(
    memories: dict[str, dict],
    newly_resolved: list[dict],
) -> dict[str, dict]:
    """将已收敛解决的问题指纹写入各 Reviewer 短期记忆的 resolved_fingerprints。"""
    if not newly_resolved:
        return {}
    resolved_fps = [finding_fingerprint(item) for item in newly_resolved]
    updated: dict[str, dict] = {}
    for role in REVIEWER_ROLES:
        raw = memories.get(role) or {"role": role}
        mem = ReviewerMemory.model_validate({"role": role, **raw})
        merged_res = list(dict.fromkeys(list(mem.resolved_fingerprints) + resolved_fps))[-100:]
        updated[role] = mem.model_copy(update={"resolved_fingerprints": merged_res}).model_dump(mode="json")
    return updated


def synthesize_findings(state: ReviewState, ctx: Any) -> dict[str, Any]:
    """Node 4：规则化综合 4 路审查结论、Grounding 过滤、融合去重并生成 FixDirective。"""
    job_id = state.get("job_id", "")
    update_progress(ctx, job_id, "Node 4: 规则综合 4 路审查结果与生成修复工单...", 50)
    root = repo_root_path(state)
    policy = load_state_policy(state)
    repo_map = state.get("repo_map") or build_repo_map(root)
    repo_files = {item["path"] for item in repo_map.get("files", [])}
    outputs = dict(state.get("reviewer_outputs") or {})
    targeted = state.get("reviewer_strategy") == "targeted"
    plan = state.get("reviewer_plan") or {}
    current_hash = safe_tree_hash(state)
    deterministic_fresh = bool(current_hash and current_hash == (state.get("deterministic_report") or {}).get("tree_hash"))
    statistics: dict[str, Any] = {}
    coverage_hash = safe_tree_hash(state, exact=True) if targeted else current_hash

    # 汇总预算超限检查（并行分支不直接写标量 budget_exceeded）
    total_cost = sum(float(e.get("cost_cny", 0.0)) for e in (state.get("budget_events") or []))
    budget_exceeded = total_cost >= float(getattr(ctx.cfg, "budget_max_cny", 10.0))
    if budget_exceeded and not targeted:
        return {
            "budget_exceeded": True,
            "error": "budget_exceeded",
            "outcome": Outcome.infra_failed.value,
            "status": "budget_exceeded",
        }

    # 若当轮被调度的审查分支均不可用，fail closed 标记 infra_failed
    orch_roles = [r for r in (state.get("orchestrator_selected_reviewers") or []) if r in REVIEWER_ROLES]
    active_roles = list((plan.get("selection") or {}).keys()) if targeted else (orch_roles or list(REVIEWER_ROLES))
    unavailable_count = sum(
        1 for role in active_roles
        if str((outputs.get(role) or {}).get("summary", "")).startswith("unavailable:")
    )
    if not targeted and active_roles and unavailable_count == len(active_roles):
        return {
            "status": "failed",
            "error": "本轮调度的 Reviewer Agent 均不可用",
            "outcome": Outcome.infra_failed.value,
            **record_agent_result(
                state,
                agent="reviewers",
                status="failed",
                summary="本轮调度的 Reviewer Agent 均不可用",
                detail={"roles": active_roles},
            ),
        }

    det_findings = list((state.get("deterministic_report") or {}).get("findings") or [])
    previous = list(state.get("findings") or [])
    partition = state.get("code_partition") or {}
    changed = changed_paths_from_state(state)
    related = related_files(root, repo_map, changed, limit=20)
    allowed_sources = [p for p in dict.fromkeys(list(partition.get("source_files") or []) + changed + related)]
    candidate_tests = list(dict.fromkeys(
        list(partition.get("test_files") or [])
        + [p for p in related if p in set(repo_map.get("test_files") or [])]
    ))

    round_no = int(state.get("review_round", 1) or 1)
    reconciled, newly_resolved, directive, notes = synthesize_reviewer_outputs(
        reviewer_outputs=outputs,
        deterministic_findings=det_findings,
        previous_findings=previous,
        root=root,
        repo_files=repo_files,
        max_nits=policy.review.max_nits,
        block_threshold=policy.gates.semantic_block_threshold,
        round_no=round_no,
        allowed_source_files=allowed_sources,
        candidate_test_files=candidate_tests,
        targeted=targeted,
        deterministic_fresh=deterministic_fresh,
        rules=((plan.get("inputs") or {}).get("review_architecture") or {}).get("rules"),
        fix_patch=state.get("fix_patch") or "",
        statistics=statistics,
    )

    blocking = [
        item for item in reconciled
        if item.get("lifecycle", "open") == "open" and item.get("blocking")
    ]
    max_rounds = int(getattr(ctx.cfg, "max_review_rounds", 5) or 5)
    max_fixes = int(getattr(ctx.cfg, "max_fix_rounds", 5) or 5)

    escalation_reason = str(state.get("escalation_reason") or "")
    fix_round_cur = int(state.get("fix_round", 0) or 0)
    if directive.needs_modification and (
        fix_round_cur >= max_fixes or (round_no >= max_rounds and fix_round_cur > 0)
    ):
        escalation_reason = "达到最大审查/修复轮次上限，仍存在未收敛问题，需人工介入"

    verdict = ReviewVerdict.approve if not blocking else ReviewVerdict.request_changes
    review_decision = ReviewDecision(
        verdict=verdict,
        confidence=0.9 if not blocking else 0.85,
        summary=directive.summary,
        findings=[],  # blocking/advisory 全量在 state["findings"] 维护，避免 approve validator 冲突
        fix_instructions=directive.acceptance_criteria,
        residual_risks=notes[:20],
    )

    resolved_mem_updates = _sync_resolved_memories(
        state.get("reviewer_memories") or {}, newly_resolved,
    )
    update: dict[str, Any] = {
        "findings": reconciled,
        "finding_history": newly_resolved,
        "blocking_findings": blocking,
        "fix_directive": directive.model_dump(mode="json"),
        "review_decision": review_decision.model_dump(mode="json"),
        "reviewed_sha": state.get("head_sha", ""),
        "reviewed_tree_hash": current_hash,
        "escalation_reason": escalation_reason,
        "status": "synthesized",
        "events": [{
            "event": "synthesized",
            "round": round_no,
            "blocking": len(blocking),
            "needs_modification": directive.needs_modification,
            "timestamp": now_iso(),
        }],
    }
    if targeted:
        selected = plan.get("selection") or {}
        required = list(plan.get("required") or [])
        completed = [
            role for role in selected
            if (outputs.get(role) or {}).get("coverage_status") == "complete"
        ]
        invalid_roles = statistics.pop("invalid_roles", [])
        completed = [role for role in completed if role not in invalid_roles]
        syntax_blocked = bool(plan.get("syntax_blocked"))
        coverage_ready = (
            bool(plan) and bool(coverage_hash)
            and coverage_hash == (state.get("reviewer_coverage") or {}).get("tree_hash")
            and deterministic_fresh and not budget_exceeded and not syntax_blocked
            and set(required) <= set(completed)
            and set(selected) <= set(completed)
        )
        update.update({
            "reviewer_plan": {**plan, "inputs": {}, "known_findings": []},
            "reviewer_full_review_done": bool(state.get("reviewer_full_review_done") or (
                coverage_ready and required and state.get("review_round_mode") == "full"
            )),
            "reviewer_coverage": {
                "tree_hash": coverage_hash, "status": "complete" if coverage_ready else "incomplete",
                "completed": completed,
            },
        })
        if budget_exceeded:
            update.update(budget_exceeded=True, outcome=Outcome.infra_failed.value, error="budget_exceeded")
        elif not coverage_ready and not syntax_blocked:
            update.update(
                outcome=Outcome.blocked_human.value,
                error="当前候选树的 Reviewer 覆盖不足，需重新审查",
            )
        if not coverage_ready:
            update["reviewed_tree_hash"] = ""
    else:
        orch_roles = [r for r in (state.get("orchestrator_selected_reviewers") or []) if r in REVIEWER_ROLES]
        selected = dict.fromkeys(orch_roles or REVIEWER_ROLES, "full")
        required = []
        completed = [role for role in selected if (outputs.get(role) or {}).get("coverage_status") == "complete"]
        syntax_blocked = False
        statistics.pop("invalid_roles", None)
    roles = {
        role: {
            "status": "complete" if role in completed else "incomplete" if role in selected else "skipped",
            "required": role in required,
            "reason": selected.get(role) or (plan.get("skipped") or {}).get(role) or (
                "syntax_blocked" if syntax_blocked else "not_applicable"
            ),
            **{key: ((outputs.get(role) or {}).get("usage") or {}).get(key, 0)
               for key in ("calls", "input_tokens", "output_tokens")},
        }
        for role in REVIEWER_ROLES
    }
    update["reviewer_rounds"] = [{
        "round": round_no, "mode": state.get("review_round_mode", "full"),
        "tree_hash": coverage_hash, "strategy": "targeted" if targeted else "full", "roles": roles,
        "checked_rules": plan.get("checked_rules") or [], **statistics,
    }]
    if resolved_mem_updates:
        update["reviewer_memories"] = resolved_mem_updates
    rev_status = (
        "needs_action"
        if directive.needs_modification
        else ("blocked" if (directive.non_fixable_blockers or escalation_reason) else "ok")
    )
    update.update(record_agent_result(
        state,
        agent="reviewers",
        status=rev_status,
        summary=(
            f"第 {round_no} 轮审查完成（角色={list(selected)}）："
            f"blocking={len(blocking)}，可自动修复={len(directive.target_findings)}，"
            f"不可自动修复={len(directive.non_fixable_blockers)}"
        ),
        detail={
            "review_round": round_no,
            "roles": list(selected),
            "blocking_count": len(blocking),
            "needs_modification": directive.needs_modification,
            "fixable_count": len(directive.target_findings),
            "non_fixable_count": len(directive.non_fixable_blockers),
        },
    ))
    emit_event(ctx, job_id, "synthesized", {
        "round": round_no,
        "blocking": len(blocking),
        "needs_modification": directive.needs_modification,
    })
    return update


review_logic = make_reviewer_node("review_logic")
review_security = make_reviewer_node("review_security")
review_architecture = make_reviewer_node("review_architecture")
review_tests = make_reviewer_node("review_tests")

__all__ = [
    "dispatch_reviewers",
    "review_logic",
    "review_security",
    "review_architecture",
    "review_tests",
    "synthesize_findings",
    "make_reviewer_node",
]
