from __future__ import annotations

from codeguard.config import load_settings
from codeguard.graph import REVIEWER_BRANCH_NODES, build_graph
from codeguard.models import FileChange, PullRequestContext
from codeguard.nodes import ReviewNodes
from codeguard.state import ReviewState, initial_state
from tests.fakes import FakeGitHub, FakeProvider, FakeSandbox

EXPECTED = {
    "prepare_context": {"orchestrator", "persist_memory_and_finalize"},
    "orchestrator": {
        "pr_reader", "dispatch_reviewers", "coder_agent",
        "qa_checker", "persist_memory_and_finalize",
    },
    "pr_reader": {"orchestrator", "qa_checker", "persist_memory_and_finalize"},
    "dispatch_reviewers": {*REVIEWER_BRANCH_NODES, "synthesize_findings"},
    "synthesize_findings": {"orchestrator", "qa_checker", "persist_memory_and_finalize"},
    "coder_agent": {"verify_gate", "orchestrator", "qa_checker", "persist_memory_and_finalize"},
    "verify_gate": {
        "orchestrator", "qa_checker", "summary_and_submit", "persist_memory_and_finalize",
    },
    "qa_checker": {"orchestrator", "verify_gate", "summary_and_submit", "persist_memory_and_finalize"},
    "summary_and_submit": {"qa_checker", "merge_gate", "persist_memory_and_finalize"},
    "merge_gate": {"merge", "human_approval", "persist_memory_and_finalize"},
    "human_approval": {"merge_gate", "human_approval", "persist_memory_and_finalize"},
}

EXPECTED_NODES = {
    "prepare_context",
    "orchestrator",
    "pr_reader",
    "dispatch_reviewers",
    *REVIEWER_BRANCH_NODES,
    "synthesize_findings",
    "coder_agent",
    "qa_checker",
    "verify_gate",
    "summary_and_submit",
    "merge_gate",
    "human_approval",
    "merge",
    "persist_memory_and_finalize",
}


def _nodes(tmp_path):
    cfg = load_settings(
        data_dir=tmp_path / "data",
        checkpoint_path=tmp_path / "ck.db",
        sandbox_backend="fake",
    )
    return ReviewNodes(cfg, llm_provider=FakeProvider({}), github=FakeGitHub(), sandbox=FakeSandbox())


def test_path_maps_match_routes(tmp_path):
    graph = build_graph(_nodes(tmp_path), None).get_graph()
    actual = {}
    for edge in graph.edges:
        if edge.conditional:
            actual.setdefault(edge.source, set()).add(edge.target)
    assert actual == EXPECTED
    assert EXPECTED_NODES <= set(graph.nodes)
    edges = {(edge.source, edge.target) for edge in graph.edges}
    for branch in REVIEWER_BRANCH_NODES:
        assert ("dispatch_reviewers", branch) in edges
        assert (branch, "synthesize_findings") in edges
    assert ("merge", "persist_memory_and_finalize") in edges


def test_summary_queued_by_older_checkpoint_goes_through_finish_audit(tmp_path):
    nodes = _nodes(tmp_path)
    state = {
        "orchestrator_decision": {"action": "finish", "reason": "Ready"},
        "qa_report": {"verdict": "pass", "audited_rounds": [1]},
        "repo_root": str(tmp_path),
    }
    update = nodes.summary_and_submit(state)
    assert "review_summary" not in update
    assert nodes.route_after_summary({**state, **update}) == "qa_checker"


def test_initial_state_contains_declared_keys():
    pr = PullRequestContext(repo="a/b", number=1, changed_files=[FileChange(path="x.py")])
    st = initial_state(pr, "j")
    missing = set(st) - set(ReviewState.__annotations__)
    assert not missing, missing
    assert st["candidate"] == "pr"
    assert st["review_round"] == 0
    assert st["importance_level"] == "medium"
    assert st["tool_events"] == []
    assert st["tool_calls"] == 0
    assert "reviewer_memories" in ReviewState.__annotations__
    assert "fix_directive" in ReviewState.__annotations__
    assert "qa_report" in ReviewState.__annotations__
    assert "orchestration_records" in ReviewState.__annotations__
    assert "orchestrator_decision" in ReviewState.__annotations__
    assert st["orchestration_round"] == 0
    assert st["orchestration_records"] == []
    assert st["last_qa_audited_round"] == 0
