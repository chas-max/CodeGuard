"""Collect and compare paired reviewer runs on frozen PR inputs.

The comparison consumes a human gold manifest. Each case uses repo, pr_number,
base_sha, head_sha and ordinary. Each root has an id, severity and matches
mapping, with exact observed finding IDs listed for full and targeted.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import CheckpointTuple
from langgraph.checkpoint.sqlite import SqliteSaver

from codeguard.config import Settings, load_settings
from codeguard.errors import ConfigError
from codeguard.models import PullRequestContext
from codeguard.models_v2 import REVIEWER_ROLES

from .local_github import LocalGitHub

STRATEGIES = ("full", "targeted")
SEVERE = {"major", "critical"}
IDENTITY = ("repo", "pr_number", "base_sha", "head_sha")
REQUIRED_SAVINGS = 0.25


def _read_db(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def reviewer_usage(journal: Path, job_id: str) -> dict:
    """Count completed reviewer attempts and persisted model usage only."""
    roles = {
        role: {"attempts": 0, "calls": 0, "input_tokens": 0, "output_tokens": 0}
        for role in REVIEWER_ROLES
    }
    missing = 0
    with closing(_read_db(journal)) as db:
        for node, raw in db.execute(
            "SELECT node, data FROM events WHERE job_id = ? AND kind = 'node_completed' ORDER BY id",
            (job_id,),
        ):
            if node not in roles:
                continue
            counts = roles[node]
            counts["attempts"] += 1
            for model in json.loads(raw).get("models") or []:
                counts["calls"] += 1
                amounts = (model.get("input_tokens"), model.get("output_tokens"))
                if any(type(value) is not int or value < 0 for value in amounts):
                    missing += 1
                for field, value in zip(("input_tokens", "output_tokens"), amounts):
                    if type(value) is int and value >= 0:
                        counts[field] += value
    totals = {field: sum(counts[field] for counts in roles.values()) for field in next(iter(roles.values()))}
    return {**totals, "missing_token_records": missing, "roles": roles}


def _checkpoints(checkpoint: Path, job_id: str) -> Iterator[CheckpointTuple]:
    with closing(_read_db(checkpoint)) as db:
        saver = SqliteSaver(db)
        saver.is_setup = True  # Use the existing schema without SQLite setup writes.
        yield from saver.list({"configurable": {"thread_id": job_id}})


def _pr_context(state: dict) -> PullRequestContext:
    pr = PullRequestContext.model_validate(state["pr_context"])
    if not pr.base_sha or not pr.head_sha:
        raise ValueError("checkpoint has no frozen base/head commits")
    return pr


def _reviewer_metrics(latest: dict, rounds: list[dict]) -> dict:
    metrics = dict(latest.get("reviewer_metrics") or {})
    aliases = {
        "independent_effective_roots": ("independent_effective_roots", "unique_roots"),
        "duplicate_findings": ("duplicate_findings", "duplicates"),
        "redundant_findings": ("redundant_findings", "redundant"),
    }
    first_round = next((item for item in rounds if item.get("round") == 1), {})
    for field, candidates in aliases.items():
        metrics.setdefault(field, next((first_round[key] for key in candidates if key in first_round), None))
    return metrics


def collect(journal: Path, checkpoint: Path, job_id: str, strategy: str) -> dict:
    """Collect persisted usage and findings on a frozen PR's first review round."""
    states = [row.checkpoint["channel_values"] for row in _checkpoints(checkpoint, job_id)]
    if not states:
        raise ValueError(f"missing checkpoint for {job_id}")
    latest = states[0]
    if latest.get("reviewer_strategy", strategy) != strategy:
        raise ValueError(f"checkpoint strategy does not match {strategy}")
    pr = _pr_context(latest)
    findings = {}
    fields = ("id", "severity", "category", "path", "line", "rule_id", "reported_by")
    for state in reversed(states):
        if state.get("review_round", 0) != 1 or state.get("fix_round", 0):
            continue
        for finding in state.get("findings") or []:
            if finding.get("id"):
                findings[finding["id"]] = {field: finding.get(field) for field in fields}
    coverage = latest.get("reviewer_coverage") or {}
    rounds = latest.get("reviewer_rounds") or []
    usage = reviewer_usage(journal, job_id)
    with closing(_read_db(journal)) as db:
        row = db.execute(
            "SELECT status FROM runs WHERE job_id = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (job_id,),
        ).fetchone()
    status = row[0] if row else None
    return {
        "repo": pr.repo, "pr_number": pr.number, "base_sha": pr.base_sha, "head_sha": pr.head_sha,
        "job_id": job_id, "strategy": strategy, "outcome": latest.get("outcome") or "",
        "done": bool(latest.get("outcome") and latest.get("finished_at") and status == "completed"),
        "run_status": status, "dry_run": latest.get("dry_run") is True,
        "risk_tier": (latest.get("risk_tier") or {}).get("tier"),
        "finding_ids": sorted(findings), "findings": list(findings.values()),
        "usage": usage, "reviewer_metrics": _reviewer_metrics(latest, rounds),
        "reviewer_coverage": coverage, "reviewer_rounds": rounds,
    }


