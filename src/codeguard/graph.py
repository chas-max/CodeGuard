"""LangGraph 状态机，包含中央编排、并行审查、周期与结案 QA。"""
from __future__ import annotations

import sqlite3

from langgraph.graph import END, START, StateGraph
from langgraph.checkpoint.sqlite import SqliteSaver

from .nodes import ReviewNodes
from .state import ReviewState

REVIEWER_BRANCH_NODES = (
    "review_logic",
    "review_security",
    "review_architecture",
    "review_tests",
)


def build_graph(nodes: ReviewNodes, checkpointer=None):
    """构建并编译 CodeGuard 多 Agent 编排状态图。"""
    g = StateGraph(ReviewState)

    # Node 1, Orchestrator & Node 2
    g.add_node("prepare_context", nodes.prepare_context)
    g.add_node("orchestrator", nodes.orchestrator)
    g.add_node("pr_reader", nodes.pr_reader)

    # Node 3 (单路/子集/4路并行扇出) & Node 4 (扇入综合)
    g.add_node("dispatch_reviewers", nodes.dispatch_reviewers)
    g.add_node("review_logic", nodes.review_logic)
    g.add_node("review_security", nodes.review_security)
    g.add_node("review_architecture", nodes.review_architecture)
    g.add_node("review_tests", nodes.review_tests)
    g.add_node("synthesize_findings", nodes.synthesize_findings)

    # Node 5 & Node 6 (周期性编排审计) & Node 9 (前置验证门禁)
    g.add_node("coder_agent", nodes.coder_agent)
    g.add_node("qa_checker", nodes.qa_checker)
    g.add_node("verify_gate", nodes.verify_gate)

    # Node 7 & Node 8 & 终态程序化记忆持久化
    g.add_node("summary_and_submit", nodes.summary_and_submit)
    g.add_node("merge_gate", nodes.merge_gate)
    g.add_node("human_approval", nodes.human_approval)
    g.add_node("merge", nodes.merge)
    g.add_node("persist_memory_and_finalize", nodes.persist_memory_and_finalize)

    # 主流程边与编排条件路由
    g.add_edge(START, "prepare_context")
    g.add_conditional_edges(
        "prepare_context",
        nodes.route_after_prepare,
        {
            "orchestrator": "orchestrator",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "orchestrator",
        nodes.route_after_orchestrator,
        {
            "pr_reader": "pr_reader",
            "dispatch_reviewers": "dispatch_reviewers",
            "coder_agent": "coder_agent",
            "qa_checker": "qa_checker",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "pr_reader",
        nodes.route_after_pr_reader,
        {
            "orchestrator": "orchestrator",
            "qa_checker": "qa_checker",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )

    def select_reviewers(state: ReviewState) -> list[str]:
        orch_roles = [r for r in (state.get("orchestrator_selected_reviewers") or []) if r in REVIEWER_BRANCH_NODES]
        orch_mode = str(state.get("orchestrator_dispatch_mode") or "")
        if state.get("reviewer_strategy") == "targeted":
            if orch_roles and orch_mode in ("single", "subset"):
                return orch_roles
            selected = (state.get("reviewer_plan") or {}).get("selection") or {}
            return [role for role in REVIEWER_BRANCH_NODES if role in selected] or ["synthesize_findings"]
        if orch_roles:
            return orch_roles
        return list(REVIEWER_BRANCH_NODES)

    g.add_conditional_edges(
        "dispatch_reviewers",
        select_reviewers,
        [*REVIEWER_BRANCH_NODES, "synthesize_findings"],
    )
    for branch in REVIEWER_BRANCH_NODES:
        g.add_edge(branch, "synthesize_findings")

    g.add_conditional_edges(
        "synthesize_findings",
        nodes.route_after_synthesize,
        {
            "orchestrator": "orchestrator",
            "qa_checker": "qa_checker",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "coder_agent",
        nodes.route_after_coder,
        {
            "verify_gate": "verify_gate",
            "orchestrator": "orchestrator",
            "qa_checker": "qa_checker",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "verify_gate",
        nodes.route_after_verify_gate,
        {
            "orchestrator": "orchestrator",
            "qa_checker": "qa_checker",
            "summary_and_submit": "summary_and_submit",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "qa_checker",
        nodes.route_after_qa,
        {
            "orchestrator": "orchestrator",
            "verify_gate": "verify_gate",
            "summary_and_submit": "summary_and_submit",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "summary_and_submit",
        nodes.route_after_summary,
        {
            "qa_checker": "qa_checker",
            "merge_gate": "merge_gate",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "merge_gate",
        nodes.route_after_merge_gate,
        {
            "merge": "merge",
            "human_approval": "human_approval",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_conditional_edges(
        "human_approval",
        nodes.route_after_human,
        {
            "merge_gate": "merge_gate",
            "human_approval": "human_approval",
            "persist_memory_and_finalize": "persist_memory_and_finalize",
        },
    )
    g.add_edge("merge", "persist_memory_and_finalize")
    g.add_edge("persist_memory_and_finalize", END)

    return g.compile(checkpointer=checkpointer)


def make_checkpointer(path):
    """创建 SQLite LangGraph 检查点存储器。"""
    if hasattr(path, "parent"):
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn)


__all__ = ["REVIEWER_BRANCH_NODES", "build_graph", "make_checkpointer"]
