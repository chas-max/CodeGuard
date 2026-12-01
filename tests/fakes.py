"""测试基建：Fake LLM / GitHub / Sandbox 与 fixture 仓库。"""
from __future__ import annotations

import json
import subprocess
from collections import deque
from pathlib import Path
from typing import Iterable

from codeguard.models import SandboxStatus
from codeguard.sandbox.models import SandboxResult, SandboxSpec
from codeguard.tools.fs_tools import ReadFileArgs
from codeguard.tools.spec import ToolResult, ToolSpec
from eval.local_github import LocalGitHub


class FakeResponse:
    def __init__(self, content: str):
        self.content = content
        self.usage_metadata = None


class FakeLLM:
    def __init__(self, responses: list[str]):
        self._queue = deque(responses)
        self.prompts: list[str] = []
        self.messages_history: list[list] = []

    def _record_messages(self, messages) -> str:
        msg_list = list(messages)
        self.messages_history.append(msg_list)
        joined = "\n\n".join(str(getattr(m, "content", m)) for m in msg_list)
        self.prompts.append(joined)
        return joined

    def invoke(self, messages):
        joined = self._record_messages(messages)
        if not self._queue:
            raise RuntimeError(f"FakeLLM 队列耗尽: {joined[:80]!r}")
        return FakeResponse(self._queue.popleft())


class FakeProvider:
    def __init__(self, mapping: dict[str, list[str]]):
        self._mapping = mapping

    def __call__(self, role: str) -> FakeLLM:
        val = self._mapping.get(role, [])
        if isinstance(val, _AutoOrchestratorQueue):
            return AdaptiveOrchestratorLLM()
        return FakeLLM(list(val))


class RepeatingLLM(FakeLLM):
    """队列耗尽后重复最后一个响应。

    全链路伪 PR 只需要「每个 role 至少有一个合法输出」，不该关心调用了几次
    （重试、多轮修复都会多调），所以这里不做逐条脚本化。
    """

    def invoke(self, messages):
        joined = self._record_messages(messages)
        if not self._queue:
            raise RuntimeError(f"RepeatingLLM 没有配置响应: {joined[:80]!r}")
        if len(self._queue) > 1:
            return FakeResponse(self._queue.popleft())
        return FakeResponse(self._queue[0])


class RepeatingProvider:
    """按 role 给一个固定响应；role 未配置直接报错，避免静默走空分支。"""

    def __init__(self, mapping: dict[str, str]):
        self._mapping = mapping

    def __call__(self, role: str) -> RepeatingLLM:
        if role not in self._mapping:
            raise RuntimeError(f"RepeatingProvider 未配置 role: {role}")
        val = self._mapping[role]
        if isinstance(val, _AutoOrchestratorStr):
            return AdaptiveOrchestratorLLM()  # type: ignore[return-value]
        return RepeatingLLM([val])


class _AutoOrchestratorQueue(list):
    """标记由 v2_provider_map 生成的默认编排队列，兼容 list 接口并在 FakeProvider 中触发自适应编排。"""


class _AutoOrchestratorStr(str):
    """标记由 v2_repeating_map 生成的默认编排哨兵。"""


def _extract_json_after_marker(text: str, marker: str) -> dict | None:
    idx = text.find(marker)
    if idx == -1:
        return None
    brace = text.find("{", idx)
    if brace == -1:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, brace)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


