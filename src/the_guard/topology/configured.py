"""Declared ownership, layering, and delete-only evolution constraints."""

from __future__ import annotations

import ast
import fnmatch
import re
from collections.abc import Collection, Mapping, Sequence
from functools import lru_cache
from typing import Any, Literal

from ..config import GuardConfig
from ..finding import Finding, _line_exempts_rule
from .discovery import candidate_module_for_path
from .imports import (
    _UNSET_AST,
    extract_imports,
    owner_module,
    parse_python_ast,
    resolve_target_module,
)
from .paths import is_excluded_topology_path

_SQL_CLAUSE = r"\b(?:FROM|INTO|UPDATE|JOIN|TABLE)\s+"
_SQL_CLAUSE_RE = re.compile(_SQL_CLAUSE, re.I)
# These re.I matches for ASCII letters are not preserved by str.lower().
_SQL_ASCII_CASE_EQUIVALENTS = str.maketrans({"İ": "i", "ı": "i", "ſ": "s"})


def _normalize_sql_search_text(text: str) -> str:
    if not text.isascii():
        text = text.translate(_SQL_ASCII_CASE_EQUIVALENTS)
    return text.lower()


def in_scope(path: str, prefixes: Sequence[str]) -> bool:
    return any(
        path.startswith(prefix) or fnmatch.fnmatchcase(path, prefix)
        for prefix in prefixes
    )


def rule_in_scope(path: str, rule: Mapping[str, Any]) -> bool:
    """Return whether a configured topology rule's ``scope_prefixes`` match ``path``."""
    return in_scope(path, rule.get("scope_prefixes") or [""])


def rule_applies_to_modules(rule: Mapping[str, Any], modules: Collection[str]) -> bool:
    """Conservatively project ``rule_in_scope`` applicability onto declared module roots."""
    prefixes = tuple(rule.get("scope_prefixes", ()))
    return not prefixes or "" in prefixes or any(
        _scope_overlaps_module(prefix, module) for prefix in prefixes for module in modules
    )


@lru_cache(maxsize=256)
def _fnmatch_tokens(pattern: str) -> tuple[str, ...]:
    tokens: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if not tokens or tokens[-1] != "*":
                tokens.append("*")
            i += 1
            continue
        if ch == "[":
            j = i + 1
            if j < n and pattern[j] == "!":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j < n:
                tokens.append(pattern[i : j + 1])
                i = j + 1
                continue
        tokens.append(ch)
        i += 1
    return tuple(tokens)


def _fnmatch_matches_prefix(target: str, pattern: str) -> bool:
    """Return whether any path starting with ``target`` can match ``pattern``."""
    tokens = _fnmatch_tokens(pattern)
    states: set[int] = {0}
    for ch in target:
        next_states: set[int] = set()
        pending = list(states)
        while pending:
            idx = pending.pop()
            if idx >= len(tokens):
                continue
            tok = tokens[idx]
            if tok == "*":
                next_states.add(idx)
                if idx + 1 not in states:
                    states.add(idx + 1)
                    pending.append(idx + 1)
            elif tok == "?" or (len(tok) == 1 and tok == ch) or (
                len(tok) > 1 and fnmatch.fnmatchcase(ch, tok)
            ):
                next_states.add(idx + 1)
        if not next_states:
            return False
        states = next_states
    return True


def _scope_overlaps_module(prefix: str, module: str) -> bool:
    if module.startswith(prefix) or prefix.startswith(module + "/"):
        return True
    if not any(character in prefix for character in "*?["):
        return False
    return fnmatch.fnmatchcase(module, prefix) or _fnmatch_matches_prefix(
        module + "/", prefix
    )


@lru_cache(maxsize=1024)
def sql_pattern(table: str) -> re.Pattern[str]:
    return re.compile(
        _SQL_CLAUSE + r'(?:ONLY\s+)?(?:public\.)?["\x27]?'
        + re.escape(table)
        + r"\b",
        re.I,
    )


@lru_cache(maxsize=256)
def _forbidden_pattern(expression: str, literal: bool) -> re.Pattern[str]:
    return re.compile(re.escape(expression) if literal else expression)


