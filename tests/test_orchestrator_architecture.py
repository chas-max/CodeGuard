"""多 Agent 编排架构与每 5 轮 QA Checker 编排审计测试。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from codeguard.agents.qa_checker import run_orchestration_qa_checker
from codeguard.config import load_settings
from codeguard.errors import OrchestrationEscalationError
from codeguard.graph import make_checkpointer
from codeguard.models import (
    FileChange,
    OrchestrationRecord,
    OrchestratorDecision,
    PullRequestContext,
    QACheckReport,
)
from codeguard.nodes import ReviewNodes
from codeguard.nodes.fix_qa import qa_checker_node
from codeguard.prompts.orchestrator import orchestrator_system_prompt
from codeguard.prompts.qa_checker import orchestration_qa_system_prompt
from codeguard.runtime import CodeGuardRuntime
from tests.fakes import (
    ORCH_CALL_PR_READER_JSON,
    ORCH_CALL_REVIEWERS_JSON,
    ORCH_FINISH_JSON,
    PR_BRIEF_MEDIUM_JSON,
    QA_PASS_JSON,
    REVIEW_PASS_JSON,
    FakeGitHub,
    FakeProvider,
    FakeSandbox,
    init_git,
    make_fixture_repo,
    v2_provider_map,
)

_JSON_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def _extract_few_shots(text: str) -> list[dict]:
    marker = "参考案例（Few-Shot）"
    assert marker in text
    section = text.split(marker, 1)[1]
    blocks = _JSON_BLOCK_RE.findall(section)
    assert len(blocks) == 4
    return [json.loads(b) for b in blocks]


def test_orchestrator_and_qa_prompts_markdown_and_few_shots_valid():
    orch_sys = orchestrator_system_prompt()
    assert orch_sys.startswith("# CodeGuard 中央编排调度官")
    assert "## 可调度 Agent 清单与职责分工" in orch_sys
    assert "## 能力边界与编排红线" in orch_sys
    assert "## 决策判断标准" in orch_sys
    assert "## 输出规范" in orch_sys
    for block in _extract_few_shots(orch_sys):
        OrchestratorDecision.model_validate(block)

    qa_sys = orchestration_qa_system_prompt()
    assert qa_sys.startswith("# CodeGuard 编排元监督审计官")
    assert "## 核心审计职责" in qa_sys
    assert "## 能力边界与不可信数据约束" in qa_sys
    assert "## 错误严重等级判定与处置规则" in qa_sys
    assert "## 输出规范" in qa_sys
    qa_blocks = _extract_few_shots(qa_sys)
    for block in qa_blocks:
        QACheckReport.model_validate(block)
    assert any(b.get("error_severity") == "critical" and b.get("verdict") == "escalate" for b in qa_blocks)
    assert any(b.get("error_severity") in ("minor", "major") and b.get("verdict") == "revise" for b in qa_blocks)


def test_orchestrator_selects_single_reviewer_and_records_result(tmp_path: Path):
    base, head = make_fixture_repo(tmp_path)
    cfg = load_settings(
        data_dir=tmp_path / "data",
        checkpoint_path=tmp_path / "ck.db",
        sandbox_backend="fake",
        merge_mode="auto",
    )
    single_sec = json.dumps({
        "action": "call_reviewers",
        "reviewer_mode": "single",
        "selected_reviewers": ["review_security"],
        "reason": "仅需定向复核安全边界",
        "expected_goal": "核查 calc.py 信任边界",
        "confidence": 0.94,
    }, ensure_ascii=False)
    provider = FakeProvider(v2_provider_map(
        pr_brief=PR_BRIEF_MEDIUM_JSON,
        overrides={
            "orchestrator": [ORCH_CALL_PR_READER_JSON, single_sec, ORCH_FINISH_JSON],
        },
    ))
    nodes = ReviewNodes(cfg, llm_provider=provider, github=FakeGitHub(), sandbox=FakeSandbox())
    rt = CodeGuardRuntime(cfg, nodes=nodes, checkpointer=make_checkpointer(tmp_path / "ck.db"))
    pr = PullRequestContext(
        repo="acme/repo", number=11, base_ref="main", base_sha="a" * 40,
        head_ref="feat/sec", head_sha="b" * 40, title="feat: calc",
        changed_files=[FileChange(path="calc.py")],
    )
    snap = rt.start(pr, "job-single-rev", repo_root=str(head), base_root=str(base))
    if not snap["done"]:
        snap = rt.resume("job-single-rev", {"approved": True, "approver": "reviewer-b"})
    values = snap["values"]
    assert snap["done"], values.get("error")
    assert values["outcome"] == "MERGED"
    assert values["orchestration_round"] == 2
    records = values["orchestration_records"]
    assert [r["action"] for r in records] == ["call_pr_reader", "call_reviewers"]
    assert records[1]["targets"] == ["review_security"]
    assert records[1]["dispatch_mode"] == "single"
    assert records[1]["reason"] == "仅需定向复核安全边界"
    assert records[1]["result_status"] == "ok"
    assert "review_security" in records[1]["result_summary"]
    # 验证未调用另外 3 个检查 Agent
    roles_diag = values["reviewer_rounds"][0]["roles"]
    assert roles_diag["review_security"]["status"] == "complete"
    assert roles_diag["review_logic"]["status"] == "skipped"
    assert roles_diag["review_architecture"]["status"] == "skipped"
    assert roles_diag["review_tests"]["status"] == "skipped"
    assert values["qa_audit_count"] == 1
    assert values["last_qa_audited_round"] == 2
    assert values["qa_report"]["audited_rounds"] == [1, 2]
    qa_prompt = nodes.llm("qa_checker").messages_history[0][1].content
    assert "检查完成，进入验证与交付" in qa_prompt
    assert "仅需定向复核安全边界" in qa_prompt
    event_names = [event.get("event") for event in values["events"]]
    assert event_names.index("qa_checked") < event_names.index("verify_gate_passed")
    # 验证 orchestrator 收到 SystemMessage + HumanMessage
    orch_llm = nodes.llm("orchestrator")
    assert isinstance(orch_llm.messages_history[0][0], SystemMessage)
    assert isinstance(orch_llm.messages_history[0][1], HumanMessage)


def test_orchestrator_parallel_four_reviewers_then_coder_then_rereview(tmp_path: Path):
    base, head = make_fixture_repo(tmp_path)
    (head / "calc.py").write_text("def divide_safe(a: float, b: float) -> float:\n    return a / b\n", encoding="utf-8")
    init_git(head)

    issue = json.dumps({
        "role": "review_logic",
        "needs_modification": True,
        "summary": "缺少 b == 0 检查",
        "findings": [{
            "category": "correctness",
            "severity": "major",
            "blocking": True,
            "path": "calc.py",
            "line": 2,
            "message": "b == 0 除零异常",
            "evidence": "calc.py:2 return a / b",
            "suggestion": "增加 b == 0 守卫",
            "confidence": 0.95,
        }],
        "memory_notes": [],
        "confidence": 0.95,
    }, ensure_ascii=False)
    call_coder = json.dumps({
        "action": "call_coder",
        "reason": "发现阻塞项，调度 coder 修复",
        "expected_goal": "修复除零缺陷",
        "confidence": 0.95,
    }, ensure_ascii=False)
    coder_fix = json.dumps({
        "addressed_finding_ids": ["F-001"],
        "edits": [{
            "path": "calc.py",
            "search": "    return a / b",
            "replace": "    if b == 0:\n        return 0.0\n    return a / b",
        }],
        "modified_files": ["calc.py"],
        "explanation": "补齐 b == 0 守卫",
        "self_check_passed": True,
    }, ensure_ascii=False)

    cfg = load_settings(
        data_dir=tmp_path / "data",
        checkpoint_path=tmp_path / "ck.db",
        sandbox_backend="fake",
        merge_mode="auto",
    )
    provider = FakeProvider(v2_provider_map(
        pr_brief=PR_BRIEF_MEDIUM_JSON,
        rounds=2,
        overrides={
            "orchestrator": [
                ORCH_CALL_PR_READER_JSON,
                ORCH_CALL_REVIEWERS_JSON,
                call_coder,
                ORCH_CALL_REVIEWERS_JSON,
                ORCH_FINISH_JSON,
            ],
            "review_logic": [issue, REVIEW_PASS_JSON],
            "coder": [coder_fix],
        },
    ))
    nodes = ReviewNodes(cfg, llm_provider=provider, github=FakeGitHub(), sandbox=FakeSandbox())
    rt = CodeGuardRuntime(cfg, nodes=nodes, checkpointer=make_checkpointer(tmp_path / "ck.db"))
    pr = PullRequestContext(
        repo="acme/repo", number=12, base_ref="main", base_sha="a" * 40,
        head_ref="fix/div", head_sha="b" * 40, title="fix: div",
        changed_files=[FileChange(path="calc.py")],
    )
    snap = rt.start(pr, "job-parallel-loop", repo_root=str(head), base_root=str(base))
    if not snap["done"]:
        snap = rt.resume("job-parallel-loop", {"approved": True, "approver": "reviewer-b"})
    values = snap["values"]
    assert snap["done"], values.get("error")
    assert values["outcome"] == "MERGED"
    assert values["orchestration_round"] == 4
    assert [r["action"] for r in values["orchestration_records"]] == [
        "call_pr_reader", "call_reviewers", "call_coder", "call_reviewers",
    ]
    assert values["orchestration_records"][1]["dispatch_mode"] == "parallel_all"
    assert values["orchestration_records"][2]["result_status"] == "ok"
    assert values["qa_audit_count"] == 1


def test_qa_checker_audits_every_5_rounds_and_redirects_on_minor_major(tmp_path: Path):
    base, head = make_fixture_repo(tmp_path)
    cfg = load_settings(
        data_dir=tmp_path / "data",
        checkpoint_path=tmp_path / "ck.db",
        sandbox_backend="fake",
        merge_mode="auto",
        qa_audit_interval=5,
    )
    single_logic = json.dumps({
        "action": "call_reviewers",
        "reviewer_mode": "single",
        "selected_reviewers": ["review_logic"],
        "reason": "单路逻辑检查",
        "expected_goal": "检查逻辑",
        "confidence": 0.9,
    }, ensure_ascii=False)
    single_sec = json.dumps({
        "action": "call_reviewers",
        "reviewer_mode": "single",
        "selected_reviewers": ["review_security"],
        "reason": "按 QA Checker 纠偏补调安全检查",
        "expected_goal": "完成安全审计",
        "confidence": 0.95,
    }, ensure_ascii=False)
    qa_revise = json.dumps({
        "audit_scope": "orchestration",
        "audited_rounds": [1, 2, 3, 4, 5],
        "has_orchestration_error": True,
        "error_severity": "major",
        "orchestration_errors": [{
            "round_no": 4,
            "error_type": "skipped_review",
            "severity": "major",
            "description": "前 5 轮漏调 review_security",
            "evidence": "rounds 2-5 仅调了 review_logic",
        }],
        "verdict": "revise",
        "is_aligned": False,
        "has_scope_drift": True,
        "alignment_score": 0.5,
        "redirect_instructions": ["请立即调度 review_security 完成安全检查"],
        "summary": "发现 major 级编排错误，要求编排 Agent 补调 review_security",
    }, ensure_ascii=False)

    provider = FakeProvider(v2_provider_map(
        pr_brief=PR_BRIEF_MEDIUM_JSON,
        rounds=6,
        overrides={
            # 第 1-5 轮：1 次 pr_reader + 4 次 single review_logic -> 第 5 轮触发 QA revise
            # 第 6 轮：收到 QA 纠偏后调度 single review_security，随后 finish
            "orchestrator": [
                ORCH_CALL_PR_READER_JSON,
                single_logic,
                single_logic,
                single_logic,
                single_logic,
                single_sec,
                ORCH_FINISH_JSON,
            ],
            "qa_checker": [qa_revise, QA_PASS_JSON],
        },
    ))
    nodes = ReviewNodes(cfg, llm_provider=provider, github=FakeGitHub(), sandbox=FakeSandbox())
    rt = CodeGuardRuntime(cfg, nodes=nodes, checkpointer=make_checkpointer(tmp_path / "ck.db"))
    pr = PullRequestContext(
        repo="acme/repo", number=13, base_ref="main", base_sha="a" * 40,
        head_ref="feat/qa-revise", head_sha="b" * 40, title="feat: qa revise",
        changed_files=[FileChange(path="calc.py")],
    )
    snap = rt.start(pr, "job-qa-5-revise", repo_root=str(head), base_root=str(base))
    if not snap["done"]:
        snap = rt.resume("job-qa-5-revise", {"approved": True, "approver": "reviewer-b"})
    values = snap["values"]
    assert snap["done"], values.get("error")
    assert values["outcome"] == "MERGED"
    assert values["orchestration_round"] == 6
    assert values["qa_audit_count"] == 2
    assert values["last_qa_audited_round"] == 6
    assert [report["audited_rounds"] for report in values["qa_history"]] == [[1, 2, 3, 4, 5], [6]]
    # 验证第 6 轮编排记录应用了 QA 反馈，且第 6 轮 orchestrator prompt 中收到了 qa_feedback
    assert values["orchestration_records"][5]["qa_feedback_applied"]
    orch_prompts = nodes.llm("orchestrator").prompts
    assert "请立即调度 review_security 完成安全检查" in orch_prompts[5]
    # 验证 QA Checker 收到了前 5 轮完整编排记录
    qa_llm = nodes.llm("qa_checker")
    assert len(qa_llm.prompts) == 2
    assert "单路逻辑检查" in qa_llm.prompts[0]
    final_prompt = qa_llm.messages_history[1][1].content
    assert "单路逻辑检查" not in final_prompt
    assert "按 QA Checker 纠偏补调安全检查" in final_prompt


@pytest.mark.parametrize("trace_succeeds", [True, False])
def test_finish_audit_traces_history_only_after_an_error_and_routes_back(tmp_path: Path, trace_succeeds: bool):
    base, head = make_fixture_repo(tmp_path)
    cfg = load_settings(
        data_dir=tmp_path / "data",
        checkpoint_path=tmp_path / "ck.db",
        sandbox_backend="fake",
        merge_mode="auto",
        qa_audit_interval=2,
    )
    initial_review = json.dumps({
        "action": "call_reviewers",
        "reviewer_mode": "single",
        "selected_reviewers": ["review_logic"],
        "reason": "首次审查仅查看业务逻辑",
    }, ensure_ascii=False)
    qa_revise = json.dumps({
        "verdict": "revise",
        "error_severity": "major",
        "summary": "结案依据缺少测试审查",
        "redirect_instructions": ["补做测试审查"],
    }, ensure_ascii=False)
    root_cause = {
        "round_no": 2,
        "description": "首次审查缩小范围时漏掉测试视角",
        "evidence": "第 2 轮只选择 review_logic",
    }
    provider = FakeProvider(v2_provider_map(overrides={
        "orchestrator": [
            ORCH_CALL_PR_READER_JSON, initial_review, ORCH_FINISH_JSON,
            ORCH_CALL_REVIEWERS_JSON, ORCH_FINISH_JSON,
        ],
        "qa_checker": [QA_PASS_JSON, qa_revise, json.dumps(root_cause) if trace_succeeds else "invalid JSON", QA_PASS_JSON],
        "review_logic": [REVIEW_PASS_JSON, REVIEW_PASS_JSON],
    }))
    nodes = ReviewNodes(cfg, llm_provider=provider, github=FakeGitHub(), sandbox=FakeSandbox())
    runtime = CodeGuardRuntime(cfg, nodes=nodes)
    pr = PullRequestContext(
        repo="acme/repo", number=15, base_ref="main", base_sha="a" * 40,
        head_ref="feat/finish-audit", head_sha="b" * 40, title="feat: calc",
        changed_files=[FileChange(path="calc.py")],
    )
    snap = runtime.start(pr, "job-finish-audit", repo_root=str(head), base_root=str(base))
    if not snap["done"]:
        snap = runtime.resume("job-finish-audit", {"approved": True, "approver": "reviewer-b"})
    values = snap["values"]
    assert snap["done"] and values["outcome"] == "MERGED", values.get("error")
    audits = values["qa_history"]
    assert [report["audited_rounds"] for report in audits] == [[1, 2], [], [3]]
    assert [report["verdict"] for report in audits] == ["pass", "revise", "pass"]
    assert audits[1]["root_cause"] == (root_cause if trace_succeeds else None)
    assert values["orchestration_records"][1]["result_summary"].startswith("第 1 轮")
    first_check, finish_check, trace, final_check = [
        messages[1].content for messages in nodes.llm("qa_checker").messages_history
    ]
    assert "首次审查仅查看业务逻辑" in first_check
    assert "首次审查仅查看业务逻辑" not in finish_check
    assert "检查完成，进入验证与交付" in finish_check
    assert '"reviewed_current_tree": true' in finish_check
    assert "首次审查仅查看业务逻辑" in trace
    assert "结案依据缺少测试审查" in trace
    assert "首次审查仅查看业务逻辑" not in final_check
    corrective_prompt = nodes.llm("orchestrator").prompts[3]
    assert "补做测试审查" in corrective_prompt
    assert ("首次审查缩小范围时漏掉测试视角" in corrective_prompt) == trace_succeeds


@pytest.mark.parametrize("authorized_files, verdict", [(["calc.py"], "pass"), (["other.py"], "revise")])
def test_qa_checks_patch_against_its_original_authorization(
    tmp_path: Path, authorized_files: list[str], verdict: str,
):
    cfg = load_settings(data_dir=tmp_path / "data", sandbox_backend="fake")
    nodes = ReviewNodes(
        cfg, llm_provider=FakeProvider({"qa_checker": [QA_PASS_JSON]}),
        github=FakeGitHub(), sandbox=FakeSandbox(),
    )
    state = {
        "repo_root": str(tmp_path),
        "orchestrator_decision": {"action": "finish"},
        "orchestration_round": 2,
        "last_qa_audited_round": 2,
        "fix_directive": {"round_no": 2, "allowed_source_files": ["other.py"]},
        "fix_patch": "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-a\n+b\n",
        "fix_result": {"tree_hash": "candidate"},
        "fix_history": [{"tree_hash": "candidate", "authorized_files": authorized_files}],
    }
    update = qa_checker_node(state, nodes)
    assert update["qa_report"]["verdict"] == verdict


def test_qa_audits_all_new_decisions_even_when_an_early_result_is_large(tmp_path: Path):
    cfg = load_settings(data_dir=tmp_path / "data", sandbox_backend="fake")
    nodes = ReviewNodes(
        cfg, llm_provider=FakeProvider({"qa_checker": [QA_PASS_JSON]}),
        github=FakeGitHub(), sandbox=FakeSandbox(),
    )
    update = qa_checker_node({
        "repo_root": str(tmp_path),
        "orchestration_round": 2,
        "orchestration_records": [
            {"round_no": 1, "action": "call_pr_reader", "result_detail": {"text": "a" * 20000}},
            {"round_no": 2, "action": "call_reviewers", "reason": "later decision reason"},
        ],
    }, nodes)
    assert update["qa_report"]["audited_rounds"] == [1, 2]
    assert "later decision reason" in nodes.llm("qa_checker").prompts[0]


def test_trace_provider_failure_preserves_critical_verdict():
    llm = FakeProvider({"qa_checker": ['{"verdict":"escalate","error_severity":"critical"}']})("qa_checker")

    class Context:
        def llm(self, _role: str):
            if llm.prompts:
                raise RuntimeError("History trace provider unavailable")
            return llm

    current_round = {"round_no": 2, "action": "call_reviewers"}
    with pytest.raises(OrchestrationEscalationError) as exc_info:
        run_orchestration_qa_checker(
            Context(),
            orchestration_records=[{"round_no": 1, "action": "call_pr_reader"}, current_round],
            audited_window=[current_round],
            pr_brief=None,
            findings=[],
            fix_directive=None,
            fix_result=None,
            actual_patch="",
            validation_report=None,
            orchestration_round=2,
        )
    assert exc_info.value.qa_report["verdict"] == "escalate"


def test_qa_checker_raises_on_critical_and_blocks_pr_for_human(tmp_path: Path):
    # 1. 直接调用 run_orchestration_qa_checker 验证抛出 OrchestrationEscalationError
    qa_critical = json.dumps({
        "audit_scope": "orchestration",
        "audited_rounds": [1, 2, 3, 4, 5],
        "has_orchestration_error": True,
        "error_severity": "critical",
        "orchestration_errors": [{
            "round_no": 5,
            "error_type": "policy_violation",
            "severity": "critical",
            "description": "持续死循环并忽视严重安全阻塞",
            "evidence": "round 2-5 failed",
        }],
        "verdict": "escalate",
        "is_aligned": False,
        "has_scope_drift": True,
        "alignment_score": 0.1,
        "summary": "critical 级编排失控，交人工处理",
    }, ensure_ascii=False)

    class _Ctx:
        def __init__(self, prov):
            self._p = prov

        def llm(self, role):
            return self._p(role)

    records = [
        OrchestrationRecord(
            round_no=i,
            action="call_reviewers",
            targets=["review_logic"],
            reason=f"round {i}",
            result_status="failed",
        ).model_dump(mode="json")
        for i in range(1, 6)
    ]
    with pytest.raises(OrchestrationEscalationError) as exc_info:
        run_orchestration_qa_checker(
            _Ctx(FakeProvider({"qa_checker": [qa_critical]})),
            orchestration_records=records,
            audited_window=records,
            pr_brief={},
            findings=[],
            fix_directive=None,
            fix_result=None,
            actual_patch="",
            validation_report=None,
            orchestration_round=5,
            raise_on_critical=True,
        )
    assert exc_info.value.severity == "critical"

    # 2. 完整图默认模式：中止自动编排并交由人工审核和修改 PR（outcome=BLOCKED_HUMAN）
    base, head = make_fixture_repo(tmp_path / "graph_default")
    cfg = load_settings(
        data_dir=tmp_path / "data1",
        checkpoint_path=tmp_path / "ck1.db",
        sandbox_backend="fake",
        merge_mode="auto",
        qa_audit_interval=5,
        raise_on_orchestration_escalation=False,
    )
    single_logic = json.dumps({
        "action": "call_reviewers",
        "reviewer_mode": "single",
        "selected_reviewers": ["review_logic"],
        "reason": "重复检查",
        "expected_goal": "检查",
        "confidence": 0.9,
    }, ensure_ascii=False)
    provider = FakeProvider(v2_provider_map(
        pr_brief=PR_BRIEF_MEDIUM_JSON,
        rounds=6,
        overrides={
            "orchestrator": [ORCH_CALL_PR_READER_JSON, single_logic, single_logic, single_logic, single_logic],
            "qa_checker": [qa_critical],
        },
    ))
    github = FakeGitHub()
    nodes = ReviewNodes(cfg, llm_provider=provider, github=github, sandbox=FakeSandbox())
    rt = CodeGuardRuntime(cfg, nodes=nodes, checkpointer=make_checkpointer(tmp_path / "ck1.db"))
    pr = PullRequestContext(
        repo="acme/repo", number=14, base_ref="main", base_sha="a" * 40,
        head_ref="feat/qa-crit", head_sha="b" * 40, title="feat: qa critical",
        changed_files=[FileChange(path="calc.py")],
    )
    snap = rt.start(pr, "job-qa-5-crit", repo_root=str(head), base_root=str(base))
    values = snap["values"]
    assert snap["done"]
    assert values["orchestration_escalated"] is True
    assert values["outcome"] == "BLOCKED_HUMAN"
    assert "严重编排错误" in values["escalation_reason"]
    assert any(err.get("type") == "OrchestrationEscalationError" for err in values["errors"])
    assert not github.merged

    # 3. raise_on_orchestration_escalation=True 时，运行图直接抛出 OrchestrationEscalationError
    base2, head2 = make_fixture_repo(tmp_path / "graph_raise")
    cfg_raise = load_settings(
        data_dir=tmp_path / "data2",
        checkpoint_path=tmp_path / "ck2.db",
        sandbox_backend="fake",
        merge_mode="auto",
        qa_audit_interval=5,
        raise_on_orchestration_escalation=True,
    )
    provider2 = FakeProvider(v2_provider_map(
        pr_brief=PR_BRIEF_MEDIUM_JSON,
        rounds=6,
        overrides={
            "orchestrator": [ORCH_CALL_PR_READER_JSON, single_logic, single_logic, single_logic, single_logic],
            "qa_checker": [qa_critical],
        },
    ))
    nodes2 = ReviewNodes(cfg_raise, llm_provider=provider2, github=FakeGitHub(), sandbox=FakeSandbox())
    rt2 = CodeGuardRuntime(cfg_raise, nodes=nodes2, checkpointer=make_checkpointer(tmp_path / "ck2.db"))
    with pytest.raises(OrchestrationEscalationError):
        rt2.start(pr, "job-qa-5-raise", repo_root=str(head2), base_root=str(base2))