class AdaptiveOrchestratorLLM(FakeLLM):
    """自适应编排 Agent 测试替身：解析全局状态摘要与上一步返回结果动态生成 OrchestratorDecision。"""

    def __init__(self):
        super().__init__([])

    def invoke(self, messages):
        joined = self._record_messages(messages)
        user_text = str(getattr(messages[-1], "content", joined))
        snap = _extract_json_after_marker(user_text, "## 当前流水线全局状态摘要") or {}
        last = _extract_json_after_marker(user_text, "## 上一个被调用 Agent 返回结果") or {}

        last_agent = str(last.get("agent") or "")
        last_status = str(last.get("status") or "")
        review_round = int(snap.get("review_round") or 0)
        fix_round = int(snap.get("fix_round") or 0)
        val_status = str((snap.get("validation_report") or {}).get("status") or "")
        directive = snap.get("fix_directive_summary") or {}
        needs_mod = bool(directive.get("needs_modification"))

        if snap.get("escalation_reason"):
            decision = {
                "action": "finish",
                "reason": "已触发升级人工条件，结束编排",
                "finish_reason": str(snap.get("escalation_reason")),
                "confidence": 0.95,
            }
        elif not snap.get("has_pr_brief"):
            decision = {
                "action": "call_pr_reader",
                "reason": "尚未提取 PR 结构化信息，先调用 pr_reader",
                "expected_goal": "提取 pr_brief 与风险等级",
                "confidence": 0.95,
            }
        elif review_round == 0:
            decision = {
                "action": "call_reviewers",
                "reviewer_mode": "parallel_all",
                "selected_reviewers": [
                    "review_logic", "review_security", "review_architecture", "review_tests",
                ],
                "reason": "PR 信息已提取，调度检查 Agent 执行初审",
                "expected_goal": "识别阻塞缺陷并汇总 FixDirective",
                "confidence": 0.93,
            }
        elif snap.get("needs_rereview") and val_status == "passed" and review_round < 5:
            decision = {
                "action": "call_reviewers",
                "reviewer_mode": "parallel_all",
                "selected_reviewers": [
                    "review_logic", "review_security", "review_architecture", "review_tests",
                ],
                "reason": "Coder 修复并过 Verify Gate，调度复审确认问题已收敛",
                "expected_goal": "增量复审验证修复有效且无新回归",
                "confidence": 0.92,
            }
        elif val_status == "failed" and fix_round < 5:
            decision = {
                "action": "call_coder",
                "reason": "Verify Gate 未通过，调度 Coder 修复验证错误",
                "expected_goal": "修复语法/Lint/单测错误并通过 Verify Gate",
                "confidence": 0.9,
            }
        elif last_agent == "coder" and last_status == "failed" and fix_round < 5:
            decision = {
                "action": "call_coder",
                "reason": "上一轮 Coder 修复失败，重试修复",
                "expected_goal": "产出有效补丁并通过 Verify Gate",
                "confidence": 0.88,
            }
        elif needs_mod and fix_round < 5 and review_round < 5:
            decision = {
                "action": "call_coder",
                "reason": "存在待自动修复阻塞项，调度 Coder 修复",
                "expected_goal": "按 FixDirective 解决阻塞问题",
                "confidence": 0.94,
            }
        else:
            decision = {
                "action": "finish",
                "reason": "所有可自动处理检查与修复均已收敛",
                "finish_reason": "编排收敛完成，进入验证与交付流程",
                "confidence": 0.95,
            }
        return FakeResponse(json.dumps(decision, ensure_ascii=False))



class FakeGitHub(LocalGitHub):
    """测试替身：行为复用 `eval.local_github.LocalGitHub`，只改默认 merge sha。

    单一实现避免测试替身与离线运行器的行为漂移。
    """

    def __init__(self, merge_sha: str = "merge0123456789abcdef0123456789abcdef"):
        super().__init__(merge_sha=merge_sha)

    def get_user(self) -> dict:
        return {"login": "tester"}


