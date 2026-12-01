"""Integration tests for opt-in targeted review."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from codeguard.config import load_settings
from codeguard.engine.synthesis import synthesize_reviewer_outputs
from codeguard.models import PullRequestContext
from codeguard.nodes.delivery import merge_node
from codeguard.nodes.reviewers import dispatch_reviewers
from codeguard.state import initial_state


def _candidate(tmp_path, name="logic.py", tier="T1"):
    base = tmp_path / "base"
    head = tmp_path / "head"
    for root in (base, head):
        path = root / name
        path.parent.mkdir(parents=True)
        path.write_text("def calculate():\n    return 1\n", encoding="utf-8")
    return initial_state(
        PullRequestContext(repo="acme/demo", number=1), "job-targeted",
        repo_root=str(head), base_root=str(base), reviewer_strategy="targeted",
        risk_tier={"tier": tier}, changed_files=[{"path": name}],
        diff_text=f"--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-previous\n+current",
    )


def test_targeted_ordinary_code_requires_independent_logic_and_security(tmp_path):
    state = _candidate(tmp_path)
    ctx = SimpleNamespace(cfg=load_settings())
    planned = dispatch_reviewers(state, ctx)["reviewer_plan"]
    assert set(planned["selection"]) == {"review_logic", "review_security"}
    assert planned["required"] == ["review_logic", "review_security"]


def test_targeted_high_risk_keeps_four_reviewers(tmp_path):
    state = _candidate(tmp_path, tier="T2")
    assert len(dispatch_reviewers(state, SimpleNamespace(cfg=load_settings()))["reviewer_plan"]["selection"]) == 4


def test_targeted_merge_rechecks_current_tree_even_with_approval(tmp_path):
    state = _candidate(tmp_path)
    state["reviewer_coverage"] = {"tree_hash": "different-tree", "status": "complete"}
    state["human_approvals"] = [{"approver": "reviewer"}]
    github = Mock()
    result = merge_node(state, SimpleNamespace(github=github, cfg=load_settings()))
    assert result["outcome"] == "BLOCKED_HUMAN"
    github.merge.assert_not_called()


def test_targeted_synthesis_preserves_unreviewed_open_issues(tmp_path):
    previous = {"id": "open-before", "source": "semantic", "path": "logic.py", "line": 1,
                "category": "correctness", "message": "Old open issue", "evidence": "old evidence",
                "severity": "major", "blocking": True, "reported_by": ["review_logic"]}
    findings, resolved, directive, _ = synthesize_reviewer_outputs(
        reviewer_outputs={}, deterministic_findings=[], previous_findings=[previous],
        root=None, repo_files={"logic.py"}, allowed_source_files=["logic.py"], targeted=True,
    )
    assert not resolved and findings[0]["lifecycle"] == "open"
    assert directive.needs_modification

def _finding(path="logic.py", **overrides):
    return {
        "path": path, "line": 1, "category": "correctness", "severity": "major",
        "blocking": True, "message": "Missing validation", "evidence": "validation is missing",
        "suggestion": "validate the result", "confidence": 0.84, **overrides,
    }


def test_same_root_preserves_security_evidence_and_regression_action(tmp_path):
    root, tests = tmp_path, tmp_path / "tests"
    tests.mkdir()
    (root / "logic.py").write_text("def calculate(): pass\n", encoding="utf-8")
    (tests / "test_logic.py").write_text("def test_calculate(): pass\n", encoding="utf-8")
    anchor = {"path": "logic.py", "symbol": "calculate", "key": "result_validation", "action": "validate_result"}
    finding = _finding(root_cause=anchor)
    drafts = {
        "review_logic": {"findings": [finding]},
        "review_security": {"findings": [
            {**finding, "category": "security", "evidence": "consumer expects validated results"},
        ]},
        "review_tests": {"findings": [], "finding_updates": [
            {"root_cause": anchor, "kind": "regression_test", "path": "tests/test_logic.py",
             "line": 1, "evidence": "assert the invalid result is rejected"},
        ]},
    }
    stats = {}
    found, _, directive, _ = synthesize_reviewer_outputs(
        reviewer_outputs=drafts, deterministic_findings=[], previous_findings=[], root=root,
        repo_files={"logic.py", "tests/test_logic.py"}, allowed_source_files=["logic.py"],
        candidate_test_files=["tests/test_logic.py"], targeted=True, statistics=stats,
    )
    assert len(found) == stats["unique_roots"] == 1
    assert stats["duplicates"] == 1 and stats["redundant"] == 0
    assert found[0]["confidence"] == 0.84
    assert "consumer expects" in found[0]["evidence"]
    assert directive.allowed_test_addition_files == ["tests/test_logic.py"]
    assert any("invalid result is rejected" in item for item in directive.acceptance_criteria)


def test_targeted_does_not_merge_different_root_at_same_symbol():
    anchor = {"path": "logic.py", "symbol": "calculate", "key": "result_validation", "action": "validate_result"}
    second = {**anchor, "key": "type_contract", "action": "change_signature"}
    found, _, _, _ = synthesize_reviewer_outputs(
        reviewer_outputs={
            "review_logic": {"findings": [_finding(root_cause=anchor)]},
            "review_security": {"findings": [_finding(root_cause=second)]},
        }, deterministic_findings=[], previous_findings=[], root=None, repo_files={"logic.py"},
        allowed_source_files=["logic.py"], targeted=True,
    )
    assert len(found) == 2


def test_deterministic_syntax_and_test_consequence_are_one_root():
    syntax = _finding(
        path="logic.py", id="syntax-check", source="deterministic", category="syntax",
        rule_id="SYN-001", evidence="AST parse failed", severity="critical",
    )
    found, _, _, _ = synthesize_reviewer_outputs(
        reviewer_outputs={"review_tests": {"finding_updates": [
            {"finding_id": "syntax-check", "kind": "evidence", "path": "tests/test_logic.py",
             "line": 1, "evidence": "normal import is blocked by the same compile error"},
        ]}},
        deterministic_findings=[syntax], previous_findings=[], root=None,
        repo_files={"logic.py", "tests/test_logic.py"}, allowed_source_files=["logic.py"], targeted=True,
    )
    assert [item["id"] for item in found] == ["syntax-check"]
    assert "import is blocked" in found[0]["evidence"]


def test_real_graph_runs_security_independently_of_clean_logic(tmp_path, monkeypatch):
    import json
    from dataclasses import replace

    from codeguard.models import FileChange
    from codeguard.nodes import ReviewNodes
    from codeguard.runtime import CodeGuardRuntime
    from tests.fakes import FakeGitHub, FakeProvider, FakeSandbox, PR_BRIEF_MEDIUM_JSON, v2_provider_map

    state = _candidate(tmp_path)
    head = tmp_path / "head" / "logic.py"
    head.write_text("def calculate():\n    return 2\n", encoding="utf-8")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    local = load_settings(data_dir=tmp_path / "data", checkpoint_path=tmp_path / "checkpoint.db")
    cfg = replace(local, reviewer_strategy="targeted", sandbox_backend="fake", agent_tools_disabled=True)
    roles = {
        "review_logic": [json.dumps({"summary": "logic clean", "coverage_status": "complete", "findings": []})],
        "review_security": [json.dumps({"summary": "security check", "coverage_status": "complete",
                                        "findings": [_finding(category="security")]})],
    }
    provider = FakeProvider(v2_provider_map(pr_brief=PR_BRIEF_MEDIUM_JSON, overrides=roles))
    github = FakeGitHub()
    rt = CodeGuardRuntime(cfg, nodes=ReviewNodes(cfg, llm_provider=provider, sandbox=FakeSandbox(), github=github))
    pr = PullRequestContext(repo="acme/demo", number=1, head_sha="a" * 40,
                            changed_files=[FileChange(path="logic.py")])
    result = rt.start(pr, "isolated-security", repo_root=state["repo_root"], base_root=state["base_root"], dry_run=True)
    values = result["values"]
    assert values["reviewer_strategy"] == "targeted"
    first = values["reviewer_rounds"][0]
    assert first["roles"]["review_logic"]["status"] == first["roles"]["review_security"]["status"] == "complete"
    children = {node["node"] for node in rt.journal.workflow("isolated-security")["runs"][0]["attempts"]}
    assert {"review_logic", "review_security", "synthesize_findings"} <= children
    assert not {"review_architecture", "review_tests", "merge"} & children
    assert any(item["category"] == "security" for item in values["blocking_findings"])
    assert not github.merged

def test_fresh_advisory_does_not_downgrade_an_unresolved_blocker():
    previous = {**_finding(), "id": "previous", "group": "review_logic", "source": "semantic"}
    drafts = {"review_logic": {"findings": [{**_finding(), "severity": "minor", "blocking": False}]}}
    found, resolved, directive, _ = synthesize_reviewer_outputs(
        reviewer_outputs=drafts, deterministic_findings=[], previous_findings=[previous],
        root=None, repo_files={"logic.py"}, allowed_source_files=["logic.py"], targeted=True,
    )
    assert not resolved and len(found) == 1
    assert found[0]["id"] == "previous" and found[0]["blocking"]
    assert directive.needs_modification


def test_project_finding_cannot_cite_a_sibling_rule():
    stats = {}
    found, _, _, _ = synthesize_reviewer_outputs(
        reviewer_outputs={"review_architecture": {"findings": [
            _finding("b/logic.py", rule_ref={"path": "a/AGENTS.md", "line": 2}),
        ]}}, deterministic_findings=[], previous_findings=[], root=None,
        repo_files={"b/logic.py"}, allowed_source_files=["b/logic.py"], targeted=True,
        rules=[{"path": "a/AGENTS.md", "line": 2, "text": "A only", "applies_to": ["a/logic.py"]}],
        statistics=stats,
    )
    assert not found
    assert stats["invalid_roles"] == ["review_architecture"]


def test_exact_base_reference_in_evidence_is_preserved():
    found, _, _, _ = synthesize_reviewer_outputs(
        reviewer_outputs={"review_architecture": {"findings": [
            _finding("b/logic.py", evidence="README.md:12 applies to b/logic.py here"),
        ]}}, deterministic_findings=[], previous_findings=[], root=None,
        repo_files={"b/logic.py"}, allowed_source_files=["b/logic.py"], targeted=True,
        rules=[
            {"path": "README.md", "line": 1, "text": "Unrelated", "applies_to": ["b/logic.py"]},
            {"path": "README.md", "line": 12, "text": "Base requirement", "applies_to": ["b/logic.py"]},
        ],
    )
    assert [item["rule_ref"] for item in found] == [
        {"path": "README.md", "line": 12, "text": "Base requirement"},
    ]


def test_resolution_requires_evidence_on_the_actual_change(tmp_path):
    path = tmp_path / "logic.py"
    path.write_text("def calculate():\n    return unvalidated\n", encoding="utf-8")
    previous = {**_finding(line=2), "id": "previous", "source": "semantic", "group": "review_logic"}
    output = {"coverage_status": "complete", "finding_updates": [
        {"finding_id": "previous", "kind": "resolved", "path": "logic.py",
         "line": 1, "evidence": "def calculate():"},
    ]}
    fix = "--- a/logic.py\n+++ b/logic.py\n@@ -1,2 +1,2 @@\n def calculate():\n-    return old\n+    return unvalidated\n"
    kwargs = dict(reviewer_outputs={"review_logic": output}, deterministic_findings=[],
                  previous_findings=[previous], root=tmp_path, repo_files={"logic.py"},
                  allowed_source_files=["logic.py"], targeted=True)
    _, resolved, directive, _ = synthesize_reviewer_outputs(**kwargs)
    assert not resolved and directive.needs_modification
    output["finding_updates"][0].update(line=2, evidence="return validated")
    path.write_text("def calculate():\n    return validated\n", encoding="utf-8")
    found, resolved, directive, _ = synthesize_reviewer_outputs(
        **kwargs, fix_patch=fix.replace("+    return unvalidated", "+    return validated"),
    )
    assert len(found) == len(resolved) == 1
    assert found[0]["lifecycle"] == "resolved" and not directive.needs_modification


def test_tree_hash_detects_change_under_build_parent(tmp_path):
    from codeguard.engine.diff import tree_hash, unified_diff

    candidate = tmp_path / "build" / "candidate"
    candidate.mkdir(parents=True)
    path = candidate / "logic.py"
    path.write_text("return 1", encoding="utf-8")
    before = tree_hash(candidate)
    path.write_text("return 2", encoding="utf-8")
    assert tree_hash(candidate) != before
    assert unified_diff("return 1", "return 2", "logic.py").splitlines()[3:] == [
        "-return 1", r"\ No newline at end of file", "+return 2", r"\ No newline at end of file",
    ]


def test_targeted_coverage_binds_files_in_build_directory(tmp_path):
    from codeguard.nodes._helpers import reviewer_coverage_ok, safe_tree_hash

    state = _candidate(tmp_path, name="build/logic.py")
    state["reviewer_plan"] = {"required": ["review_logic"]}
    state["reviewer_coverage"] = {
        "status": "complete", "completed": ["review_logic"], "tree_hash": safe_tree_hash(state, exact=True),
    }
    assert reviewer_coverage_ok(state)
    (tmp_path / "head" / "build" / "logic.py").write_text("def calculate(): return 2\n", encoding="utf-8")
    assert not reviewer_coverage_ok(state)


def test_same_validated_operation_combines_different_reviewer_wording(tmp_path):
    (tmp_path / "logic.py").write_text("def calculate(item):\n    return item\n", encoding="utf-8")
    (tmp_path / "test_logic.py").write_text("def test_calculate(): pass\n", encoding="utf-8")
    anchor = {"path": "logic.py", "symbol": "calculate", "key": "result_validation", "action": "validate_result",
              "operation": "return item", "repair_target": "parse_item"}
    sibling = {**anchor, "key": "input_validation_bypass", "action": "reuse_parser"}
    found, _, directive, _ = synthesize_reviewer_outputs(
        reviewer_outputs={
            "review_logic": {"findings": [_finding(root_cause=anchor)]},
            "review_security": {"findings": [_finding(root_cause=sibling, evidence="caller passes unchecked values")]},
            "review_tests": {"finding_updates": [
                {"root_cause": sibling, "kind": "regression_test", "path": "test_logic.py", "line": 1,
                 "evidence": "assert malformed items are rejected"},
            ]},
        }, deterministic_findings=[], previous_findings=[], root=tmp_path, repo_files={"logic.py", "test_logic.py"},
        allowed_source_files=["logic.py"], candidate_test_files=["test_logic.py"], targeted=True,
    )
    assert len(found) == 1 and "unchecked values" in found[0]["evidence"]
    assert any("malformed items" in entry for entry in directive.acceptance_criteria)


def test_delegation_and_reusing_validator_share_one_root(tmp_path):
    (tmp_path / "logic.py").write_text(
        "def parse_item(item):\n    return int(item)\n"
        "def existing(item):\n    return parse_item(item)\n"
        "def calculate(item):\n    return item\n", encoding="utf-8",
    )
    anchor = {"path": "logic.py", "symbol": "calculate", "key": "validation", "action": "validate_result",
              "operation": "return item", "repair_target": "parse_item"}
    delegate = {"path": "logic.py", "symbol": "calculate", "key": "duplicate_behavior",
                "action": "delegate to existing"}
    findings, _, _, _ = synthesize_reviewer_outputs(
        reviewer_outputs={
            "review_logic": {"findings": [_finding(root_cause=delegate)]},
            "review_security": {"findings": [_finding(root_cause=anchor)]},
        }, deterministic_findings=[], previous_findings=[], root=tmp_path, repo_files={"logic.py"},
        allowed_source_files=["logic.py"], targeted=True,
    )
    assert len(findings) == 1
    assert findings[0]["root_cause"]["repair_target"] == "parse_item"


def test_same_quoted_rewrite_grounds_root_even_with_inconsistent_metadata(tmp_path):
    (tmp_path / "logic.py").write_text("def calculate(item):\n    return item\n", encoding="utf-8")
    anchor = {"path": "logic.py", "symbol": "calculate", "key": "validation", "action": "validate_result"}
    rewritten = "Change `return item` to `return parse_item(item)`."
    findings, _, _, _ = synthesize_reviewer_outputs(
        reviewer_outputs={
            "review_logic": {"findings": [_finding(root_cause=anchor, suggestion=rewritten)]},
            "review_security": {"findings": [_finding(
                root_cause={**anchor, "key": "unchecked_result", "action": "reuse_existing_parser",
                            "operation": "return item", "repair_target": "calculate"},
                suggestion=rewritten,
            )]},
        }, deterministic_findings=[], previous_findings=[], root=tmp_path, repo_files={"logic.py"},
        allowed_source_files=["logic.py"], targeted=True,
    )
    assert len(findings) == 1
    assert findings[0]["root_cause"]["repair_target"] == "parse_item"


def test_failed_reviewer_response_keeps_usage(tmp_path, monkeypatch):
    from codeguard.agents import base
    from codeguard.nodes.reviewers import make_reviewer_node
    from tests.fakes import FakeResponse

    state = _candidate(tmp_path)
    state["reviewer_plan"] = {"inputs": {"review_logic": {"incomplete": False}}}
    response = FakeResponse('{"findings":"invalid"}')
    response.usage_metadata = {"input_tokens": 25, "output_tokens": 10}
    monkeypatch.setattr(base, "_invoke", lambda *args, **kwargs: response)
    monkeypatch.setattr("codeguard.nodes.reviewers.build_role_toolbox", lambda *args: None)
    result = make_reviewer_node("review_logic")(state, SimpleNamespace(cfg=load_settings()))
    assert result["reviewer_outputs"]["review_logic"]["coverage_status"] == "incomplete"
    assert result["reviewer_outputs"]["review_logic"]["usage"] == {
        "calls": 1, "input_tokens": 25, "output_tokens": 10,
    }
    assert result["budget_events"][0]["input_tokens"] == 25


def test_approval_resume_reuses_review_for_unchanged_candidate(tmp_path, monkeypatch):
    import json
    from dataclasses import replace

    from codeguard.models import FileChange
    from codeguard.nodes import ReviewNodes
    from codeguard.runtime import CodeGuardRuntime
    from tests.fakes import FakeGitHub, FakeProvider, FakeSandbox, PR_BRIEF_MEDIUM_JSON, v2_provider_map

    state = _candidate(tmp_path)
    (tmp_path / "head" / "logic.py").write_text("def calculate():\n    return 2\n", encoding="utf-8")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    settings = load_settings(data_dir=tmp_path / "data", checkpoint_path=tmp_path / "checkpoint.db")
    cfg = replace(settings, reviewer_strategy="targeted", sandbox_backend="fake", agent_tools_disabled=True,
                  reports_dir=tmp_path / "reports", memory_db_path=tmp_path / "memory.db")
    clean = json.dumps({"summary": "covered", "coverage_status": "complete", "findings": []})
    provider = FakeProvider(v2_provider_map(pr_brief=PR_BRIEF_MEDIUM_JSON,
                                           overrides={"review_logic": [clean], "review_security": [clean]}))
    github = FakeGitHub()
    runtime = CodeGuardRuntime(cfg, nodes=ReviewNodes(cfg, llm_provider=provider, sandbox=FakeSandbox(), github=github))
    pr = PullRequestContext(repo="acme/demo", number=1, head_sha="a" * 40,
                            changed_files=[FileChange(path="logic.py")])
    try:
        paused = runtime.start(pr, "targeted-resume", repo_root=state["repo_root"], base_root=state["base_root"],
                               dry_run=True)
        assert paused["interrupt"]["type"] == "human_approval"
        completed = runtime.resume("targeted-resume", {"approved": True, "approver": "operator"})
        assert completed["done"]
        assert completed["values"]["reviewer_coverage"] == paused["values"]["reviewer_coverage"]
        assert len(completed["values"]["reviewer_rounds"]) == 1
        runs = runtime.journal.workflow("targeted-resume")["runs"]
        assert len(runs) == 2
        resumed = next(run for run in runs if run["trigger"] == "resume")
        assert not any(item["node"].startswith("review_") for item in resumed["attempts"])
        assert not github.merged
    finally:
        runtime.checkpointer.conn.close()
        runtime.nodes.memory_store.close()
