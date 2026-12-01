"""Select reviewer roles and prepare bounded, repository-scoped evidence."""
from __future__ import annotations

import ast
import codecs
import json
import os
import re
import textwrap
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

from ..models import REVIEWER_ROLES, validate_repo_path
from .diff import IGNORE_DIRS
from .policy import Policy, matches_any, path_matches
from .repo_map import LANGUAGE_BY_EXT, is_test_path
from .rules import DEPENDENCY_PATTERNS
from .tests_guard import COVERAGE_RE

CORE_ROLES = ("review_logic", "review_security")
_RULE_FILES = ("AGENTS.md", "AGENT.md", "CLAUDE.md", "README.md", "README.rst", "README")
_DOC_SUFFIXES = {".md", ".rst", ".txt", ".adoc"}
_SOURCE_SUFFIXES = (LANGUAGE_BY_EXT.keys() - _DOC_SUFFIXES) | {".sh", ".php", ".kt", ".swift", ".vue", ".svelte"}
_DIFF_LIMIT = 35_000
_CONTEXT_LIMIT = 24_000
_READ_LIMIT = 40_000
_INDEX_LIMIT = 400
_RULE_LIMIT = 8_000
_RULE_PACKET_LIMIT = 14_000
_RULE_REFERENCE_LIMIT = 4
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_GUIDE_SECTION = re.compile(r"^##\s+path:\s*(.+?)\s*$", re.IGNORECASE)
_RULE_TEXT = re.compile(
    r"\b(?:must(?:\s+not)?|should(?:\s+not)?|shall|always|never|required|forbidden|do not|"
    r"(?:only|prohibit)\s+\w+)\b|^(?:use|keep|avoid|ensure|require|run|prefer|preserve|no)\b|"
    r"必须|禁止|不得|务必|一律|不可|请勿|优先使用|应当|统一返回|上限|跳过|不接受|只能|严禁",
    re.IGNORECASE,
)
_RULE_HEADING = re.compile(
    r"(?:rules|guidelines|conventions|standards|requirements|code style|review guidance|规范|约定|要求|规则)",
    re.IGNORECASE,
)
_CHECKLIST_INTRO = re.compile(
    r"(?:\b(?:checklist|(?:required|mandatory) checks|(?:check|verify) the following|items to (?:check|verify))\b|"
    r"检查清单|核对清单|审查要点|必须检查).*[:：]$", re.IGNORECASE,
)
_LIST_ITEM = re.compile(r"^(?:[-*+]\s+|\d+(?:[.)]\s+|[、．）]\s*))(?:\[[ xX]\]\s+)?")
_MARKDOWN_REFERENCE = re.compile(r"`([^`]+\.md)`|\[[^]]*\]\(([^)]+\.md)\)", re.IGNORECASE)
_BASELINE_ASSERTION = re.compile(r"^(?:(?:是|为|作为)(?:需求|设计)基线|(?:is|serves as) (?:the )?(?:requirements?|design) baseline\b)", re.IGNORECASE)
_BASELINE_DIRECTIVES = (
    (re.compile(r"^(?:审查时)?(?:应|请|必须)?(?:将|把)$"), re.compile(r"^视为(?:需求|设计)基线")),
    (re.compile(r"^(?:treat|use|regard)$", re.IGNORECASE),
     re.compile(r"^as (?:the )?(?:requirements?|design) baseline\b", re.IGNORECASE)),
)
_NO_TEST_FILE_DELETION = re.compile(
    r"^(?:do not|never) (?:delete|remove) (?:existing )?test files[.!]?$|"
    r"^(?:不得|禁止)(?:删除|移除)(?:已有|现有)?测试文件[。！]?$", re.IGNORECASE,
)
_COVERAGE_RULE = re.compile(
    r"(?:include|add|requires?) (?:an? |new )?(?:regression|unit|integration|coverage) tests?\b|"
    r"(?:必须|需要|应当)(?:新增|添加|补充|包含).{0,12}(?:测试|覆盖)", re.IGNORECASE,
)
_INGRESS_PATH = re.compile(
    r"(?:^|[/_.-])(?:api|routes?|controllers?|handlers?|views?|server|middleware|auth|security|"
    r"webhook|schema|validators?|permissions?|config|settings|uploads?|serializers?)(?:$|[/_.-])", re.IGNORECASE,
)
_INGRESS_TEXT = re.compile(
    r"\b(?:request\.(?:json|body|args|params|query_params|headers|files|form|cookies)|"
    r"req\.(?:body|params|query|headers|cookies)|APIRouter\(|FastAPI\(|(?:app|router)\.(?:get|post|route|use)\()"
)
_SCRIPT_DOC = re.compile(r"^\+#!|^new mode 100755$|^new file mode 100755$", re.MULTILINE)