def sql_spans(
    text: str,
    path: str,
    *,
    tree: ast.AST | None | object = _UNSET_AST,
) -> list[tuple[int, int, str]]:
    if path.endswith(".py"):
        parsed = parse_python_ast(text, path) if tree is _UNSET_AST else tree
        if not isinstance(parsed, ast.AST):
            return []
        return [
            (n.lineno, n.end_lineno, n.value)
            for n in ast.walk(parsed)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
    return [
        (i, i, line)
        for i, line in enumerate(text.splitlines(), 1)
        if not line.lstrip().startswith(("#", "//", "--"))
    ]


def check_configured(
    path: str,
    text: str,
    base_text: str | None,
    changed_lines: set[int] | None,
    config: GuardConfig,
    *,
    check_unregistered: bool = True,
    check_retired_edits: bool = True,
    tree: ast.AST | None | object = _UNSET_AST,
) -> list[Finding]:
    findings = []
    topology = config.topology
    prefix = config.rule_id_prefix
    lines = text.splitlines()
    parsed_tree = (
        parse_python_ast(text, path)
        if path.endswith(".py") and tree is _UNSET_AST
        else tree
    )

    @lru_cache(maxsize=1)
    def _get_spans() -> list[tuple[int, int, str]]:
        if parsed_tree is _UNSET_AST:
            return sql_spans(text, path)
        return sql_spans(text, path, tree=parsed_tree)

    @lru_cache(maxsize=1)
    def _get_base_spans() -> list[tuple[int, int, str]]:
        return sql_spans(base_text, path) if base_text else []

    if check_retired_edits:
        retired_module = owner_module(path, [
            m["path"] for m in topology.get("modules", []) if m.get("retired", False)
        ])
        rule_id = prefix + "service-boundaries"
        if retired_module is not None and not _line_exempts_rule(
            lines[0] if lines else "", rule_id, exempt_tag=config.exempt_tag
        ):
            findings.append(Finding(
                rule_id, path, 1,
                f"Retired module '{retired_module}' is delete-only.",
            ))

    exclusive_rules = [
        rule
        for rule in topology.get("exclusive_sql_owners", [])
        if path not in rule["owners"] and rule_in_scope(path, rule)
    ]
    if exclusive_rules:
        text_lower = _normalize_sql_search_text(text)
        for rule in exclusive_rules:
            table = rule["table"]
            if table.isascii() and table.lower() not in text_lower:
                continue
            rule_id = rule.get("rule_id", prefix + "single-source-of-truth")
            pattern = sql_pattern(table)
            for start, end, value in _get_spans():
                if (
                    pattern.search(value)
                    and _is_range_touched(changed_lines, start, end)
                    and not _line_exempts_rule(
                        lines[start - 1], rule_id, exempt_tag=config.exempt_tag
                    )
                ):
                    findings.append(
                        Finding(
                            rule_id,
                            path,
                            start,
                            rule.get(
                                "message",
                                f"SQL for '{table}' belongs exclusively to {rule['owners']}",
                            ),
                        )
                    )
    retired = topology.get("retired_tables", [])
    if isinstance(retired, dict):
        retired = [retired]
    for rule in retired:
        if not rule_in_scope(path, rule):
            continue
        rule_id = rule.get("rule_id", prefix + "data-modeling")
        touched_lines = [
            (number, line)
            for number, line in enumerate(lines, 1)
            if _is_range_touched(changed_lines, number, number)
            and not line.lstrip().startswith(("#", "//", "--"))
            and not _line_exempts_rule(line, rule_id, exempt_tag=config.exempt_tag)
        ]
        if not touched_lines:
            continue
        touched_blob = "\n".join(line for _, line in touched_lines)
        if not _SQL_CLAUSE_RE.search(touched_blob):
            continue
        touched_blob_lower = _normalize_sql_search_text(touched_blob)
        for table in rule["tables"]:
            if table.isascii() and table.lower() not in touched_blob_lower:
                continue
            pattern = sql_pattern(table)
            match_line = next(
                (number for number, line in touched_lines if pattern.search(line)), None
            )
            if match_line is None:
                continue
            current_count = sum(
                len(pattern.findall(value)) for _, _, value in _get_spans()
            )
            base_count = sum(
                len(pattern.findall(value)) for _, _, value in _get_base_spans()
            )
            if current_count >= base_count:
                findings.append(
                    Finding(
                        rule_id,
                        path,
                        match_line,
                        f"Retired table '{table}' is delete-only ({base_count} -> {current_count} SQL references).",
                    )
                )
    forbidden_rules = [
        rule
        for rule in topology.get("forbidden_patterns", [])
        if rule_in_scope(path, rule)
    ]
    if forbidden_rules:
        if changed_lines is None:
            candidate_lines = [
                (number, line)
                for number, line in enumerate(lines, 1)
                if not line.lstrip().startswith(("#", "//"))
            ]
        else:
            candidate_lines = [
                (number, lines[number - 1])
                for number in sorted(changed_lines)
                if 1 <= number <= len(lines)
                and not lines[number - 1].lstrip().startswith(("#", "//"))
            ]
        if candidate_lines:
            for rule in forbidden_rules:
                rule_id = rule.get("rule_id", prefix + "single-source-of-truth")
                expression = rule["literal_or_regex"]
                pattern = _forbidden_pattern(
                    expression, bool(rule.get("literal", False))
                )
                for number, line in candidate_lines:
                    if pattern.search(line) and not _line_exempts_rule(
                        line, rule_id, exempt_tag=config.exempt_tag
                    ):
                        findings.append(
                            Finding(
                                rule_id,
                                path,
                                number,
                                rule.get(
                                    "message",
                                    f"Forbidden dependency pattern: {expression}",
                                ),
                            )
                        )
    imports = (
        extract_imports(path, text, config.module_doc_roots)
        if parsed_tree is _UNSET_AST
        else extract_imports(path, text, config.module_doc_roots, tree=parsed_tree)
    )
    findings.extend(
        _check_module_imports(
            path,
            imports,
            lines,
            changed_lines,
            config,
            check_unregistered=check_unregistered,
        )
    )
    for rule in topology.get("forbidden_imports", []):
        if not rule_in_scope(path, rule):
            continue
        forbidden = rule["imports"]
        rule_id = rule.get("rule_id", prefix + "service-boundaries")
        reported_lines = set()
        for start, end, name in imports:
            number = _import_finding_line(
                start, end, lines, changed_lines, rule_id, config
            )
            if (
                number is not None
                and number not in reported_lines
                and any(_matches_import_prefix(name, p) for p in forbidden)
            ):
                reported_lines.add(number)
                findings.append(
                    Finding(
                        rule.get("rule_id", prefix + "service-boundaries"),
                        path,
                        number,
                        rule.get(
                            "message",
                            f"Forbidden import across module boundary: {name}",
                        ),
                    )
                )
    return sorted(
        dict.fromkeys(findings),
        key=lambda finding: (finding.line, finding.rule_id, finding.message),
    )


def _is_range_touched(changed: set[int] | None, start: int, end: int) -> bool:
    if changed is None:
        return True
    if start == end:
        return start in changed
    return bool(changed.intersection(range(start, end + 1)))


def check_module_imports(
    path: str,
    text: str,
    changed_lines: set[int] | None,
    config: GuardConfig,
    *,
    check_unregistered: bool = True,
    baseline_config: GuardConfig | None = None,
    baseline_changed_lines: set[int] | None = None,
) -> list[Finding]:
    """Check module permissions without rechecking unrelated configured rules."""
    return _check_module_imports(
        path,
        extract_imports(path, text, config.module_doc_roots),
        text.splitlines(),
        changed_lines,
        config,
        check_unregistered=check_unregistered,
        baseline_config=baseline_config,
        baseline_changed_lines=baseline_changed_lines,
        source_text=text,
    )


def _check_module_imports(
    path: str,
    imports: list[tuple[int, int, str]],
    lines: list[str],
    changed_lines: set[int] | None,
    config: GuardConfig,
    *,
    check_unregistered: bool = True,
    baseline_config: GuardConfig | None = None,
    baseline_changed_lines: set[int] | None = None,
    source_text: str | None = None,
) -> list[Finding]:
    topology = config.topology
    modules = {m["path"]: m for m in topology.get("modules", [])}
    paths = list(modules)
    source_path = owner_module(path, paths)
    rule_id = config.rule_id_prefix + "service-boundaries"
    excluded = is_excluded_topology_path(path)
    findings = []
    if source_path is None and not excluded:
        candidate = candidate_module_for_path(path, config.module_doc_roots)
        if (
            check_unregistered
            and bool(
                topology.get("enforce_module_dependencies") or topology.get("layers")
            )
            and candidate is not None
            and _is_range_touched(changed_lines, 1, max(1, len(lines)))
            and not _line_exempts_rule(
                lines[0] if lines else "", rule_id, exempt_tag=config.exempt_tag
            )
        ):
            findings.append(
                Finding(
                    rule_id,
                    path,
                    1,
                    f"Production source belongs to unregistered module '{candidate}'; "
                    "declare its module entry in .guard/config.json.",
                )
            )
    source = modules.get(source_path)
    if (source is None or excluded) and not any(m.get("retired", False) for m in modules.values()):
        return findings
    old_modules = (
        {m["path"]: m for m in baseline_config.topology.get("modules", [])}
        if baseline_config is not None
        else {}
    )
    old_paths = list(old_modules)
    old_source = owner_module(path, old_paths)
    old_targets = set()
    if baseline_config is not None and imports:
        # Compare current imports under both resolvers. The historical parser input
        # joins split lines, so reuse only when that changes at most a final newline.
        baseline_text = "\n".join(lines)
        same_parse = baseline_config.module_doc_roots == config.module_doc_roots and (
            source_text == baseline_text
            or (source_text == baseline_text + "\n" and not baseline_text.endswith("\\"))
        )
        old_imports = (
            imports if same_parse else extract_imports(path, baseline_text, baseline_config.module_doc_roots)
        )
        old_targets = {
            (
                start,
                end,
                resolve_target_module(
                    path, spec, old_paths, baseline_config.module_doc_roots
                ),
            )
            for start, end, spec in old_imports
        }
    for start, end, spec in imports:
        target_path = resolve_target_module(path, spec, paths, config.module_doc_roots)
        if target_path is None:
            continue
        target = modules[target_path]
        number = _import_finding_line(start, end, lines, changed_lines, rule_id, config)
        if number is None:
            continue
        old_edge = (
            baseline_config is not None
            and old_source == source_path
            and (start, end, target_path) in old_targets
        )
        if target.get("retired", False):
            # A matching old permission outcome only covers an unchanged import span.
            grandfathered = (
                old_edge
                and old_modules[target_path].get("retired", False)
                and not _is_range_touched(baseline_changed_lines, start, end)
            )
            if owner_module(path, [target_path]) is None and not grandfathered:
                findings.append(Finding(
                    rule_id, path, number, f"Import of retired module '{target_path}' is forbidden.",
                ))
            continue
        if source is None or excluded:
            continue
        violation = _module_import_violation(source, target, topology)
        if violation is None:
            continue
        if old_edge and _module_import_violation(
            old_modules[source_path], old_modules[target_path], baseline_config.topology
        ) is not None:
            continue
        if violation == "layer":
            message = (
                f"Layer '{source.get('layer')}' module '{source_path}' must not import "
                f"layer '{target.get('layer')}' module '{target_path}'."
            )
        else:
            message = (
                f"Module '{source_path}' imports undeclared dependency '{target_path}' "
                f"(allowed: {source.get('dependencies', [])})."
            )
        findings.append(Finding(rule_id, path, number, message))
    return findings


def _module_import_violation(
    source: dict[str, Any], target: dict[str, Any], topology: dict[str, Any]
) -> Literal["layer", "dependency"] | None:
    """Permission outcome for an owner edge, independent of diagnostic rendering."""
    layers = topology.get("layers", {})
    source_layer, target_layer = source.get("layer"), target.get("layer")
    if (
        layers
        and source_layer
        and target_layer
        and target_layer not in layers[source_layer]
    ):
        return "layer"
    if topology.get("enforce_module_dependencies") and target["path"] not in source.get(
        "dependencies", []
    ):
        return "dependency"
    return None


def _import_finding_line(
    start: int,
    end: int,
    lines: list[str],
    changed_lines: set[int] | None,
    rule_id: str,
    config: GuardConfig,
) -> int | None:
    """Apply one touched-span/exemption policy to all import boundary checks."""
    if not _is_range_touched(changed_lines, start, end):
        return None
    if any(
        _line_exempts_rule(lines[line - 1], rule_id, exempt_tag=config.exempt_tag)
        for line in {start, end}
    ):
        return None
    return end if changed_lines is not None and start not in changed_lines else start


def _matches_import_prefix(name: str, prefix: str) -> bool:
    if not prefix:
        return False
    base = prefix.rstrip("/.")
    return (
        (prefix.endswith(("/", ".")) and name.startswith(prefix))
        or name == base
        or (bool(base) and name.startswith((base + ".", base + "/")))
    )