def _index(items: list[dict], label: str) -> dict[tuple, dict]:
    indexed = {}
    for item in items:
        identity = tuple(item[field] for field in IDENTITY)
        if identity in indexed:
            raise ValueError(f"duplicate {label} entry for {identity}")
        if label in STRATEGIES and item.get("strategy") != label:
            raise ValueError(f"unexpected strategy in {label} observations")
        indexed[identity] = item
    return indexed


def _severe_hits(manifest: dict, full: dict, targeted: dict) -> tuple[set[str], set[str], set[str]]:
    expected = set()
    hits = [set(), set()]
    for root in manifest["roots"]:
        if root["severity"] not in SEVERE:
            continue
        root_id = root["id"]
        if not root_id or root_id in expected:
            raise ValueError(f"missing or duplicate severe gold root ID: {root_id!r}")
        expected.add(root_id)
        for strategy, observation, found in zip(STRATEGIES, (full, targeted), hits):
            matches = root["matches"][strategy]
            if not isinstance(matches, list) or any(not isinstance(item, str) or not item for item in matches):
                raise ValueError(f"{strategy} matches for {root_id} must be an array of finding IDs")
            if set(matches).intersection(observation["finding_ids"]):
                found.add(root_id)
    return expected, hits[0], hits[1]


def _token_total(observation: dict) -> int:
    return observation["usage"]["input_tokens"] + observation["usage"]["output_tokens"]


def _observation_issues(observation: dict, *, ordinary: bool) -> list[str]:
    issues = []
    if (observation.get("done") is not True or observation.get("run_status", "completed") != "completed"
            or observation.get("outcome") in {None, "", "FAILED", "INFRA_FAILED"}):
        issues.append("run_not_completed")
    usage = observation["usage"]
    amounts = [usage.get(field) for field in ("calls", "input_tokens", "output_tokens")]
    if (any(type(amount) is not int or amount < 0 for amount in amounts)
            or not usage["calls"] or not _token_total(observation) or usage.get("missing_token_records", 0)):
        issues.append("reviewer_usage_incomplete")

    strategy = observation["strategy"]
    rounds = observation.get("reviewer_rounds") or []
    if strategy == "targeted":
        coverage = observation.get("reviewer_coverage") or {}
        if coverage.get("status") != "complete":
            issues.append("targeted_coverage_incomplete")
        if not rounds:
            issues.append("targeted_rounds_missing")
        elif coverage.get("status") == "complete":
            latest_round = rounds[-1]
            latest_roles = latest_round.get("roles") or {}
            completed = {role for role, record in latest_roles.items() if record.get("status") == "complete"}
            if (not coverage.get("tree_hash") or coverage["tree_hash"] != latest_round.get("tree_hash")
                    or completed != set(coverage.get("completed") or [])):
                issues.append("targeted_coverage_mismatch")
    for position, round_stats in enumerate(rounds):
        roles = round_stats.get("roles") or {}
        if set(roles) != set(REVIEWER_ROLES) or any(
            record.get("status") != "complete" and (
                strategy == "full" or record.get("status") != "skipped" or record.get("required") is not False
            ) for record in roles.values()
        ):
            issues.append("reviewer_round_incomplete")
            break
        syntax_preflight = (
            strategy == "targeted" and position < len(rounds) - 1
            and all(record.get("reason") == "syntax_blocked" for record in roles.values())
        )
        if ordinary and not syntax_preflight and not any(record["status"] == "complete" for record in roles.values()):
            issues.append("ordinary_round_without_review")
            break
    return issues


