"""Offline integration checks for paired reviewer strategy evaluation."""

from __future__ import annotations

import json
import sqlite3
import subprocess

import pytest


CASE = {
    "repo": "acme/example",
    "pr_number": 3,
    "base_sha": "1" * 40,
    "head_sha": "2" * 40,
}


def _coverage(status="complete"):
    return {"tree_hash": "tree-1", "status": status, "completed": ["review_logic"]}


def _rounds(strategy, **logic):
    return [{
        "round": 1, "strategy": strategy, "tree_hash": "tree-1",
        "roles": {
            "review_logic": {"status": "complete", "required": True, **logic},
            "review_security": {"status": "skipped", "required": False, "reason": "not_applicable"},
            "review_architecture": {"status": "skipped", "required": False, "reason": "not_applicable"},
            "review_tests": {"status": "skipped", "required": False, "reason": "not_applicable"},
        },
    }]


def test_shadow_comparison_scores_explicit_roots_and_reviewer_tokens(tmp_path):
    from eval.reviewer_strategy import compare, reviewer_usage

    db_path = tmp_path / "observability.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, job_id, kind, node, data)")
        for job_id, node, kind, tokens in (
            ("full", "review_logic", "node_completed", (30, 10)),
            ("full", "review_security", "node_completed", (50, 10)),
            ("full", "coder_agent", "node_completed", (300, 30)),
            ("targeted", "review_logic", "node_completed", (45, 5)),
            ("targeted", "review_logic", "node_failed", (500, 50)),
        ):
            payload = {"models": [{"input_tokens": tokens[0], "output_tokens": tokens[1]}]}
            db.execute("INSERT INTO events (job_id, kind, node, data) VALUES (?, ?, ?, ?)",
                       (job_id, kind, node, json.dumps(payload)))

    full = {
        **CASE, "strategy": "full", "done": True, "outcome": "CHANGES_REQUESTED",
        "usage": reviewer_usage(db_path, "full"), "finding_ids": ["full-a", "full-b"],
        "reviewer_metrics": {"independent_effective_roots": 1, "redundant_findings": 1},
    }
    targeted = {
        **CASE, "strategy": "targeted", "done": True, "outcome": "CHANGES_REQUESTED",
        "usage": reviewer_usage(db_path, "targeted"), "finding_ids": ["targeted-a"],
        "reviewer_coverage": _coverage(), "reviewer_rounds": _rounds("targeted"),
        "reviewer_metrics": {"independent_effective_roots": 1, "redundant_findings": 0},
    }
    gold = [{**CASE, "ordinary": True, "roots": [
        {"id": "root-one", "severity": "critical", "matches": {"full": ["full-a"], "targeted": ["targeted-a"]}},
        {"id": "root-two", "severity": "major", "matches": {"full": ["full-b"], "targeted": []}},
    ]}]

    report = compare([full], [targeted], gold)
    assert report["pass"] is False
    assert report["ordinary_reviewer_token_savings"] == 0.5
    assert report["cases"][0]["severe_roots_lost"] == ["root-two"]
    assert full["usage"]["roles"]["review_logic"] == {"attempts": 1, "calls": 1, "input_tokens": 30, "output_tokens": 10}
    assert report["cases"][0]["targeted"]["reviewer_metrics"]["redundant_findings"] == 0

    gold[0]["roots"][1]["matches"]["targeted"] = ["targeted-b"]
    targeted["finding_ids"].append("targeted-b")
    assert compare([full], [targeted], gold)["pass"] is True


@pytest.mark.parametrize(("strategy", "changes"), [
    ("targeted", {"reviewer_coverage": _coverage("incomplete")}),
    ("targeted", {"reviewer_coverage": {}}),
    ("targeted", {"reviewer_coverage": {**_coverage(), "tree_hash": "different-tree"}}),
    ("targeted", {"reviewer_rounds": []}),
    ("targeted", {"reviewer_rounds": _rounds("targeted", status="incomplete", required=False)}),
    ("targeted", {"reviewer_rounds": [
        *_rounds("targeted", status="incomplete", required=False), {**_rounds("targeted")[0], "round": 2},
    ]}),
    ("targeted", {"reviewer_rounds": _rounds("targeted", status="skipped")}),
    ("full", {"reviewer_rounds": _rounds("full", status="incomplete")}),
    ("full", {"reviewer_rounds": _rounds("full", status="skipped", required=False)}),
    ("full", {"usage": {"calls": 1, "input_tokens": 90, "output_tokens": 10, "missing_token_records": 1}}),
])
def test_incomplete_ordinary_runs_cannot_pass_or_report_savings(strategy, changes):
    from eval.reviewer_strategy import compare

    common = {**CASE, "done": True, "run_status": "completed", "finding_ids": ["found"]}
    full = {
        **common, "strategy": "full", "outcome": "CHANGES_REQUESTED",
        "usage": {"calls": 2, "input_tokens": 90, "output_tokens": 10},
    }
    targeted = {
        **common, "strategy": "targeted", "outcome": "BLOCKED_HUMAN",
        "usage": {"calls": 1, "input_tokens": 40, "output_tokens": 10},
        "reviewer_coverage": _coverage(), "reviewer_rounds": _rounds("targeted"),
    }
    gold = [{**CASE, "ordinary": True, "roots": [
        {"id": "root", "severity": "critical", "matches": {"full": ["found"], "targeted": ["found"]}},
    ]}]

    assert compare([full], [targeted], gold)["pass"] is True
    (full if strategy == "full" else targeted).update(changes)
    report = compare([full], [targeted], gold)
    assert report["pass"] is False
    assert report["cases"][0]["ready"] is False
    assert report["ordinary_reviewer_token_savings"] is None