@dataclass(frozen=True)
class _DiffSection:
    paths: tuple[str, ...]
    text: str
    complete: bool


def _path(value: object) -> str:
    if not isinstance(value, str) or ":" in value or "\x00" in value:
        return ""
    try:
        path = validate_repo_path(value)
    except ValueError:
        return ""
    return "" if _git_metadata(PurePosixPath(path)) else path


def _git_metadata(path: PurePosixPath | Path) -> bool:
    return any(part.rstrip(" .").casefold() == ".git" for part in path.parts)


def _header_path(value: str) -> str:
    # Git quotes names with special characters and octal-escapes their UTF-8 bytes.
    if value.startswith('"'):
        try:
            value = ast.literal_eval("b" + value).decode("utf-8")
        except (SyntaxError, TypeError, UnicodeError, ValueError):
            return ""
    return _path(value[2:]) if value.startswith(("a/", "b/")) else ""


def _split_diff(diff: str) -> list[_DiffSection]:
    """Index file sections and detect interrupted hunks using their declared counts."""
    lines = diff.splitlines(keepends=True)
    sections: list[_DiffSection] = []
    paths: list[str] = []
    start = 0
    old_left = new_left = 0
    complete = True
    has_header = False
    changes_content = False

    def flush(end: int) -> None:
        if end > start:
            sections.append(_DiffSection(tuple(dict.fromkeys(paths)), "".join(lines[start:end]),
                                         bool(paths) and complete and changes_content and old_left == new_left == 0))

    for index, line in enumerate(lines):
        pair = (line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ ")
                and old_left == new_left == 0)
        if line.startswith("diff --git ") or (pair and has_header):
            flush(index)
            start, paths, complete, has_header = index, [], True, False
            old_left = new_left = 0
            changes_content = False
        if line.startswith("diff --git "):
            # Plus/minus file markers supply the paths for content edits. The git header
            # also covers mode-only changes, which have no hunk or file markers.
            header = line.removeprefix("diff --git ").strip()
            match = re.fullmatch(r'(a/.*?|"a/.*?") (b/.*|"b/.*")', header)
            if match:
                paths.extend(path for value in match.groups() if (path := _header_path(value)))
        elif pair:
            paths = [path for entry in lines[index:index + 2] if (path := _header_path(entry[4:].rstrip("\r\n")))]
            has_header = True
        elif hunk := _HUNK.match(line):
            complete &= old_left == new_left == 0
            old, new = hunk.groups()
            old_left, new_left = int(old or "1"), int(new or "1")
            changes_content = True
        elif old_left or new_left:
            old_left -= line.startswith(("-", " "))
            new_left -= line.startswith(("+", " "))
            complete &= line.startswith(("-", "+", " ", "\\ No newline")) and min(old_left, new_left) >= 0
        elif line.startswith(("Binary files ", "GIT binary patch")):
            complete = False
        elif line.startswith(("new mode ", "rename to ", "copy to ", "new file mode ", "deleted file mode ")):
            changes_content = True
    flush(len(lines))
    return sections


@dataclass(frozen=True)
class _Text:
    value: str = ""
    present: bool = False
    complete: bool = True
    has_bom: bool = False


def _reader() -> Callable[[Path, str], _Text]:
    @lru_cache(maxsize=None)
    def read(root: Path, rel: str) -> _Text:
        path = root / rel
        try:
            resolved = path.resolve()
            if (path.is_symlink() or not resolved.is_relative_to(root)
                    or _git_metadata(resolved.relative_to(root))):
                return _Text(present=True, complete=False)
            if not path.exists():
                return _Text()
            if not path.is_file():
                return _Text(present=True, complete=False)
            with path.open("rb") as stream:
                data = stream.read(_READ_LIMIT + 1)
            if b"\x00" in data:
                return _Text(present=True, complete=False)
            try:
                value = codecs.getincrementaldecoder("utf-8-sig")().decode(data, final=len(data) <= _READ_LIMIT)
            except UnicodeDecodeError:
                return _Text(present=True, complete=False)
            return _Text(value, True, len(data) <= _READ_LIMIT, data.startswith(codecs.BOM_UTF8))
        except (OSError, RuntimeError, ValueError):
            return _Text(present=True, complete=False)

    return read