class FakeAppAuth:
    """GitHub App 鉴权替身：不触网，记录 invalidate/refresh 调用。"""

    def __init__(self, *, configured: bool = True, slug: str = "codeguard", repos: list[dict] | None = None):
        self._configured = configured
        self.slug = slug
        self._repos = list(repos if repos is not None else [{
            "full_name": "acme/demo", "private": False, "default_branch": "main",
            "description": "demo repo", "html_url": "https://github.com/acme/demo",
            "language": "Python", "pushed_at": "", "open_issues": 0, "installation_id": 1,
        }])
        self.invalidated: list[str | None] = []
        self.refreshed = 0
        self.cleared = 0
        self.last_error = ""

    @property
    def configured(self) -> bool:
        return self._configured

    def load(self):
        return None

    def manifest(self, public_url: str, *, name: str = "CodeGuard") -> dict:
        base = public_url.rstrip("/")
        return {
            "name": name,
            "hook_attributes": {"url": f"{base}/webhooks/github", "active": True},
            "redirect_url": f"{base}/api/github/app/callback",
        }

    def exchange_manifest(self, code: str):
        from codeguard.github.app_auth import AppCredentials

        if code == "used":
            from codeguard.errors import GitHubAuthError

            raise GitHubAuthError("code 已使用")
        self._configured = True
        return AppCredentials(app_id=123, slug=self.slug, private_key="pem", webhook_secret="s" * 32)

    def installations(self, *, refresh: bool = False) -> list[dict]:
        if refresh:
            self.refreshed += 1
        return [{"id": 1, "account": {"login": "acme"}}]

    def repos(self, *, refresh: bool = False) -> list[dict]:
        if refresh:
            self.refreshed += 1
        return list(self._repos)

    def token_for_repo(self, repo: str | None = None) -> str:
        return "ghs_fake"

    def invalidate(self, repo: str | None = None) -> None:
        self.invalidated.append(repo)

    def install_url(self) -> str:
        return f"https://github.com/apps/{self.slug}/installations/new"

    def webhook_secret(self) -> str:
        return "s" * 32

    def status(self) -> dict:
        return {
            "configured": self._configured,
            "app_id": 123 if self._configured else 0,
            "slug": self.slug if self._configured else "",
            "name": "CodeGuard",
            "owner": "acme",
            "html_url": f"https://github.com/apps/{self.slug}",
            "install_url": self.install_url() if self._configured else "",
            "installations": 1 if self._configured else 0,
            "repos": len(self._repos) if self._configured else 0,
            "webhook_configured": self._configured,
            "private_key_configured": self._configured,
            "last_error": self.last_error,
        }

    def clear(self) -> None:
        self.cleared += 1
        self._configured = False


class FakeSandbox:
    """根据 workspace 目录名返回脚本化结果。"""

    def __init__(self, handler=None):
        self.specs: list[SandboxSpec] = []
        self._handler = handler

    def run(self, spec: SandboxSpec) -> SandboxResult:
        self.specs.append(spec)
        if self._handler is not None:
            return self._handler(spec)
        name = spec.workspace.name
        if name == "base":
            return SandboxResult(status=SandboxStatus.failed, exit_code=1, stdout="base failed")
        if name.startswith("fix_"):
            return SandboxResult(status=SandboxStatus.passed, exit_code=0, stdout="fix passed")
        return SandboxResult(status=SandboxStatus.passed, exit_code=0, stdout="head passed")


class FakeToolBox:
    """脚本化工具箱：按队列返回 ToolResult，记录 dispatch 调用。"""

    def __init__(
        self,
        results: Iterable[ToolResult] | None = None,
        *,
        specs: list[ToolSpec] | None = None,
        role: str = "fake",
        capability: str = "read",
    ):
        self.role = role
        self.capability = capability
        self._specs = specs if specs is not None else [
            ToolSpec(
                name="read_file", description="fake read", args_model=ReadFileArgs,
                capability="read",
            )
        ]
        self._queue = deque(results or [])
        self.calls: list[tuple[str, dict]] = []
        self._events: list[dict] = []
        self._deadline = None

    def specs(self) -> list[ToolSpec]:
        return list(self._specs)

    def set_deadline(self, deadline) -> None:
        self._deadline = deadline

    def dispatch(self, name: str, args: dict) -> ToolResult:
        self.calls.append((name, args))
        if self._queue:
            result = self._queue.popleft()
        else:
            result = ToolResult(status="failed", error="FakeToolBox 结果队列已耗尽")
        result.output_chars = result.output_chars or len(result.content)
        self._events.append({
            "role": self.role, "tool": name, "args": json.dumps(args, ensure_ascii=False)[:200],
            "status": result.status, "duration_ms": result.duration_ms,
            "output_chars": result.output_chars, "error": result.error,
        })
        return result

    @property
    def events(self) -> list[dict]:
        return list(self._events)