def test_repaired_syntax_preflight_does_not_disqualify_completed_review():
    from eval.reviewer_strategy import _observation_issues

    reviewed = _rounds("targeted")[0]
    preflight = {
        **reviewed, "tree_hash": "malformed-tree",
        "roles": {role: {"status": "skipped", "required": False, "reason": "syntax_blocked"}
                  for role in reviewed["roles"]},
    }
    observation = {
        **CASE, "strategy": "targeted", "done": True, "run_status": "completed",
        "outcome": "BLOCKED_HUMAN", "usage": {"calls": 1, "input_tokens": 40, "output_tokens": 10},
        "reviewer_coverage": _coverage(), "reviewer_rounds": [preflight, {**reviewed, "round": 2}],
    }
    assert not _observation_issues(observation, ordinary=True)


def test_one_incomplete_ordinary_pair_withholds_total_for_a_mixed_corpus():
    from eval.reviewer_strategy import compare

    other = {**CASE, "pr_number": 4}
    usage = {"calls": 1, "input_tokens": 90, "output_tokens": 10}
    base_observation = {"done": True, "outcome": "CHANGES_REQUESTED", "usage": usage, "finding_ids": ["match"]}
    full = [{**case, **base_observation, "strategy": "full"} for case in (CASE, other)]
    candidate = {
        **base_observation, "strategy": "targeted", "usage": {**usage, "input_tokens": 40},
        "reviewer_coverage": _coverage(), "reviewer_rounds": _rounds("targeted"),
    }
    targeted = [{**CASE, **candidate}, {**other, **candidate, "reviewer_coverage": _coverage("incomplete")}]
    root = {"id": "root", "severity": "critical", "matches": {"full": ["match"], "targeted": ["match"]}}
    gold = [{**case, "ordinary": True, "roots": [root]} for case in (CASE, other)]

    report = compare(full, targeted, gold)
    assert report["pass"] is False
    assert report["ready_ordinary_pairs"] == 1
    assert report["ordinary_pairs"] == 2
    assert report["ordinary_full_reviewer_tokens"] is None
    assert report["ordinary_targeted_reviewer_tokens"] is None
    assert report["ordinary_reviewer_token_savings"] is None


def test_compare_rejects_pairs_from_different_commits():
    from eval.reviewer_strategy import compare

    with pytest.raises(ValueError, match="same frozen PRs"):
        compare([{**CASE, "strategy": "full"}],
                [{**CASE, "head_sha": "3" * 40, "strategy": "targeted"}],
                [{**CASE, "ordinary": True, "roots": []}])


def test_run_uses_separate_copies_of_frozen_commits_without_github_writes(tmp_path):
    from langgraph.checkpoint.base import empty_checkpoint

    from codeguard.config import Settings
    from codeguard.graph import make_checkpointer
    from codeguard.models import FileChange, PullRequestContext
    from codeguard.state import initial_state
    from eval.reviewer_strategy import run_case
    from tests.fakes import FakeLLM, FakeSandbox, init_git, v2_provider_map

    class MeteredLLM(FakeLLM):
        def invoke(self, messages):
            response = super().invoke(messages)
            response.usage_metadata = {"input_tokens": 20, "output_tokens": 10}
            return response

    seed_root = tmp_path / "frozen"
    job_id = "seed-job"
    job = seed_root / "jobs" / job_id
    shas = []
    for side, value in (("base", 1), ("head", 2)):
        checkout = job / side
        checkout.mkdir(parents=True)
        (checkout / "calc.py").write_text(f"def total():\n    return {value}\n", encoding="utf-8")
        init_git(checkout)
        shas.append(subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip())

    pr = PullRequestContext(
        repo=CASE["repo"], number=CASE["pr_number"], base_sha=shas[0], head_sha=shas[1],
        changed_files=[FileChange(path="calc.py")],
    )
    checkpointer = make_checkpointer(seed_root / "checkpoints.db")
    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = initial_state(pr, job_id)
    checkpointer.put(
        {"configurable": {"thread_id": job_id, "checkpoint_ns": ""}}, checkpoint, {"source": "input", "step": -1}, {},
    )
    checkpointer.conn.close()
    seed = {"job_id": job_id, "repo": pr.repo, "pr_number": pr.number, "head_sha": pr.head_sha}
    local_out = tmp_path / "full"
    responses = v2_provider_map()
    observation = run_case(
        seed, seed_root, local_out, "full", Settings(sandbox_backend="fake"),
        llm_provider=lambda role: MeteredLLM(responses[role]), sandbox=FakeSandbox(),
    )
    assert observation["head_sha"] == pr.head_sha
    assert observation["usage"]["calls"] >= 4
    assert (local_out / "head" / "calc.py").read_bytes() == (job / "head" / "calc.py").read_bytes()
    assert not (local_out / "head" / ".git").exists()
    assert observation["dry_run"] is True
    assert observation["recorded_github_writes"] == 0