def compare(full: list[dict], targeted: list[dict], gold: list[dict]) -> dict:
    """Evaluate exact, manually adjudicated severe coverage and ordinary token savings."""
    first = _index(full, "full")
    second = _index(targeted, "targeted")
    manifests = _index(gold, "gold")
    if not first or first.keys() != second.keys() or first.keys() != manifests.keys():
        raise ValueError("full, targeted and gold must cover the same frozen PRs")

    ordinary_full = ordinary_targeted = ordinary_pairs = ready_ordinary_pairs = severe_count = 0
    all_ready = all_severe_found = True
    cases = []
    for identity in sorted(first):
        baseline, candidate, manifest = first[identity], second[identity], manifests[identity]
        if not isinstance(manifest["ordinary"], bool):
            raise ValueError("ordinary must be an explicit boolean")
        expected, full_hits, targeted_hits = _severe_hits(manifest, baseline, candidate)
        severe_count += len(expected)
        all_severe_found &= expected <= targeted_hits
        issues = {
            item["strategy"]: _observation_issues(item, ordinary=manifest["ordinary"])
            for item in (baseline, candidate)
        }
        ready = not any(issues.values())
        all_ready &= ready
        if manifest["ordinary"]:
            ordinary_pairs += 1
            if ready:
                ready_ordinary_pairs += 1
                ordinary_full += _token_total(baseline)
                ordinary_targeted += _token_total(candidate)
        cases.append({
            **dict(zip(IDENTITY, identity)), "ordinary": manifest["ordinary"], "ready": ready,
            "readiness_issues": issues,
            "severe_roots": sorted(expected), "full_severe_hits": sorted(full_hits),
            "targeted_severe_hits": sorted(targeted_hits),
            "severe_roots_lost": sorted(full_hits - targeted_hits),
            "targeted_severe_misses": sorted(expected - targeted_hits),
            "full": baseline, "targeted": candidate,
        })
    ordinary_complete = ready_ordinary_pairs == ordinary_pairs
    savings = (ordinary_full - ordinary_targeted) / ordinary_full if ordinary_complete and ordinary_full else None
    return {
        "pass": all_ready and severe_count > 0 and all_severe_found
        and savings is not None and savings >= REQUIRED_SAVINGS,
        "severe_gold_root_count": severe_count,
        "ordinary_pairs": ordinary_pairs, "ready_ordinary_pairs": ready_ordinary_pairs,
        "ordinary_full_reviewer_tokens": ordinary_full if ordinary_complete else None,
        "ordinary_targeted_reviewer_tokens": ordinary_targeted if ordinary_complete else None,
        "ordinary_reviewer_token_savings": savings, "required_savings": REQUIRED_SAVINGS,
        "cases": cases,
    }


def _git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"}
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60, check=False, env=env,
    )
    if result.returncode != 0:
        raise ValueError(f"could not validate frozen checkout: {root}")
    return result.stdout


def _copy_pinned(source: Path, target: Path, commit: str) -> None:
    if _git(source, "rev-parse", "HEAD").strip() != commit:
        raise ValueError(f"frozen checkout SHA mismatch: {source}")
    if _git(source, "status", "--porcelain=v1", "--ignored", "--untracked-files=all").strip():
        raise ValueError(f"frozen checkout must be clean: {source}")
    modes = _git(source, "ls-files", "--stage").splitlines()
    if any(line.startswith(("120000 ", "160000 ")) for line in modes):
        raise ValueError(f"frozen checkout contains symlinks or submodules: {source}")
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git"))