def _instruction_file(path: str, guidance: str) -> bool:
    return (PurePosixPath(path).name.lower() in {"agents.md", "agent.md", "claude.md", "copilot-instructions.md"}
            or path == guidance or path.lower().startswith(".codeguard/"))


def _docs_path(path: str, guidance: str) -> bool:
    name = PurePosixPath(path)
    return (path.lower().startswith("docs/") and name.suffix.lower() in _DOC_SUFFIXES
            and not matches_any(name.name, [*DEPENDENCY_PATTERNS, "CMakeLists.txt"])
            and not is_test_path(path) and not _instruction_file(path, guidance))


@dataclass(frozen=True)
class _ScopedRule:
    path: str
    line: int
    text: str
    scopes: tuple[tuple[PurePosixPath, str], ...]
    paths: tuple[str, ...]

    def evidence(self, related: tuple[str, ...] = ()) -> dict[str, Any]:
        applies_to = list(dict.fromkeys((*self.paths, *(
            path for path in related if any(_applies_to(path, *scope) for scope in self.scopes)
        ))))
        return {"path": self.path, "line": self.line, "text": self.text, "applies_to": applies_to}


def _applies_to(path: str, parent: PurePosixPath, glob: str) -> bool:
    return PurePosixPath(path).is_relative_to(parent) and (not glob or path_matches(path, glob))


def _baseline_reference(text: str) -> str:
    for match in _MARKDOWN_REFERENCE.finditer(text):
        before, after = text[:match.start()].strip(), text[match.end():].strip()
        if ((not before and _BASELINE_ASSERTION.match(after))
                or any(intro.fullmatch(before) and statement.match(after) for intro, statement in _BASELINE_DIRECTIVES)):
            return match.group(1) or match.group(2)
    return ""


def _markdown_rules(value: str, *, guide: bool, follow_reference: bool) -> Iterator[tuple[int, str, str, str]]:
    glob = ""
    fence = ""
    rule_heading = 0
    checklist = False
    for line, content in enumerate(value.splitlines(), 1):
        stripped = content.strip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = "" if fence == marker else fence or marker
            checklist = False
            continue
        if fence or not stripped:
            continue
        section = _GUIDE_SECTION.match(stripped) if guide else None
        if section:
            glob = section.group(1)
            rule_heading = 0
            checklist = False
            continue
        if heading := re.match(r"^(#+)\s+(.+)", stripped):
            level = len(heading.group(1))
            checklist = bool(_CHECKLIST_INTRO.search(heading.group(2)))
            if _RULE_HEADING.search(heading.group(2)):
                rule_heading = level
            elif level <= rule_heading:
                rule_heading = 0
            continue
        item = _LIST_ITEM.match(stripped)
        text = stripped[item.end():] if item else stripped
        if _CHECKLIST_INTRO.search(text):
            checklist = True
            continue
        if not item:
            checklist = False
        if text.startswith(("#", "<!--")):
            continue
        reference = _baseline_reference(text) if follow_reference else ""
        if reference or _RULE_TEXT.search(text) or (item and (rule_heading or checklist)):
            yield line, text, glob, reference