def init_git(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(path), check=False, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=False, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "test"], check=False, capture_output=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=False, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=False, capture_output=True)


def make_fixture_repo(tmp_path: Path) -> tuple[Path, Path]:
    """base 有 bug + 复现测试；head 为修复版本。"""
    base = tmp_path / "base"
    head = tmp_path / "head"
    for root in (base, head):
        (root / "tests").mkdir(parents=True, exist_ok=True)
    (base / "calc.py").write_text(
        "def divide_safe(a: float, b: float) -> float:\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (head / "calc.py").write_text(
        "def divide_safe(a: float, b: float) -> float:\n"
        "    if b == 0:\n"
        "        return 0.0\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (base / "tests" / "test_calc.py").write_text(
        "from calc import divide_safe\n\n"
        "def test_zero_divide():\n"
        "    assert divide_safe(10, 0) == 0.0\n",
        encoding="utf-8",
    )
    (head / "tests" / "test_calc.py").write_text(
        "from calc import divide_safe\n\n"
        "def test_zero_divide():\n"
        "    assert divide_safe(10, 0) == 0.0\n",
        encoding="utf-8",
    )
    init_git(base)
    init_git(head)
    return base, head


CLAIM_JSON = json.dumps({
    "kind": "bugfix",
    "statement": "divide_safe(10, 0) 抛 ZeroDivisionError",
    "expected": "返回 0.0",
    "actual": "抛异常",
    "repro_steps": ["调用 divide_safe(10, 0)"],
    "affected_paths": ["calc.py"],
    "linked_issue": 1,
    "confidence": 0.95,
}, ensure_ascii=False)

SEMANTIC_EMPTY = json.dumps({"findings": [], "limitations": []}, ensure_ascii=False)
REVIEW_APPROVE = json.dumps({
    "verdict": "approve",
    "confidence": 0.9,
    "summary": "修复正确",
    "findings": [],
    "fix_instructions": [],
    "residual_risks": [],
}, ensure_ascii=False)

PR_BRIEF_LOW_JSON = json.dumps({
    "problem_summary": "更新文档与非敏感注释说明",
    "change_intent": "docs",
    "before_behavior": "文档说明较旧",
    "after_behavior": "文档与注释更清晰",
    "background_context": "低风险文档调整",
    "llm_suggested_level": "low",
    "escalation_reasons": [],
    "affected_modules": ["docs/guide.md"],
    "risk_highlights": [],
}, ensure_ascii=False)

PR_BRIEF_MEDIUM_JSON = json.dumps({
    "problem_summary": "调整常规业务逻辑并验证行为",
    "change_intent": "change",
    "before_behavior": "旧实现未处理边界",
    "after_behavior": "已调整逻辑实现",
    "background_context": "常规代码变更",
    "llm_suggested_level": "medium",
    "escalation_reasons": [],
    "affected_modules": ["calc.py"],
    "risk_highlights": [],
}, ensure_ascii=False)

PR_BRIEF_BUGFIX_JSON = json.dumps({
    "problem_summary": "divide_safe(10, 0) 抛 ZeroDivisionError",
    "change_intent": "bugfix",
    "before_behavior": "divide_safe(10, 0) 抛出异常",
    "after_behavior": "divide_safe(10, 0) 安全返回 0.0",
    "background_context": "修复除零异常",
    "llm_suggested_level": "medium",
    "escalation_reasons": [],
    "affected_modules": ["calc.py"],
    "risk_highlights": [],
}, ensure_ascii=False)