def run_case(
    seed: dict, source: Path, out: Path, strategy: str, cfg: Settings,
    *, llm_provider: Callable[..., Any] | None = None, sandbox: Any = None,
) -> dict:
    """Run against isolated local checkouts with real models and no GitHub writes."""
    from codeguard.nodes import ReviewNodes
    from codeguard.runtime import CodeGuardRuntime

    job_id = seed["job_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ValueError("invalid seed job ID")
    checkpoints = _checkpoints(source / "checkpoints.db", job_id)
    with closing(checkpoints):
        latest = next(checkpoints, None)
    if latest is None:
        raise ValueError(f"missing frozen checkpoint for {job_id}")
    pr = _pr_context(latest.checkpoint["channel_values"])
    if (pr.repo, pr.number, pr.head_sha) != (seed["repo"], seed["pr_number"], seed["head_sha"]):
        raise ValueError(f"frozen PR identity mismatch: {job_id}")
    if out.resolve().is_relative_to(source.resolve()):
        raise ValueError("output directory must be outside the frozen input directory")
    out.mkdir(parents=True, exist_ok=False)
    _copy_pinned(source / "jobs" / job_id / "base", out / "base", pr.base_sha)
    _copy_pinned(source / "jobs" / job_id / "head", out / "head", pr.head_sha)
    settings = replace(
        cfg, reviewer_strategy=strategy, github_auth_mode="pat", github_token=None, github_webhook_secret=None,
        github_app_store=out / "github-app.json", data_dir=out / "jobs", checkpoint_path=out / "checkpoints.db",
        reports_dir=out / "reports", memory_db_path=out / "memory.db", embedding_provider="local",
        public_url="", post_review=False, push_fixes=False, langsmith_enabled=False, mcp_disabled=True,
        sandbox_allow_prepare_network=False,
    )
    recorder = LocalGitHub()
    nodes = ReviewNodes(settings, github=recorder, llm_provider=llm_provider, sandbox=sandbox)
    runtime = CodeGuardRuntime(settings, nodes=nodes)
    try:
        runtime.start(pr, job_id, repo_root=str(out / "head"), base_root=str(out / "base"), dry_run=True)
        observation = collect(runtime.journal.path, Path(settings.checkpoint_path), job_id, strategy)
        observation["recorded_github_writes"] = sum(map(len, (
            recorder.comments, recorder.merged, recorder.pushed, recorder.review_comments,
            recorder.reviews, recorder.statuses, recorder.updated_branches, recorder.created_prs,
        )))
        return observation
    finally:
        runtime.checkpointer.conn.close()
        nodes.memory_store.close()


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write(path: Path, body: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _observations(paths: list[Path]) -> list[dict]:
    result = []
    for path in paths:
        data = _load(path)
        result.extend(data if isinstance(data, list) else [data])
    return result


def main(argv: list[str] | None = None) -> int:
    """Run an evaluation subcommand and write its JSON artifact."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collect_args = commands.add_parser("collect", help="collect an existing journal and checkpoint")
    collect_args.add_argument("--journal", type=Path, required=True)
    collect_args.add_argument("--checkpoint", type=Path, required=True)
    collect_args.add_argument("--job-id", required=True)
    collect_args.add_argument("--strategy", choices=STRATEGIES, required=True)
    collect_args.add_argument("--out", type=Path, required=True)
    compare_args = commands.add_parser("compare", help="score observations against the human gold manifest")
    for option in ("full", "targeted"):
        compare_args.add_argument(f"--{option}", type=Path, nargs="+", required=True)
    compare_args.add_argument("--gold", type=Path, required=True)
    compare_args.add_argument("--out", type=Path, required=True)
    run_args = commands.add_parser("run", help="run a shadow comparison on frozen local checkouts")
    run_args.add_argument("--inputs", type=Path, required=True)
    run_args.add_argument("--out", type=Path, required=True)
    run_args.add_argument("--real-models", action="store_true", required=True)
    run_args.add_argument("--strategy", choices=STRATEGIES)
    run_args.add_argument("--job-id", action="append")
    args = parser.parse_args(argv)

    try:
        if args.command == "collect":
            _write(args.out, collect(args.journal, args.checkpoint, args.job_id, args.strategy))
        elif args.command == "compare":
            report = compare(_observations(args.full), _observations(args.targeted), _load(args.gold))
            _write(args.out, report)
            return 0 if report["pass"] else 1
        else:
            cfg = load_settings()
            cfg.validate(require_docker=True, require_github=False)
            seeds = [seed for seed in _load(args.inputs) if not args.job_id or seed["job_id"] in args.job_id]
            if not seeds or (args.job_id and {seed["job_id"] for seed in seeds} != set(args.job_id)):
                raise ValueError("no frozen input for a requested job ID")
            for strategy in (args.strategy,) if args.strategy else STRATEGIES:
                for seed in seeds:
                    directory = args.out / strategy / seed["job_id"]
                    observation = run_case(seed, args.inputs.parent, directory, strategy, cfg)
                    _write(directory / "observation.json", observation)
                    print(f"{strategy} {seed['job_id']}: {observation['outcome'] or 'paused or incomplete'}", flush=True)
    except (ConfigError, KeyError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"Reviewer evaluation: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