def _rules_for_scope(
    base: Path, paths: list[str], guidance: str, read: Callable[[Path, str], _Text],
) -> tuple[list[_ScopedRule], bool, set[str]]:
    scopes: dict[str, None] = {".": None}
    for path in paths:
        scopes.update(dict.fromkeys(parent.as_posix() for parent in reversed(PurePosixPath(path).parents)))
    sources = list(dict.fromkeys(([guidance] if guidance else []) + [
        (PurePosixPath(scope) / name).as_posix() for scope in scopes for name in _RULE_FILES
    ]))
    rules: list[_ScopedRule] = []
    references: dict[str, list[tuple[PurePosixPath, str]]] = {}
    incomplete = False
    used = 0

    def collect(source: str, source_scopes: list[tuple[PurePosixPath, str]], *, referenced: bool) -> bool:
        nonlocal incomplete, used
        data = read(base, source)
        incomplete |= not data.complete or (referenced and not data.present)
        guide = source == guidance
        follow = not referenced and (guide or PurePosixPath(source).stem.casefold() == "readme")
        for line, text, glob, reference in _markdown_rules(data.value, guide=guide, follow_reference=follow):
            applies = tuple((parent, glob or prior) for parent, prior in source_scopes)
            applied = tuple(path for path in paths if any(_applies_to(path, *scope) for scope in applies))
            if reference:
                target = _path(reference)
                if target:
                    relative_to = PurePosixPath() if guide else PurePosixPath(source).parent
                    target = (relative_to / target).as_posix()
                    references.setdefault(target, []).extend(applies if applied else ())
                elif applied:
                    incomplete = True
            if not applied:
                continue
            used += len(source) + len(text) + 32
            if used > _RULE_LIMIT:
                return False
            rules.append(_ScopedRule(source, line, text, applies, applied))
        return True

    for source in sources:
        parent = PurePosixPath() if source == guidance else PurePosixPath(source).parent
        if not collect(source, [(parent, "")], referenced=False):
            return rules, True, set(references)

    linked = [(source, scopes) for source, scopes in references.items() if scopes and source not in sources]
    incomplete |= len(linked) > _RULE_REFERENCE_LIMIT
    for source, scopes in linked[:_RULE_REFERENCE_LIMIT]:
        path = base / source
        try:
            exact_path = path.resolve() == path
        except (OSError, RuntimeError, ValueError):
            exact_path = False
        if not exact_path:
            incomplete = True
            continue
        if not collect(source, list(dict.fromkeys(scopes)), referenced=True):
            return rules, True, set(references)
    return rules, incomplete, set(references)


def _rule_packet(rules: list[_ScopedRule], related: list[str]) -> tuple[list[dict[str, Any]], bool]:
    evidence = []
    size = 2
    for rule in rules:
        item = rule.evidence(tuple(related))
        size += len(json.dumps(item, ensure_ascii=False)) + 2
        if size > _RULE_PACKET_LIMIT:
            return evidence, True
        evidence.append(item)
    return evidence, False


def _python_tree(text: str) -> ast.AST | None:
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return None


def _test_behavior_changed(old: _Text, new: _Text) -> bool:
    if old.present != new.present or not old.complete or not new.complete:
        return True
    if old.value == new.value:
        return False
    old_tree, new_tree = _python_tree(textwrap.dedent(old.value)), _python_tree(textwrap.dedent(new.value))
    if old_tree is not None and new_tree is not None:
        return ast.dump(old_tree) != ast.dump(new_tree)
    # Preserve whitespace within strings and within lines for non-Python tests.
    def meaningful(text: str) -> list[str]:
        lines = textwrap.dedent(text).splitlines()
        return [line.rstrip() for line in lines if line.strip() and not line.lstrip().startswith(("#", "//"))]

    return meaningful(old.value) != meaningful(new.value)


def _patch_changes_tests(section: _DiffSection) -> bool:
    if not section.complete or len(section.paths) > 1:
        return True
    old: list[str] = []
    new: list[str] = []
    for line in section.text.splitlines(keepends=True):
        if _HUNK.match(line):
            if _test_behavior_changed(_Text("".join(old)), _Text("".join(new))):
                return True
            old, new = [], []
        elif line.startswith(" "):
            old.append(line[1:])
            new.append(line[1:])
        elif line.startswith("-") and not line.startswith("--- "):
            old.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++ "):
            new.append(line[1:])
    return _test_behavior_changed(_Text("".join(old)), _Text("".join(new)))


def _candidate_files(root: Path, repo_map: dict[str, Any]) -> list[str]:
    indexed = repo_map.get("files") or []
    if indexed:
        return [path for item in indexed if (path := _path(item.get("path"))) and not item.get("is_binary")]
    paths: list[str] = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS and d != ".git")
        for name in sorted(files):
            if Path(name).suffix.lower() in _SOURCE_SUFFIXES:
                paths.append((Path(directory) / name).relative_to(root).as_posix())
            if len(paths) >= _INDEX_LIMIT:
                return paths
    return paths


def _distance(path: str, focus: PurePosixPath) -> int:
    candidate = PurePosixPath(path).parent
    common = len(os.path.commonprefix((candidate.parts, focus.parts)))
    return len(candidate.parts) + len(focus.parts) - 2 * common


@dataclass(frozen=True)
class _References:
    imports: frozenset[str]
    definitions: frozenset[str]
    calls: frozenset[str]