PR_BRIEF_CRITICAL_JSON = json.dumps({
    "problem_summary": "涉及鉴权、密钥或关键路径改动",
    "change_intent": "change",
    "before_behavior": "旧鉴权校验逻辑",
    "after_behavior": "更新核心鉴权路径",
    "background_context": "高危核心路径",
    "llm_suggested_level": "critical",
    "escalation_reasons": ["触及核心安全路径"],
    "affected_modules": ["src/auth/login.py"],
    "risk_highlights": ["需要严格安全复核"],
}, ensure_ascii=False)

REVIEW_PASS_JSON = json.dumps({
    "needs_modification": False,
    "summary": "审查通过，未发现需要修改的问题",
    "findings": [],
    "memory_notes": [],
    "confidence": 0.92,
}, ensure_ascii=False)

QA_PASS_JSON = json.dumps({
    "audit_scope": "orchestration",
    "has_orchestration_error": False,
    "error_severity": "none",
    "orchestration_errors": [],
    "verdict": "pass",
    "is_aligned": True,
    "has_scope_drift": False,
    "alignment_score": 1.0,
    "item_checks": [],
    "drift_details": [],
    "redirect_instructions": [],
    "summary": "编排记录因果清晰且未发现编排错误",
}, ensure_ascii=False)

ORCH_CALL_PR_READER_JSON = json.dumps({
    "action": "call_pr_reader",
    "reason": "冷启动先调用 pr_reader 提取 PR 信息",
    "expected_goal": "获取 pr_brief",
    "confidence": 0.95,
}, ensure_ascii=False)

ORCH_CALL_REVIEWERS_JSON = json.dumps({
    "action": "call_reviewers",
    "reviewer_mode": "parallel_all",
    "selected_reviewers": ["review_logic", "review_security", "review_architecture", "review_tests"],
    "reason": "并行调用 4 路检查 Agent 审查变更",
    "expected_goal": "发现潜在缺陷",
    "confidence": 0.92,
}, ensure_ascii=False)

ORCH_FINISH_JSON = json.dumps({
    "action": "finish",
    "reason": "检查已收敛",
    "finish_reason": "检查完成，进入验证与交付",
    "confidence": 0.95,
}, ensure_ascii=False)


def v2_provider_map(
    *,
    pr_brief: str = PR_BRIEF_MEDIUM_JSON,
    rounds: int = 1,
    overrides: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """构造 CodeGuard v2 全节点测试所需的角色响应映射。"""
    base: dict[str, list[str]] = {
        "orchestrator": _AutoOrchestratorQueue([
            ORCH_CALL_PR_READER_JSON,
            ORCH_CALL_REVIEWERS_JSON,
            ORCH_FINISH_JSON,
        ]),
        "pr_reader": [pr_brief],
        "review_logic": [REVIEW_PASS_JSON] * rounds,
        "review_security": [REVIEW_PASS_JSON] * rounds,
        "review_architecture": [REVIEW_PASS_JSON] * rounds,
        "review_tests": [REVIEW_PASS_JSON] * rounds,
        "qa_checker": [QA_PASS_JSON] * max(rounds, 4),
    }
    if overrides:
        for key, value in overrides.items():
            base[key] = list(value)
    return base


def v2_repeating_map(
    *,
    pr_brief: str = PR_BRIEF_MEDIUM_JSON,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """构造 RepeatingProvider 使用的单例响应映射。"""
    base: dict[str, str] = {
        "orchestrator": _AutoOrchestratorStr(ORCH_FINISH_JSON),
        "pr_reader": pr_brief,
        "review_logic": REVIEW_PASS_JSON,
        "review_security": REVIEW_PASS_JSON,
        "review_architecture": REVIEW_PASS_JSON,
        "review_tests": REVIEW_PASS_JSON,
        "qa_checker": QA_PASS_JSON,
        "coder": json.dumps({"patch": "", "modified_files": [], "explanation": ""}),
    }
    if overrides:
        base.update(overrides)
    return base