def _references(path: str, text: str) -> _References:
    imports: set[str] = set()
    definitions: set[str] = set()
    calls: set[str] = set()
    tree = _python_tree(text) if path.endswith(".py") else None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.replace(".", "/") for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = (node.module or "").replace(".", "/")
                if node.level:
                    parents = PurePosixPath(path).parts[:-node.level]
                    module = "/".join(part for part in (*parents, module) if part)
                if module:
                    imports.add(module)
                imports.update(f"{module}/{alias.name}" for alias in node.names if module)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                definitions.add(node.name)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.add(node.func.id)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                calls.add(node.func.attr)
    else:
        imports.update(re.findall(r"(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*)['\"]([^'\"]+)['\"]", text))
        definitions.update(re.findall(r"\b(?:function|class|def)\s+([A-Za-z_$][\w$]*)", text))
        calls.update(re.findall(r"\b([A-Za-z_$][\w$]*)\s*\(", text))
    return _References(frozenset(imports), frozenset(definitions), frozenset(calls))


def _imports_path(imports: frozenset[str], path: str) -> bool:
    module = PurePosixPath(path).with_suffix("").as_posix().removesuffix("/__init__")
    return any(module == name or module.endswith("/" + name.removeprefix("./")) for name in imports)


def _related_context(
    root: Path, base: Path, repo_map: dict[str, Any], focus: list[str], read: Callable[[Path, str], _Text],
    *, include_tests: bool,
) -> tuple[list[str], list[str], list[str]]:
    files = _candidate_files(root, repo_map)
    source = [path for path in focus if not is_test_path(path)]
    parents = [PurePosixPath(path).parent for path in source or focus]
    nearest = sorted(
        (path for path in files if path not in focus and PurePosixPath(path).suffix.lower() in _SOURCE_SUFFIXES
         and (include_tests or not is_test_path(path))),
        key=lambda path: min((_distance(path, parent) for parent in parents), default=0),
    )[:_INDEX_LIMIT]
    refs = [(path, _references(path, text)) for path in focus for text in dict.fromkeys(
        [read(root, path).value, read(base, path).value]
    ) if text]
    logic: list[str] = []
    security: list[str] = []
    tests: list[str] = []
    for path in nearest:
        data = read(root, path)
        if not data.value:
            continue
        current = _references(path, data.value)
        connected = any(
            _imports_path(current.imports, changed) or _imports_path(reference.imports, path)
            or bool(reference.definitions & current.calls) or bool(current.definitions & reference.calls)
            for changed, reference in refs
        )
        if is_test_path(path):
            named = any(PurePosixPath(changed).stem in PurePosixPath(path).stem for changed in source)
            if named or connected:
                tests.append(path)
            continue
        if connected:
            logic.append(path)
        if _INGRESS_PATH.search(path) or _INGRESS_TEXT.search(data.value):
            security.append(path)
    return logic[:10], list(dict.fromkeys(security[:8] + logic[:4])), tests[:10]


def _context(
    root: Path, paths: list[str], read: Callable[[Path, str], _Text], *, prioritize_ingress: bool = False,
) -> str:
    blocks: list[str] = []
    remaining = _CONTEXT_LIMIT
    for path in dict.fromkeys(paths):
        data = read(root, path)
        if not data.value:
            continue
        start = 0
        if prioritize_ingress and (ingress := _INGRESS_TEXT.search(data.value)) and ingress.start() >= 3500:
            start = data.value.rfind("\n", 0, ingress.start() - 500) + 1
        line = data.value.count("\n", 0, start) + 1
        header = f"=== {path}:{line} ===\n"
        if remaining <= len(header) + 2:
            break
        excerpt = data.value[start:start + min(4000, remaining - len(header) - 2)]
        blocks.append(header + excerpt)
        remaining -= len(header) + len(excerpt) + 2
    return "\n\n".join(blocks)


def build_reviewer_plan(
    state: dict[str, Any], *, root: Path, base: Path, policy: Policy, deterministic_report: dict[str, Any],
    tree_hash: str, round_mode: str, active_diff: str,
) -> dict[str, Any]:
    """Build the selected roles and each role's prompt evidence for the current tree."""
    fresh = bool(tree_hash and deterministic_report.get("tree_hash") == tree_hash)
    deterministic = deterministic_report.get("findings") or []
    syntax_blocked = fresh and any(item.get("rule_id") == "SYN-001" and item.get("blocking") for item in deterministic)
    if syntax_blocked:
        return {"selection": {}, "required": [], "syntax_blocked": True, "inputs": {}, "checked_rules": [],
                "skipped": dict.fromkeys(REVIEWER_ROLES, "syntax_blocked")}

    root, base = root.resolve(), base.resolve()
    read = _reader()
    pr = state.get("pr_context") or {}
    changes = state.get("changed_files") or pr.get("changed_files") or []
    metadata = [value for change in changes for value in (
        change.get("path"), change.get("previous_filename") or change.get("old_path"),
    ) if value]
    original = list(dict.fromkeys(path for value in metadata if (path := _path(value))))
    sections = _split_diff(active_diff)
    diff_paths = {path for section in sections for path in section.paths}
    fixes = [path for item in state.get("fix_files") or [] if (path := _path(item))]
    last_fix = (state.get("fix_history") or [{}])[-1]
    current_fix_paths = [path for item in last_fix.get("files") or fixes if (path := _path(item))]
    scope = list(dict.fromkeys(original + fixes + sorted(diff_paths)))
    incremental = round_mode == "incremental"
    restored = set()
    if not incremental and state.get("candidate") == "fix" and base != root:
        for path in set(scope) - diff_paths:
            old, current = read(base, path), read(root, path)
            if old.complete and old.present and old == current:
                restored.add(path)
    focus = list(dict.fromkeys(sorted(diff_paths) + (current_fix_paths if incremental else [
        path for path in scope if path not in restored
    ])))
    test_paths = [path for path in focus if is_test_path(path)]
    unsafe_path = any(not _path(value) for value in [*metadata, *(state.get("fix_files") or [])])
    missing_scope = (not scope or unsafe_path or int(pr.get("changed_file_count") or 0) > len(set(original) | diff_paths)
                     or any(not section.paths for section in sections))
    guidance = _path(policy.review.guidance_path)
    rules, rules_incomplete, baselines = _rules_for_scope(base, focus, guidance, read)

    def is_docs(path: str) -> bool:
        return path not in baselines and _docs_path(path, guidance)

    non_docs = [path for path in scope if not is_docs(path)]
    complete_diff = bool(sections and all(section.complete for section in sections))

    def unreadable(path: str) -> bool:
        texts = (read(base, path), read(root, path))
        return not any(data.present for data in texts) or any(not data.complete and not data.value for data in texts)

    docs_only = (not missing_scope and not non_docs and complete_diff and set(scope) <= diff_paths
                 and not _SCRIPT_DOC.search(active_diff) and not any(
                     unreadable(path) or policy.is_protected(path) or read(root, path).value.startswith("#!") for path in scope
                 ))

    tier = (state.get("risk_tier") or {}).get("tier")
    tier_rule = policy.tiers.rules.get("T2")
    high_risk = (tier == "T2" or state.get("importance_level") == "critical"
                 or any(policy.is_high_risk(path) or matches_any(path, tier_rule.paths if tier_rule else []) for path in scope))
    uncertain = missing_scope or tier not in ("T0", "T1", "T2")
    all_reason = "high_risk" if high_risk else "insufficient_scope" if uncertain else ""

    guard = fresh and any(item.get("rule_id") == "TEST-001" for item in deterministic)
    guard_result = (state.get("task_results") or {}).get("tests_guard") or {}
    full_guard = (fresh and not guard and guard_result.get("status") == "ok" and not incremental and not missing_scope
                  and not fixes and state.get("candidate") != "fix" and complete_diff and set(scope) <= set(original)
                  and base != root and all(
                      (not read(base, path).present or read(root, path).present)
                      and read(base, path).complete and read(root, path).complete
                      for path in scope if is_test_path(path)
                  ))
    checked = [rule for rule in rules if full_guard and _NO_TEST_FILE_DELETION.fullmatch(rule.text)]
    checked_rules = [{**rule.evidence(), "rule_id": "TEST-001"} for rule in checked]
    pending_rules = [rule for rule in rules if rule not in checked]
    instruction_change = any(path in baselines or _instruction_file(path, guidance) for path in focus) or any(
        PurePosixPath(path).name.lower().startswith("readme")
        and any(_RULE_TEXT.search(line[1:].strip(" -*+")) for line in section.text.splitlines()
                if line.startswith(("+", "-")) and not line.startswith(("+++", "---")))
        for section in sections for path in section.paths
    )
    architecture = "rules" if pending_rules or instruction_change else "insufficient_scope" if rules_incomplete else all_reason

    affected_stems = {PurePosixPath(path).stem for path in focus if not is_test_path(path)}

    def affected_test_issue(item: dict[str, Any]) -> bool:
        anchor = item.get("root_cause") or {}
        path = _path(item.get("path"))
        stem = PurePosixPath(path).stem
        return (path in focus or _path(anchor.get("path")) in focus or (
            is_test_path(path) and stem.removeprefix("test_").removesuffix("_test") in affected_stems
        ))

    open_tests = [item for item in state.get("findings") or [] if item.get("lifecycle", "open") == "open"
                  and (item.get("category") in ("tests", "coverage") or "review_tests" in (item.get("reported_by") or []))
                  and affected_test_issue(item)]
    if incremental:
        changes_tests = any(_patch_changes_tests(section) for section in sections if any(
            is_test_path(path) for path in section.paths
        ))
    else:
        changes_tests = any(_test_behavior_changed(read(base, path), read(root, path)) for path in test_paths)
    validation = state.get("validation_report") or {}
    coverage_gap = (bool(state.get("coverage_gap")) or any(
        COVERAGE_RE.search(line) for line in active_diff.splitlines() if line.startswith(("+", "-"))
    ) or (bool(tree_hash) and validation.get("tree_hash") == tree_hash and validation.get("status") == "failed"
          and validation.get("regression_passed") is False)
        or (bool(non_docs) and not changes_tests and any(_COVERAGE_RULE.search(rule.text) for rule in pending_rules)))
    tests = ("test_guard" if guard else "open_issue" if open_tests else "test_change" if changes_tests
             else "coverage_gap" if coverage_gap else all_reason)
    core_reason = all_reason or ("" if docs_only else "required_code")
    reasons = dict(zip(REVIEWER_ROLES, [core_reason, core_reason, architecture, tests], strict=True))
    selection = {role: reason for role, reason in reasons.items() if reason}
    if not selection:
        return {"selection": {}, "required": [], "syntax_blocked": False, "inputs": {}, "checked_rules": checked_rules,
                "skipped": dict.fromkeys(REVIEWER_ROLES, "not_applicable")}

    prior_tests = [path for item in open_tests if (path := _path(item.get("path")))]
    repo_map = state.get("repo_map") or {}
    logic_files, security_files, related_tests = [], [], []
    if any(role in selection for role in (*CORE_ROLES, "review_tests")):
        logic_files, security_files, related_tests = _related_context(
            root, base, repo_map, focus, read, include_tests="review_tests" in selection,
        )
    rule_evidence, rule_packet_incomplete = _rule_packet(pending_rules, logic_files)
    core_focus = [path for path in focus if not is_docs(path)] or focus
    role_paths = {
        "review_logic": core_focus + logic_files,
        "review_security": core_focus + security_files,
        "review_architecture": focus + logic_files,
        "review_tests": test_paths + prior_tests + related_tests + core_focus,
    }
    essential = diff_paths | set(current_fix_paths) if incremental else set(scope) - restored
    evidence_missing = (missing_scope or not complete_diff or not essential <= diff_paths
                        or any(unreadable(path) for path in essential))
    code_sections = [section for section in sections if not section.paths or _SCRIPT_DOC.search(section.text) or any(
        not is_docs(path) or policy.is_protected(path) or read(root, path).value.startswith("#!")
        for path in section.paths
    )]
    core_diff = "".join(section.text for section in code_sections) if code_sections else active_diff
    inputs = {}
    for role in selection:
        diff = core_diff if role in (*CORE_ROLES, "review_tests") else active_diff
        inputs[role] = {
            "diff_text": diff[:_DIFF_LIMIT],
            "repo_context": _context(root, role_paths[role], read, prioritize_ingress=role == "review_security"),
            "rules": rule_evidence if role == "review_architecture" else [],
            "incomplete": (evidence_missing or len(diff) > _DIFF_LIMIT
                           or (role == "review_architecture" and (rules_incomplete or rule_packet_incomplete))),
        }
    required = [role for role in (REVIEWER_ROLES if high_risk else CORE_ROLES) if role in selection]
    return {"selection": selection, "required": required,
            "syntax_blocked": False, "inputs": inputs, "checked_rules": checked_rules,
            "skipped": {role: "not_applicable" for role, reason in reasons.items() if not reason}}


__all__ = ["build_reviewer_plan"]
