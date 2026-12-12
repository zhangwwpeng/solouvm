"""Operational helpers: validate, config view, schema, doctor and help (M1-M4)."""

from __future__ import annotations

import os
import platform
import posixpath
import re
import shlex
import shutil
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, is_dataclass, replace
from difflib import get_close_matches
from pathlib import Path
from typing import TYPE_CHECKING

from solouvm.backends import _TEMPLATE_FIELDS, combine_setup
from solouvm.backends.fake import FAKE, fake_sim_source
from solouvm.buildkey import strip_sv_comments
from solouvm.collect.cases import (
    CaseSource,
    _case_files,
    _load_file,
    other_simulator_case_names,
)
from solouvm.collect.pkg import PkgResolution, resolve_pkgs
from solouvm.config.load import expand_env, load_config
from solouvm.config.schema import _PKG_COMMIT
from solouvm.errors import ERROR_CODES, ConfigError, SolouvmError
from solouvm.gen.makefile import backend_for_version_probe, compile_probe_argv
from solouvm.gen.pkg import _PKG_ROOT_OPTION
from solouvm.gen.placeholders import BUILD_FIELDS, RUN_FIELDS, validate_options
from solouvm.gen.shell import sh_quote
from solouvm.model import validate_records
from solouvm.providers import LocalTransport, SshTransport
from solouvm.testplan import load_testplan
from solouvm.ui import _tag_prefix, is_json_mode, wrap_prefixed
from solouvm.uvmgen.pkgfiles import find_svh_inconsistencies

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.config.schema import Config
    from solouvm.providers.base import Provider

__all__ = [
    "HELP_TOPICS",
    "SCHEMAS",
    "DoctorCheck",
    "ValidationIssue",
    "ValidationReport",
    "format_doctor",
    "format_doctor_check",
    "format_doctor_summary",
    "format_placeholders",
    "format_show_config",
    "get_placeholders",
    "get_schema",
    "run_doctor",
    "show_config",
    "show_help",
    "validate_project",
]

_SV_DECL_RE = re.compile(
    r"^\s*(?:module|package)\s+(?:automatic\s+|static\s+)?([A-Za-z_][A-Za-z0-9_$]*)\b",
    re.MULTILINE,
)
_SV_MODULE_RE = re.compile(r"(?<![\w$])module\s+(?:(?:automatic|static)\s+)?([A-Za-z_][\w$]*)")
_SV_INSTANCE_RE = re.compile(
    r"(?<![\w$.:])([A-Za-z_][\w$]*)\s+(?:#\s*\((?:[^()]|\([^()]*\))*\)\s*)?"
    r"([A-Za-z_][\w$]*)\s*(?:\[[^\]]*\]\s*)*\("
)
_SVH_LOC_RE = re.compile(r"^(.+?):(\d+):\s*(.+)$")
_SVH_NOLINE_RE = re.compile(r"^(.+?):\s*(.+)$")


@dataclass(frozen=True)
class ValidationIssue:
    """Single error or warning reported by ``solouvm validate``."""

    file: str | None
    line: int | None
    severity: str
    message: str
    code: str | None = None
    req: str | None = None
    hint: str | None = None

    def format_line(self) -> str:
        """Format issue as ``file:line: severity: message``."""
        prefix = ""
        if self.file:
            prefix = f"{self.file}:{self.line}: " if self.line is not None else f"{self.file}: "
        base = f"{prefix}{self.severity}: {self.message}"
        if not self.hint:
            return base
        single = f"{base} ({self.hint})"
        if len(single) <= 100:
            return single
        lines = wrap_prefixed("", base)
        lines.extend(wrap_prefixed("  hint: ", self.hint))
        return "\n".join(lines)

    def to_dict(self) -> dict[str, object]:
        return {
            "file": self.file,
            "line": self.line,
            "severity": self.severity,
            "message": self.message,
            "code": self.code,
            "req": self.req,
            "hint": self.hint,
        }


@dataclass
class ValidationReport:
    """Aggregated validation results from ``validate_project``."""

    issues: list[ValidationIssue]

    @property
    def errors(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [issue for issue in self.issues if issue.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def format_text(self) -> str:
        lines = [issue.format_line() for issue in self.issues]
        if lines:
            lines.append("")
        n_err = len(self.errors)
        n_warn = len(self.warnings)
        err_word = "error" if n_err == 1 else "errors"
        warn_word = "warning" if n_warn == 1 else "warnings"
        lines.append(f"{n_err} {err_word}, {n_warn} {warn_word}")
        return "\n".join(lines)


def _rel_display(root: Path, raw_file: str | Path | None) -> str | None:
    if raw_file is None:
        return None
    path = Path(raw_file)
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return str(raw_file)


def _check_duplicate_sv_modules(
    root: Path, files: Sequence[str], issues: list[ValidationIssue]
) -> None:
    """Detect duplicate SV module or package declarations across collected files (F-08)."""
    defs: dict[str, list[str]] = defaultdict(list)
    for rel_path in files:
        if "$" in rel_path:
            continue
        candidate = Path(rel_path) if Path(rel_path).is_absolute() else root / rel_path
        if not candidate.is_file():
            continue
        text = candidate.read_text(encoding="utf-8", errors="replace")
        stripped = strip_sv_comments(text, blank_strings=True)
        for match in _SV_DECL_RE.finditer(stripped):
            name = match.group(1)
            if rel_path not in defs[name]:
                defs[name].append(rel_path)

    for name in sorted(defs):
        locations = defs[name]
        if len(locations) > 1:
            issues.append(
                ValidationIssue(
                    file=locations[1],
                    line=None,
                    severity="warning",
                    message=(
                        f"duplicate module/package '{name}' defined in multiple files: "
                        + ", ".join(locations)
                        + " (F-08)"
                    ),
                    req="F-08",
                )
            )


def _check_top_group(
    root: Path, top: str, resolved: PkgResolution, issues: list[ValidationIssue]
) -> None:
    files = [(item.path, item.group) for item in resolved.entries]
    files.extend((lib.path.path, lib.group) for lib in resolved.directives["libs"] if lib.path)
    sources = {
        (path, group): strip_sv_comments(
            path.read_text(encoding="utf-8", errors="replace"), blank_strings=True
        )
        for path, group in files
        if path.suffix.lower() in {".sv", ".svh", ".v", ".vh"}
    }
    modules = {
        name
        for (_, group), text in sources.items()
        if group == "rtl"
        for name in _SV_MODULE_RE.findall(text)
    }
    roots = {top, "$root"}
    roots.update(
        name
        for (_, group), text in sources.items()
        if group == "top"
        for module, name in _SV_INSTANCE_RE.findall(text)
        if module in modules
    )
    hierarchy = "|".join(re.escape(name) for name in sorted(roots))
    restricted = re.compile(
        rf"(?<![\w$\\])\bbind\b|(?<![\w$.\\])(?:{hierarchy})(?:\s*\[[^\]]*\])*\s*\."
    )
    for (path, group), text in sources.items():
        if group == "top":
            continue
        for match in restricted.finditer(text):
            issues.append(
                ValidationIssue(
                    file=_rel_display(root, path),
                    line=text.count("\n", 0, match.start()) + 1,
                    severity="error",
                    code="CFG_INVALID",
                    req="F-04a",
                    message=f"{match.group().strip()!r} requires the 'top' file group "
                    f"(found {group!r})",
                )
            )


def _collect_cases_resilient(
    config: Config, issues: list[ValidationIssue]
) -> tuple[list[CaseSource], bool]:
    """Collect cases across all files without aborting on the first broken case file.

    The second value is ``False`` when any case file failed to load (or no case
    file exists), i.e. the collected names are not the complete catalogue.
    """
    root = Path(config.root)
    try:
        case_files = _case_files(config)
    except ConfigError as exc:
        issues.append(
            ValidationIssue(
                file=_rel_display(root, exc.file),
                line=exc.line,
                severity="error",
                message=exc.message,
                code=exc.code,
                hint=exc.hint,
            )
        )
        return [], False

    seen_names: dict[str, tuple[str | None, int | None]] = {}
    collected: list[CaseSource] = []
    complete = True

    for path in case_files:
        rel_path = _rel_display(root, path) or str(path)
        try:
            items = _load_file(path, config)
        except SolouvmError as exc:
            complete = False
            issues.append(
                ValidationIssue(
                    file=_rel_display(root, exc.file) or rel_path,
                    line=exc.line,
                    severity="error",
                    message=exc.message,
                    code=exc.code,
                    hint=exc.hint,
                )
            )
            continue

        for cs in items:
            case = cs.case
            line = cs.line
            if case.name in seen_names:
                prev_file, prev_line = seen_names[case.name]
                where = f"{prev_file}:{prev_line}" if prev_line else str(prev_file)
                issues.append(
                    ValidationIssue(
                        file=rel_path,
                        line=line,
                        severity="error",
                        message=(
                            f"duplicate case name {case.name!r} (previously defined at {where})"
                        ),
                        code="CASE_INVALID",
                    )
                )
                continue
            seen_names[case.name] = (rel_path, line)

            if case.build not in config.builds:
                issues.append(
                    ValidationIssue(
                        file=rel_path,
                        line=line,
                        severity="error",
                        message=(
                            f"Case {case.name!r} references unknown build mode {case.build!r} "
                            f"(defined: {', '.join(sorted(config.builds))})"
                        ),
                        code="CASE_INVALID",
                    )
                )
            collected.append(cs)

    return collected, complete


def validate_project(
    root_or_conf: Path,
    *,
    cli: dict[str, object] | None = None,
    config: Config | None = None,
    warn_missing_packages: bool = False,
) -> ValidationReport:
    """Validate configuration, file lists, cases, records and SVH consistency (Z-10)."""
    issues: list[ValidationIssue] = []
    target = Path(root_or_conf).expanduser().absolute()
    base_root = target.parent if target.is_file() else target

    try:
        if config is None:
            config = load_config(target, cli=cli, materialize=False)
            config = config.for_simulator(config.default_simulator)
    except SolouvmError as exc:
        issues.append(
            ValidationIssue(
                file=_rel_display(base_root, exc.file),
                line=exc.line,
                severity="error",
                message=exc.message,
                code=exc.code,
                hint=exc.hint,
            )
        )
        return ValidationReport(issues=issues)

    root = Path(config.root)
    try:
        resolved = resolve_pkgs(config)
    except ConfigError as exc:
        warn = warn_missing_packages and exc.code == "FILES_MISSING" and exc.hint is not None
        issues.append(
            ValidationIssue(
                file=_rel_display(root, exc.file),
                line=exc.line,
                severity="warning" if warn else "error",
                message=exc.message,
                code=exc.code,
                hint=exc.hint,
            )
        )
    else:
        _check_top_group(root, config.top, resolved, issues)
        _check_duplicate_sv_modules(
            root,
            [
                str(item.path.relative_to(root.resolve()))
                if not item.pkg.external
                else str(item.path)
                for item in resolved.entries
            ],
            issues,
        )

    return _validate_project_cases(config, issues)


def _validate_testplan(
    config: Config,
    sources: Sequence[CaseSource],
    complete: bool,
    issues: list[ValidationIssue],
) -> None:
    """Report dangling testplan references (K-10); a missing testplan.py is fine.

    Case names are checked against every simulator instance: the testplan is
    project-level, so a case exported only by another instance is not dangling.
    When a case file failed to load its names are unknown, and the dangling
    check is skipped to avoid masking the original load error.
    """
    root = Path(config.root)
    try:
        testplan = load_testplan(root)
    except SolouvmError as exc:
        issues.append(
            ValidationIssue(
                file=_rel_display(root, exc.file),
                line=exc.line,
                severity="error",
                message=exc.message,
                code=exc.code,
                hint=exc.hint,
            )
        )
        return
    if testplan is None:
        return
    by_name = {cs.case.name: cs for cs in sources}
    if complete:
        unknown = testplan.unknown_tests(by_name)
        if unknown:
            others, others_complete = other_simulator_case_names(config)
            unknown = [(point, test) for point, test in unknown if test not in others]
            if not others_complete:
                unknown = []
        for point, test in unknown:
            matches = get_close_matches(test, list(by_name), n=1)
            issues.append(
                ValidationIssue(
                    file=_rel_display(root, testplan.path),
                    line=point.line,
                    severity="error",
                    message=f"testpoint {point.name!r} references unknown case {test!r}",
                    code="CFG_INVALID",
                    hint=f"did you mean {matches[0]!r}?" if matches else None,
                )
            )
    for case, feature in testplan.undeclared_features(source.case for source in sources):
        cs = by_name[case.name]
        matches = get_close_matches(feature, list(testplan.names), n=1)
        issues.append(
            ValidationIssue(
                file=_rel_display(root, cs.file),
                line=cs.line,
                severity="error",
                message=(
                    f"case {case.name!r} declares feature {feature!r} "
                    "that is not declared in testplan.py"
                ),
                code="CFG_INVALID",
                hint=f"did you mean {matches[0]!r}?" if matches else None,
            )
        )


def _validate_project_cases(config: Config, issues: list[ValidationIssue]) -> ValidationReport:
    root = Path(config.root)
    sources, complete = _collect_cases_resilient(config, issues)
    _validate_testplan(config, sources, complete, issues)
    for cs in sources:
        rel = _rel_display(root, cs.file)
        case = cs.case
        try:
            validate_options(case.opts, RUN_FIELDS, where=f"case {case.name!r}.opts")
        except ConfigError as exc:
            issues.append(
                ValidationIssue(
                    file=rel,
                    line=cs.line,
                    severity="error",
                    message=exc.message,
                    code=exc.code,
                    hint=exc.hint,
                )
            )

        try:
            validate_records(case)
        except SolouvmError as exc:
            issues.append(
                ValidationIssue(
                    file=rel,
                    line=cs.line,
                    severity="error",
                    message=exc.message,
                    code=exc.code,
                    hint=exc.hint,
                )
            )

        if case.stage in ("ready", "signoff"):
            missing: list[str] = []
            if not str(case.intent).strip():
                missing.append("intent")
            if not str(case.method).strip():
                missing.append("method")
            if not case.spec_refs:
                missing.append("spec_refs")
            if not case.expect:
                missing.append("expect")
            if missing:
                issues.append(
                    ValidationIssue(
                        file=rel,
                        line=cs.line,
                        severity="error",
                        message=(
                            f"Case {case.name!r} is stage {case.stage!r} but missing "
                            + ", ".join(repr(m) for m in missing)
                            + " (AI-02)"
                        ),
                        code="CASE_INVALID",
                        req="AI-02",
                    )
                )
            if case.expect_fail is True:
                issues.append(
                    ValidationIssue(
                        file=rel,
                        line=cs.line,
                        severity="warning",
                        message=(
                            f"Case {case.name!r} uses expect_fail=True; name the expected error "
                            "(J-20)"
                        ),
                        req="J-20",
                    )
                )

    for msg in find_svh_inconsistencies(root):
        m_loc = _SVH_LOC_RE.match(msg)
        if m_loc:
            issues.append(
                ValidationIssue(
                    file=m_loc.group(1),
                    line=int(m_loc.group(2)),
                    severity="error",
                    message=f"{m_loc.group(3)} (U-11)",
                    code="CASE_INVALID",
                    req="U-11",
                )
            )
            continue
        m_nol = _SVH_NOLINE_RE.match(msg)
        if m_nol:
            issues.append(
                ValidationIssue(
                    file=m_nol.group(1),
                    line=None,
                    severity="error",
                    message=f"{m_nol.group(2)} (U-11)",
                    code="CASE_INVALID",
                    req="U-11",
                )
            )
        else:
            issues.append(
                ValidationIssue(
                    file=None,
                    line=None,
                    severity="error",
                    message=f"{msg} (U-11)",
                    code="CASE_INVALID",
                    req="U-11",
                )
            )

    return ValidationReport(issues=issues)


# ---------------------------------------------------------------- config (C-08)


def _serialize_config_value(value: object) -> object:
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            name: _serialize_config_value(getattr(value, name))
            for name in value.__dataclass_fields__
        }
    if isinstance(value, tuple):
        return [_serialize_config_value(v) for v in value]
    if isinstance(value, list):
        return [_serialize_config_value(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _serialize_config_value(v) for k, v in value.items()}
    if callable(value) and is_json_mode():
        name = getattr(value, "__name__", type(value).__name__)
        return f"<function {name}>"
    return value


def _flatten_config(obj: object, prefix: str = "") -> list[tuple[str, object]]:
    """Flatten config dataclasses/dicts to ``(dot_key, serialized_value)`` pairs."""
    if is_dataclass(obj) and not isinstance(obj, type):
        raw_dict = {f.name: getattr(obj, f.name) for f in obj.__dataclass_fields__.values()}
    elif isinstance(obj, dict):
        raw_dict = obj
    else:
        return [(prefix, _serialize_config_value(obj))]

    if not raw_dict and prefix:
        return [(prefix, {})]

    out: list[tuple[str, object]] = []
    for k, v in raw_dict.items():
        if prefix == "" and (
            k
            in (
                "root",
                "sources",
                "provider_override",
                "_sim_settings",
                "_pkg_uses",
                "implicit_project",
                "packages",
            )
            or (k == "pkgs" and v is None)
        ):
            continue
        sub_key = f"{prefix}.{k}" if prefix else str(k)
        if (is_dataclass(v) and not isinstance(v, type)) or (isinstance(v, dict) and v):
            out.extend(_flatten_config(v, sub_key))
        else:
            out.append((sub_key, _serialize_config_value(v)))
    return out


def _lookup_source(sources: dict[str, str], dot_key: str) -> str:
    if dot_key in sources:
        return sources[dot_key]
    cur = dot_key
    while "." in cur:
        cur = cur.rsplit(".", 1)[0]
        if cur in sources:
            return sources[cur]
    return "default"


def show_config(config: Config, key: str | None = None) -> list[dict[str, object]]:
    """Return flattened config entries with their resolved ``source`` (C-08)."""
    entries: list[dict[str, object]] = []
    for dot_key, val in _flatten_config(config):
        entries.append(
            {
                "key": dot_key,
                "value": val,
                "source": _lookup_source(config.sources, dot_key),
            }
        )
    if config.pkgs is not None:
        entries.append(
            {
                "key": "use",
                "value": _serialize_config_value(config.pkg_use),
                "source": config.sources.get(
                    f"simulators.{config.active_simulator}.use",
                    _lookup_source(config.sources, "use"),
                ),
            }
        )

    if key is None:
        return entries

    matched = [
        item for item in entries if item["key"] == key or str(item["key"]).startswith(f"{key}.")
    ]
    if not matched:
        all_keys = [str(item["key"]) for item in entries]
        close = get_close_matches(key, all_keys, n=1)
        hint = f"did you mean {close[0]!r}?" if close else None
        raise ConfigError(f"unknown config key {key!r}", code="CFG_UNKNOWN_KEY", hint=hint)
    return matched


def format_show_config(entries: Sequence[dict[str, object]]) -> str:
    """Format config entries into a readable aligned text block."""
    if not entries:
        return "(no config entries)"
    key_w = max(len(str(e["key"])) for e in entries)
    labels = [f"[{e['source']}]" for e in entries]
    src_w = max(len(lbl) for lbl in labels)
    lines: list[str] = []
    for e, lbl in zip(entries, labels, strict=True):
        prefix = f"{e['key']!s:<{key_w}}  {lbl:<{src_w}}  "
        lines.extend(wrap_prefixed(prefix, repr(e["value"])))
    return "\n".join(lines)


def get_placeholders() -> dict[str, dict[str, list[str]]]:
    """Return the supported placeholder syntax by category and config field."""
    build = [f"{{{name}}}" for name in sorted(BUILD_FIELDS)]
    run = [f"{{{name}}}" for name in sorted(RUN_FIELDS)]
    package_token = re.search(r"\\\{(\w+)\\\}", _PKG_ROOT_OPTION.pattern)
    commit_token = re.search(r"\\\{(\w+):", _PKG_COMMIT.pattern)
    assert package_token is not None and commit_token is not None
    package = [f"{{{package_token[1]}}}"]
    commit = [f"{{{commit_token[1]}:NAME}}"]
    return {
        "command_templates": {
            f"overrides.{key}": [f"{{{name}}}" for name in sorted(fields)]
            for key, fields in _TEMPLATE_FIELDS.items()
        },
        "option_lists": {"compile_opts": build, "run_opts": run, "run.opts": run, "case.opts": run},
        "package_options": {"OPTIONS": package, "inline options": package},
        "special": dict.fromkeys(("defines", "run.opts", "checks"), commit),
    }


def format_placeholders(groups: Mapping[str, Mapping[str, Sequence[str]]]) -> str:
    """Render the same placeholder matrix used by machine-readable output."""
    headings = {
        "command_templates": "Command templates",
        "option_lists": "Option lists",
        "package_options": "Package options",
        "special": "Special placeholders",
    }
    sections = []
    for group, fields in groups.items():
        lines = [headings[group]]
        for field, values in fields.items():
            lines.extend(wrap_prefixed(f"  {field} → ", " ".join(values)))
        sections.append("\n".join(lines))
    sections.append(
        "\n".join(
            [
                "{{ and }} escape braces only in option lists. ${VAR} is preserved.",
                "Unknown placeholders in command templates and option lists are errors.",
                "Package options preserve other brace expressions. Custom names are unsupported.",
                "For the package commit placeholder, use an active package name.",
                "The value is its 12-character Git HEAD or absent when no clone is available.",
            ]
        )
    )
    return "\n\n".join(sections)


# ---------------------------------------------------------------- schema (Z-11)

_SCHEMA_DESCRIPTIONS: dict[str, str] = {
    "config": "Merged project configuration (solouvm.conf.py / solouvm.local.py)",
    "case": "Test case and Suite definitions (case.py / cases/*.py)",
    "records": "Case note records (Bug, Todo, Log, Note, Triage)",
    "plan": "Generated regression plan (.solouvm/runs/<run_id>/plan.json)",
    "results": "Judged run results (.solouvm/runs/<run_id>/results.json)",
    "facts": "B-side execution facts file (job.facts)",
    "packet": "Triage context packet and tasks.json structure",
    "output": "CLI --json response and error envelope (formats.md §8)",
}

SCHEMAS: dict[str, dict[str, object]] = {
    "config": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.config",
        "type": "object",
        "required": ["simulators", "top"],
        "properties": {
            "project": {"type": ["string", "null"]},
            "default_simulator": {"type": "string"},
            "simulators": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "required": ["name"],
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
                        "builtin": {
                            "enum": ["vcs", "xrun", "questa", "xezim", "verilator", "fake"]
                        },
                        "overrides": {"type": "object"},
                        "setup": {"type": "string"},
                        "provider": {"type": "string"},
                        "top": {"type": "string", "minLength": 1},
                        "defines": {"type": "array", "items": {"type": "string"}},
                        "incdirs": {"type": "array", "items": {"type": "string"}},
                        "builds": {"type": "object"},
                        "run": {"type": "object"},
                        "checks": {"type": "object"},
                        "use": {"type": "array"},
                    },
                },
            },
            "top": {"type": "string"},
            "uvm_test": {"type": ["string", "null"]},
            "incdirs": {"type": "array", "items": {"type": "string"}},
            "defines": {"type": "array", "items": {"type": "string"}},
            "builds": {"type": "object"},
            "regress": {"type": "object"},
            "run": {"type": "object"},
            "checks": {"type": "object"},
            "job": {"type": "object"},
            "providers": {"type": "object"},
            "provider": {"type": "string"},
            "check": {"type": "object"},
            "case_dirs": {"type": "array", "items": {"type": "string"}},
            "system_doc": {"type": "array", "items": {"type": "string"}},
            "triage": {"type": "object"},
            "doc": {"type": "object"},
            "history": {"type": "object"},
            "limits": {"type": "object"},
            "plugins": {"type": "array", "items": {"type": "string"}},
            "packages": False,
            "rootdirs": False,
            "filelist_dirs": False,
            "pkgs": {"type": "object"},
            "use": {"type": "array"},
            "uvm": {"type": "object"},
        },
    },
    "case": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.case",
        "type": "object",
        "required": ["name"],
        "properties": {
            "name": {"type": "string", "pattern": "^(?!.*__)[A-Za-z0-9_.-]+$"},
            "uvm_test": {"type": ["string", "null"]},
            "params": {"type": "object"},
            "opts": {"type": "array", "items": {"type": "string"}},
            "env": {"type": "object"},
            "build": {"type": "string"},
            "seeds": {"type": ["string", "array", "null"]},
            "timeout": {"type": ["string", "null"]},
            "hang": {"type": ["string", "null"]},
            "retry": {"type": ["integer", "null"], "minimum": 0},
            "checks": {"type": "object"},
            "expect_fail": {"type": ["boolean", "string"]},
            "tags": {"type": "array", "items": {"type": "string"}},
            "owner": {"type": ["string", "null"]},
            "stage": {"enum": ["planned", "wip", "ready", "signoff", "deprecated"]},
            "intent": {"type": "string"},
            "method": {"type": "string"},
            "spec_refs": {"type": "array", "items": {"type": "string"}},
            "features": {"type": "array", "items": {"type": "string"}},
            "expect": {"type": "array", "items": {"type": "object"}},
            "doc": {"type": "string"},
            "notes": {"type": "array"},
        },
    },
    "records": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.records",
        "oneOf": [
            {
                "title": "Bug",
                "type": "object",
                "required": ["id", "title", "status"],
                "properties": {
                    "id": {"type": "integer", "minimum": 1},
                    "title": {"type": "string"},
                    "status": {
                        "enum": ["open", "fixed", "verified", "wontfix", "invalid", "duplicate"]
                    },
                    "found": {"type": ["string", "null"], "format": "date"},
                    "fixed": {"type": ["string", "null"], "format": "date"},
                    "verified": {"type": ["string", "null"], "format": "date"},
                    "seed": {"type": ["integer", "null"]},
                    "signature": {"type": ["string", "null"]},
                    "run": {"type": ["string", "null"]},
                    "job": {"type": ["string", "null"]},
                    "reporter": {"type": ["string", "null"]},
                    "owner": {"type": ["string", "null"]},
                    "link": {"type": ["string", "null"]},
                    "body": {"type": "string"},
                    "author": {"type": ["string", "null"]},
                    "at": {"type": ["string", "null"]},
                },
            },
            {
                "title": "Todo",
                "type": "object",
                "required": ["title"],
                "properties": {
                    "id": {"type": ["integer", "null"]},
                    "title": {"type": "string"},
                    "owner": {"type": ["string", "null"]},
                    "due": {"type": ["string", "null"], "format": "date"},
                    "done": {"type": "boolean"},
                    "author": {"type": ["string", "null"]},
                    "at": {"type": ["string", "null"]},
                },
            },
            {
                "title": "Log",
                "type": "object",
                "required": ["date", "text"],
                "properties": {
                    "date": {"type": "string", "format": "date"},
                    "text": {"type": "string"},
                    "author": {"type": ["string", "null"]},
                    "at": {"type": ["string", "null"]},
                },
            },
            {
                "title": "Note",
                "type": "object",
                "required": ["text"],
                "properties": {
                    "text": {"type": "string"},
                    "date": {"type": ["string", "null"], "format": "date"},
                    "author": {"type": ["string", "null"]},
                    "at": {"type": ["string", "null"]},
                },
            },
            {
                "title": "Triage",
                "type": "object",
                "required": [
                    "task",
                    "verdict",
                    "confidence",
                    "summary",
                    "evidence",
                    "judged_status",
                ],
                "properties": {
                    "task": {"type": "string"},
                    "verdict": {
                        "enum": [
                            "real_pass",
                            "false_pass",
                            "design_bug",
                            "tb_bug",
                            "spec_unclear",
                            "env_issue",
                            "unknown",
                        ]
                    },
                    "confidence": {"enum": ["high", "medium", "low"]},
                    "summary": {"type": "string", "maxLength": 200},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                    "judged_status": {"type": "object"},
                    "doc": {"type": ["string", "null"]},
                    "bugs": {"type": "array", "items": {"type": "string"}},
                    "review": {"type": ["object", "null"]},
                    "author": {"type": ["string", "null"]},
                    "at": {"type": ["string", "null"]},
                },
            },
        ],
    },
    "plan": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.plan",
        "type": "object",
        "required": ["schema", "run_id", "created_at", "provider", "selection", "builds", "jobs"],
        "if": {"properties": {"schema": {"const": 2}}},
        "then": {"required": ["simulator", "sim_builtin"]},
        "properties": {
            "schema": {"type": "integer", "enum": [1, 2]},
            "run_id": {"type": "string"},
            "created_at": {"type": "string", "format": "date-time"},
            "parent_run": {"type": ["string", "null"]},
            "provider": {"type": "string"},
            "simulator": {"type": "string", "pattern": "^[a-z][a-z0-9_-]{0,63}$"},
            "sim_builtin": {"type": ["string", "null"]},
            "packages": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
            "selection": {"type": "object"},
            "builds": {"type": "object"},
            "jobs": {"type": "array", "items": {"type": "object"}},
        },
    },
    "results": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.results",
        "type": "object",
        "required": [
            "schema",
            "run_id",
            "judged_at",
            "partial",
            "summary",
            "jobs",
            "signatures",
            "waivers",
            "hints",
        ],
        "properties": {
            "schema": {"type": "integer", "const": 1},
            "run_id": {"type": "string"},
            "judged_at": {"type": "string", "format": "date-time"},
            "simulator": {"type": "string"},
            "partial": {"type": "boolean"},
            "summary": {"type": "object"},
            "jobs": {"type": "array", "items": {"type": "object"}},
            "signatures": {"type": "array", "items": {"type": "object"}},
            "waivers": {"type": "object"},
            "hints": {"type": "array", "items": {"type": "string"}},
        },
    },
    "facts": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.job_facts",
        "type": "object",
        "required": [
            "schema",
            "generator",
            "kind",
            "run_id",
            "job_id",
            "try",
            "host",
            "pid",
            "timeout_impl",
            "started_at",
            "state",
        ],
        "properties": {
            "schema": {"type": "integer", "const": 1},
            "generator": {"type": "string"},
            "kind": {"enum": ["build", "job"]},
            "run_id": {"type": "string"},
            "job_id": {"type": "string"},
            "try": {"type": "integer", "minimum": 1},
            "host": {"type": "string"},
            "pid": {"type": "integer"},
            "timeout_impl": {"enum": ["timeout", "gtimeout", "builtin"]},
            "started_at": {"type": "string", "format": "date-time"},
            "state": {"enum": ["running", "done", "interrupted"]},
            "rc": {"type": ["integer", "null"]},
            "signal": {"type": ["string", "null"]},
            "timed_out": {"type": "boolean"},
            "hung": {"type": "boolean"},
            "finished_at": {"type": ["string", "null"], "format": "date-time"},
            "duration_s": {"type": ["number", "null"]},
        },
    },
    "packet": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.triage_tasks",
        "type": "object",
        "required": ["schema", "run_id", "policy", "tasks"],
        "properties": {
            "schema": {"type": "integer", "const": 1},
            "run_id": {"type": "string"},
            "policy": {"type": "object"},
            "tasks": {"type": "array", "items": {"type": "object"}},
        },
    },
    "output": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "solouvm.cli_json_envelope",
        "type": "object",
        "required": ["schema", "command", "ok"],
        "properties": {
            "schema": {"type": "integer", "const": 1},
            "command": {"type": "string"},
            "ok": {"type": "boolean"},
            "data": {},
            "truncated": {"type": ["object", "null"]},
            "next": {"type": "array", "items": {"type": "string"}},
            "error": {
                "type": "object",
                "required": ["code", "message", "file", "line", "hint"],
                "properties": {
                    "code": {"enum": sorted(ERROR_CODES)},
                    "message": {"type": "string"},
                    "file": {"type": ["string", "null"]},
                    "line": {"type": ["integer", "null"]},
                    "hint": {"type": ["string", "null"]},
                },
            },
        },
    },
}


def get_schema(name: str | None = None) -> dict[str, object]:
    """Return available schema names or the JSON Schema dict for ``name`` (Z-11)."""
    if name is None:
        return {
            "available": sorted(SCHEMAS),
            "descriptions": dict(sorted(_SCHEMA_DESCRIPTIONS.items())),
        }
    if name not in SCHEMAS:
        raise ConfigError(
            f"unknown schema {name!r}",
            code="CFG_INVALID",
            hint=f"available schemas: {', '.join(sorted(SCHEMAS))}",
        )
    return copy_schema(SCHEMAS[name])


def copy_schema(data: dict[str, object]) -> dict[str, object]:
    import copy

    return copy.deepcopy(data)


# ---------------------------------------------------------------- doctor (Z-02)


@dataclass(frozen=True)
class DoctorCheck:
    """Single environment readiness check result reported by ``solouvm doctor``."""

    name: str
    location: str
    ok: bool
    detail: str
    hint: str | None = None
    required: bool = True
    layer: str = ""
    summary_value: str | None = None

    def to_dict(self, *, with_layer: bool = False) -> dict[str, object]:
        data = {
            "name": self.name,
            "location": self.location,
            "ok": self.ok,
            "detail": self.detail,
            "hint": self.hint,
            "required": self.required,
        }
        if with_layer:
            data["layer"] = self.layer or ("control_host" if self.location == "A" else "exec_host")
        return data


def _doctor_python() -> DoctorCheck:
    ok = sys.version_info >= (3, 10)
    return DoctorCheck(
        "python",
        "A",
        ok,
        f"Python {platform.python_version()}",
        hint=None if ok else "install Python >= 3.10",
        layer="control_host",
    )


def _doctor_make() -> DoctorCheck:
    path = shutil.which("make")
    return DoctorCheck(
        "make",
        "A",
        path is not None,
        path or "not found in PATH",
        hint=None if path else "install GNU Make on A",
        layer="control_host",
    )


def doctor_config_failure(error: Exception, *, check_make: bool) -> list[DoctorCheck]:
    checks = [
        _doctor_python(),
        DoctorCheck(
            "config",
            "A",
            False,
            str(error),
            hint=getattr(error, "hint", None) or "run 'solouvm validate' for details",
            layer="control_host",
        ),
    ]
    if check_make:
        checks.append(_doctor_make())
    return checks


def _doctor_argv(
    provider: Provider, argv: list[str], *, cwd: str = ".", timeout: float | None = None
) -> tuple[int, str, str]:
    capture = getattr(provider.transport, "exec_capture", None)
    options = {} if timeout is None else {"timeout": timeout}
    if callable(capture):
        rc, out, err = capture(argv, cwd=cwd, check=False, **options)
        return int(rc), str(out).strip(), str(err).strip()
    rc, out = provider.transport.exec_output(argv, cwd=cwd, check=False, **options)
    return int(rc), str(out).strip(), ""


_PROBE_PREFIX = ".solouvm-doctor-"
_PROBE_GC = r"""
now=$(date +%s) || exit 1
for dir in .solouvm-doctor-*; do
    [[ -d "$dir" && ! -L "$dir" && -O "$dir" ]] || continue
    key=${dir#.solouvm-doctor-}
    [[ "$key" =~ ^[a-f0-9]{32}$ ]] || continue
    marker="$dir/.owner"
    [[ -f "$marker" && ! -L "$marker" && -O "$marker" ]] || continue
    read -r owner expires < "$marker" || continue
    [[ "$owner" == "$key" && "$expires" =~ ^[0-9]{1,12}$ ]] || continue
    (( 10#$expires <= now )) || continue
    rm -rf -- "$dir" && printf '%s\n' "$dir"
done
"""

_PROBE_SUBMIT = r"""
root=$1 receipt=$2
shift 2
cd -- "$root" || exit 125
dir="$PWD/.solouvm-doctor-$receipt"
owned_receipt() {
    [[ -d "$dir" && ! -L "$dir" && -O "$dir" ]] || return 1
    marker="$dir/.owner"
    [[ -f "$marker" && ! -L "$marker" && -O "$marker" ]] || return 1
    read -r owner expires < "$marker" && [[ "$owner" == "$receipt" ]]
}
trap 'if owned_receipt; then rm -rf -- "$dir"; fi' EXIT
trap 'exit 124' HUP INT TERM
"$@"
rc=$?
if owned_receipt && [[ -f "$dir/result" && ! -L "$dir/result" ]]; then
    cat -- "$dir/result"
elif [[ "$rc" == 0 ]]; then
    printf 'LSF probe result missing from shared workdir\n' >&2
    rc=125
fi
exit "$rc"
"""

_PROBE_RUN = r"""
umask 077
root=$1 key=$2 seconds=$3 lease=$4 command=$5 fake=$6 receipt=$7
cd -- "$root" || exit 125
root=$(pwd -P) || exit 125
dir="$root/.solouvm-doctor-$key"
mkdir -- "$dir" || exit 125
cd -- "$dir" || exit 125
worker= watchdog=
result_dir=
cleanup() {
    if [[ -n "$watchdog" ]]; then kill -KILL -- "-$watchdog" 2>/dev/null || true; fi
    if [[ -n "$worker" ]]; then kill -KILL -- "-$worker" 2>/dev/null || true; fi
    if [[ -d "$dir" && ! -L "$dir" && -O "$dir" && "$dir" -ef . ]]; then
        if ! { cd -- "$root" 2>/dev/null || cd /; } || ! rm -rf -- "$dir"; then
            printf 'SOLOUVM_PROBE_CLEANUP_FAILED %s\n' "$dir" >&2
            if [[ -n "$result_dir" && -f "$result_dir/result" && ! -L "$result_dir/result" ]]; then
                printf 'SOLOUVM_PROBE_CLEANUP_FAILED %s\n' "$dir" >> "$result_dir/result"
            fi
        fi
    fi
}
trap cleanup EXIT
trap 'printf "SOLOUVM_PROBE_TIMEOUT\n" >&2; exit 124' HUP INT TERM
now=$(date +%s) || exit 125
printf '%s %s\n' "$key" "$((now + lease))" > "$dir/.owner" || exit 125
export SOLOUVM_ROOT="$dir" SOLOUVM_OUTDIR="$dir"
host=$(hostname) || exit 125
printf 'module solouvm_probe; initial $finish; endmodule\n' > probe.sv || exit 125
printf 'probe.sv\n' > filelist.f || exit 125
cp filelist.f filelist.rtl.f && : > filelist.tb.f && : > filelist.top.f || exit 125
if [[ -n "$fake" ]]; then
    mkdir -p .solouvm/gen/bin &&
        printf '%s\n' "$fake" > .solouvm/gen/bin/fake_sim.sh || exit 125
fi
set -m
bash -c "$command" > compile.log 2>&1 &
worker=$!
parent=$$
(sleep "$seconds"; kill -TERM "$parent" 2>/dev/null) &
watchdog=$!
wait "$worker"
rc=$?
write_result() {
    printf 'SOLOUVM_PROBE_HOST %s\nSOLOUVM_PROBE_OUTPUT\n' "$host"
    cat compile.log
    printf '\nSOLOUVM_PROBE_EXIT %s\n' "$rc"
}
if [[ -n "$receipt" ]]; then
    receipt_path="$root/.solouvm-doctor-$receipt"
    mkdir -- "$receipt_path" || exit 125
    result_dir="$receipt_path"
    now=$(date +%s) || exit 125
    printf '%s %s\n' "$receipt" "$((now + lease))" > "$result_dir/.owner" || exit 125
    write_result > "$result_dir/result" || exit 125
else
    write_result
fi
exit "$rc"
"""


def _cancel_doctor_job(provider: Provider, job_name: str, output: str, timeout: float) -> str:
    ids = list(dict.fromkeys(re.findall(r"Job <(\d+)>", output)))
    if not ids:
        try:
            _, out, _ = _doctor_argv(
                provider,
                ["bjobs", "-noheader", "-o", "jobid", "-J", job_name],
                timeout=timeout,
            )
            ids = [line.strip() for line in out.splitlines() if line.strip().isdecimal()]
        except Exception:
            ids = []
    try:
        target = ids or ["-J", job_name]
        rc, _, _ = _doctor_argv(provider, ["bkill", *target], timeout=timeout)
        status = "cancellation requested" if rc == 0 else f"bkill exited {rc}"
    except Exception as exc:
        status = f"cancellation failed: {exc}"
    return f"LSF job ID {', '.join(ids) if ids else 'unavailable'} ({job_name}), {status}"


def _run_compile_probe(
    config: Config, provider: Provider, workdir: str, setup: str, timeout: float
) -> DoctorCheck:
    backend = _backend_for(config)
    key = uuid.uuid4().hex
    probe_dir = posixpath.join(workdir, _PROBE_PREFIX + key)
    submit = getattr(provider.launcher, "submit_argv", None)
    kind = config.providers[provider.name].launcher.kind
    if not callable(submit) and kind not in {"make", "local"}:
        return DoctorCheck(
            "compile_probe",
            "B",
            False,
            f"no compile probe submission support for {kind!r}",
            layer="compile_probe",
        )
    job_name = f"solouvm_doctor_{key}"
    receipt = uuid.uuid4().hex if callable(submit) else ""
    started = time.monotonic()
    submitted = False
    try:
        command = shlex.join(compile_probe_argv(config, backend, probe_dir))
        if setup:
            command = f"{setup} && {command}"
        argv = [
            "bash",
            "-c",
            _PROBE_RUN,
            "solouvm-doctor",
            workdir,
            key,
            str(timeout),
            str(int(timeout) + 120),
            command,
            fake_sim_source() if backend.family == "fake" else "",
            receipt,
        ]
        if callable(submit):
            argv = [
                "bash",
                "-c",
                _PROBE_SUBMIT,
                "solouvm-submit",
                workdir,
                receipt,
                *submit(job_name, shlex.join(argv)),
            ]
            submitted = True
        rc, out, err = _doctor_argv(provider, argv, timeout=timeout)
    except Exception as exc:
        cancel = ""
        if submitted:
            partial = []
            for stream in ("stdout", "stderr"):
                text = getattr(exc.__cause__, stream, None)
                if isinstance(text, bytes):
                    text = text.decode("utf-8", errors="replace")
                if text:
                    partial.append(text)
            result = _cancel_doctor_job(provider, job_name, "\n".join(partial), min(timeout, 5))
            cancel = f"; {result}"
        return DoctorCheck(
            "compile_probe",
            "B",
            False,
            f"{exc}{cancel}",
            hint="doctor will reclaim expired probe directories on a later check",
            layer="compile_probe",
        )
    text = "\n".join(part for part in (out, err) if part)
    hostname = re.search(r"^SOLOUVM_PROBE_HOST (.+)$", text, re.M)
    completion = re.search(r"^SOLOUVM_PROBE_EXIT (\d+)$", text, re.M)
    compiler_output = text.partition("SOLOUVM_PROBE_OUTPUT\n")[2].partition(
        "\nSOLOUVM_PROBE_EXIT "
    )[0]
    host = f" on {hostname[1]}" if hostname else ""
    if rc == 124 or "SOLOUVM_PROBE_TIMEOUT" in text:
        return DoctorCheck(
            "compile_probe",
            "B",
            False,
            f"compile probe timed out or was interrupted{host}",
            hint="doctor will reclaim expired probe directories on a later check",
            layer="compile_probe",
        )
    if submitted and rc != 0 and not hostname and not re.search(r"Job <\d+>", text):
        return DoctorCheck(
            "lsf_submission",
            "B",
            False,
            text[:1500] or f"bsub failed (rc={rc})",
            hint="check queue submission permissions and launcher options",
            layer="queue",
        )
    for label, patterns, hint in (
        ("license failure", backend.license_regex, "check simulator license availability"),
        ("compiler failure", backend.error_regex, "check simulator setup and build template"),
    ):
        for line in compiler_output.splitlines():
            if any(re.search(pattern, line) for pattern in patterns):
                return DoctorCheck(
                    "compile_probe",
                    "B",
                    False,
                    f"{label}{host}: {line}",
                    hint=hint,
                    layer="compile_probe",
                )
    if rc == 0 and completion and completion[1] == "0":
        detail = f"compiled{host} in {time.monotonic() - started:.2f}s"
        if "SOLOUVM_PROBE_CLEANUP_FAILED" in text:
            return DoctorCheck(
                "compile_probe",
                "B",
                False,
                f"{detail}; cleanup failed",
                hint="doctor will reclaim expired probe directories on a later check",
                layer="compile_probe",
            )
        return DoctorCheck("compile_probe", "B", True, detail, layer="compile_probe")
    return DoctorCheck(
        "compile_probe",
        "B",
        False,
        f"probe failed{host} (rc={rc}): {compiler_output.strip() or text or 'no output'}"[:1500],
        hint="check submission, simulator setup and build template",
        layer="compile_probe",
    )


def _backend_for(config: Config) -> Backend:
    return config.profile.backend


def _extract_tool_cmd(template: str) -> str | None:
    try:
        tokens = shlex.split(template)
    except ValueError:
        return None
    if not tokens:
        return None
    for idx, tok in enumerate(tokens):
        if tok in ("&&", "||", ";"):
            continue
        if idx > 0 and tokens[idx - 1] in ("&&", "||", ";"):
            continue
        if "=" in tok and not tok.startswith(("+", "-", "{")):
            continue
        if tok in ("bash", "sh") and len(tokens) > idx + 1:
            return tok
        return tok
    return tokens[0]


def run_doctor(
    config: Config,
    provider: Provider,
    on_check: Callable[[DoctorCheck], None] | None = None,
    *,
    detailed: bool = False,
    probe_timeout: float | None = None,
) -> tuple[list[DoctorCheck], bool]:
    """Run A-side and B-side environment checks for the active provider (Z-02)."""
    checks: list[DoctorCheck] = []

    def _record(check: DoctorCheck) -> None:
        if not check.layer:
            check = replace(check, layer="control_host" if check.location == "A" else "exec_host")
        checks.append(check)
        if on_check is not None:
            on_check(check)

    root = Path(config.root)
    pcfg = config.providers[provider.name]
    queued = pcfg.launcher.kind not in {"local", "make"}
    detailed = detailed or probe_timeout is not None

    # A-side checks
    _record(_doctor_python())

    vr = validate_project(root, config=config)
    config_detail = f"{len(vr.errors)} errors, {len(vr.warnings)} warnings"
    config_hint = None if vr.ok else "run 'solouvm validate' for details"
    if vr.errors:
        issue = vr.errors[0]
        config_detail = f"{config_detail}: {issue.message}"
        config_hint = issue.hint or config_hint
    _record(
        DoctorCheck(
            name="config",
            location="A",
            ok=vr.ok,
            detail=config_detail,
            hint=config_hint,
        )
    )
    selected_pkgs = [(config.pkgs or {})[selection.name] for selection in config.pkg_use]
    missing_pkgs = [pkg for pkg in selected_pkgs if not pkg.root.is_dir()]
    missing = [pkg.name for pkg in missing_pkgs]
    package_count = len(selected_pkgs)
    package_hint = None
    if missing_pkgs:
        package_hint = (
            f"run 'solouvm pkg sync --sim {config.active_simulator}'"
            if any(pkg.git for pkg in missing_pkgs)
            else "prepare the selected pkg directories on A"
        )
    _record(
        DoctorCheck(
            name="package_dirs",
            location="A",
            ok=not missing,
            detail=f"missing: {', '.join(missing)}" if missing else f"{package_count} ready",
            hint=package_hint,
        )
    )

    if not queued:
        _record(_doctor_make())

    if pcfg.sync.kind == "rsync":
        rsync_path = shutil.which("rsync")
        _record(
            DoctorCheck(
                name="rsync",
                location="A",
                ok=rsync_path is not None,
                detail=rsync_path or "not found in PATH",
                hint=None if rsync_path else "install rsync on A",
            )
        )
    elif pcfg.sync.kind == "git":
        git_path = shutil.which("git")
        _record(
            DoctorCheck(
                name="git",
                location="A",
                ok=git_path is not None,
                detail=git_path or "not found in PATH",
                hint=None if git_path else "install git on A",
            )
        )

    # slang check on A when where=local or auto
    slang_bin = config.check.slang
    try:
        expanded_slang = expand_env(slang_bin) if "$" in slang_bin else slang_bin
    except ConfigError:
        expanded_slang = slang_bin
    a_slang = shutil.which(expanded_slang)
    _record(
        DoctorCheck(
            name="slang",
            location="A",
            ok=a_slang is not None,
            detail=a_slang or f"{expanded_slang} not found in PATH",
            hint="install slang or configure check.slang / check.where='remote'",
            required=(config.check.where == "local"),
        )
    )

    # B-side checks via provider transport
    def _b_exec(script: str, *, cwd: str = ".") -> tuple[int, str, str]:
        try:
            built_in = isinstance(provider.transport, (LocalTransport, SshTransport))
            return _doctor_argv(
                provider,
                ["bash", "-c", script],
                cwd=cwd,
                timeout=60 if built_in else None,
            )
        except Exception as exc:
            return 255, "", str(exc)

    def _err_detail(out: str, err: str) -> str:
        if out and err:
            return f"{out}; {err}"
        return err or out

    workdir = None
    if detailed or isinstance(provider.transport, (LocalTransport, SshTransport)):
        ssh = pcfg.transport.kind == "ssh"
        rc, hostname, err = _b_exec("hostname", cwd="/")
        hostname = hostname.splitlines()[-1] if hostname else ""
        if rc:
            _record(
                DoctorCheck(
                    "transport",
                    "B",
                    False,
                    _err_detail(hostname, err) or f"rc={rc}",
                    hint="check ssh host, keys and ~/.ssh/config"
                    if ssh
                    else "check bash and hostname",
                )
            )
            return checks, False
        if detailed:
            _record(DoctorCheck("transport", "B", True, hostname))
        target = (
            getattr(provider.transport, "workdir", None) or pcfg.transport.workdir
            if ssh
            else str(root)
        )
        target = target or "."
        prefix = 'cd -- "$HOME" && ' if ssh and not posixpath.isabs(target) else ""
        quoted = sh_quote(target)
        marker = "SOLOUVM_DOCTOR_WORKDIR"
        rc, workdir, err = _b_exec(
            f"{prefix}{{ target={quoted}; unset CDPATH; "
            'if [[ ! -e "$target" ]]; then '
            'parent="$target"; '
            'while [[ ! -e "$parent" && "$parent" != . && "$parent" != / ]]; do '
            'parent=$(dirname -- "$parent") || exit 12; done; '
            '[[ ! -d "$parent" || -x "$parent" ]] || exit 12; exit 10; fi; '
            'test -d "$target" || exit 11; cd -- "$target" || exit 12; '
            f"pwd -P && printf '%s\\n' {marker} || exit 12; test -w . || exit 13; }}",
            cwd="/",
        )
        if workdir:
            workdir = workdir.partition(f"\n{marker}")[0].splitlines()[-1]
        if not detailed and ssh:
            _record(DoctorCheck("transport", "B", True, f"{hostname} {workdir or ''}".strip()))
        if rc:
            detail, hint = {
                10: (f"workdir does not exist: {target}", f"mkdir -p -- {quoted} on B"),
                11: (f"workdir is not a directory: {target}", "configure a directory as workdir"),
                12: (
                    f"workdir is not accessible: {target}",
                    "check workdir search permissions on B",
                ),
                13: (f"workdir is not writable: {workdir}", "check workdir permissions on B"),
            }.get(rc, (_err_detail(workdir or "", err) or f"rc={rc}", "check workdir access on B"))
            _record(
                DoctorCheck(
                    "workdir",
                    "B",
                    False,
                    detail,
                    hint=hint,
                    summary_value=workdir if rc == 13 else None,
                )
            )
            return checks, False
        if detailed:
            _record(DoctorCheck("workdir", "B", True, workdir or target, summary_value=workdir))
        if workdir:
            rc_gc, reclaimed, err_gc = _b_exec(_PROBE_GC)
            if rc_gc or reclaimed:
                detail = "removed expired probe directories: " + ", ".join(reclaimed.splitlines())
                _record(
                    DoctorCheck(
                        "probe_cleanup",
                        "B",
                        False,
                        (_err_detail(reclaimed, err_gc) or f"cleanup rc={rc_gc}")
                        if rc_gc
                        else detail,
                        required=False,
                    )
                )
    elif pcfg.transport.kind == "ssh":
        rc, out, err = _b_exec("hostname && pwd")
        err_msg = _err_detail(out, err)
        _record(
            DoctorCheck(
                name="transport",
                location="B",
                ok=rc == 0,
                detail=(
                    out.replace("\n", " ")
                    if rc == 0
                    else (
                        f"ssh check failed (rc={rc}): {err_msg}"
                        if err_msg
                        else f"ssh check failed (rc={rc})"
                    )
                ),
                hint=None if rc == 0 else "check ssh host, keys, workdir and ~/.ssh/config",
            )
        )
        if rc != 0:
            all_ok = all(c.ok for c in checks if c.required)
            return checks, all_ok

    for pkg in selected_pkgs:
        if not pkg.external:
            continue
        path = sh_quote(str(pkg.b_path), field=f"pkgs.{pkg.name}.b_path")
        rc, out, err = _b_exec(f"test -d {path} && test -r {path} && test -x {path}", cwd="/")
        err_msg = _err_detail(out, err)
        detail = (
            f"b_path {pkg.b_path} is readable" if rc == 0 else f"b_path {pkg.b_path} is unreadable"
        )
        _record(
            DoctorCheck(
                name=f"external_pkg:{pkg.name}",
                location="B",
                ok=rc == 0,
                detail=f"{detail}: {err_msg}" if err_msg and rc else detail,
                hint=None if rc == 0 else "mount the pkg on B or configure a readable b_path",
            )
        )

    tool_script = "command -v bash" if queued else "command -v bash && command -v make"
    if not detailed and not queued:
        tool_script = f"test -w . && {tool_script}"
    rc, out, err = _b_exec(tool_script)
    err_msg = _err_detail(out, err)
    tools = "bash" if queued else "bash, make"
    verified = (
        f"{tools} verified" if detailed or queued else f"{tools} and writable workdir verified"
    )
    _record(
        DoctorCheck(
            name="b_tools" if detailed or queued else "b_tools_and_workdir",
            location="B",
            ok=rc == 0,
            detail=verified if rc == 0 else (err_msg or f"rc={rc}"),
            hint=None
            if rc == 0
            else (
                f"ensure {tools} exist on B"
                if detailed or queued
                else f"ensure {tools} exist on B and workdir is writable"
            ),
        )
    )

    rc_to, out_to, err_to = _b_exec(
        "if command -v timeout >/dev/null 2>&1; then echo timeout; "
        "elif command -v gtimeout >/dev/null 2>&1; then echo gtimeout; "
        "else echo builtin; fi"
    )
    if rc_to == 0:
        to_lines = [line.strip() for line in out_to.splitlines() if line.strip()]
        to_detail = to_lines[-1] if to_lines else "builtin"
    else:
        to_detail = _err_detail(out_to, err_to) or f"rc={rc_to}"
    _record(
        DoctorCheck(
            name="timeout_impl",
            location="B",
            ok=rc_to == 0,
            detail=to_detail,
            hint=None,
            required=False,
        )
    )

    backend = _backend_for(config)
    effective_setup = combine_setup(provider.setup, backend.setup)
    if effective_setup:
        rc_setup, out_setup, err_setup = _b_exec(effective_setup)
        setup_err = _err_detail(out_setup, err_setup)
        _record(
            DoctorCheck(
                name="setup",
                location="B",
                ok=rc_setup == 0,
                detail="setup succeeded" if rc_setup == 0 else f"setup failed: {setup_err}",
                hint=None if rc_setup == 0 else "fix provider 'setup' script in config",
            )
        )

    sim_tool = _extract_tool_cmd(backend.build)
    sim_ok = False
    if backend.family == "fake" and backend.build == FAKE.build:
        sim_detail = "built-in fake_sim.sh (bash)"
        prefix = f"{effective_setup} && " if effective_setup else ""
        rc_bash, _, _ = _b_exec(f"{prefix}command -v bash")
        sim_ok = rc_bash == 0
        _record(DoctorCheck(name="simulator", location="B", ok=sim_ok, detail=sim_detail))
    elif sim_tool and not sim_tool.startswith("{"):
        setup_prefix = f"{effective_setup} && " if effective_setup else ""
        rc_sim, out_sim, err_sim = _b_exec(f"{setup_prefix}command -v {sh_quote(sim_tool)}")
        sim_ok = rc_sim == 0
        sim_err = _err_detail(out_sim, err_sim)
        if rc_sim == 0:
            sim_lines = [line.strip() for line in out_sim.splitlines() if line.strip()]
            sim_detail = sim_lines[-1] if sim_lines else out_sim
        else:
            sim_detail = (
                f"{sim_tool!r} not found in B PATH ({sim_err})"
                if sim_err
                else f"{sim_tool!r} not found in B PATH"
            )
        _record(
            DoctorCheck(
                name="simulator",
                location="B",
                ok=rc_sim == 0,
                detail=sim_detail,
                hint=None if rc_sim == 0 else f"add {sim_tool!r} to PATH or provider.setup",
            )
        )

    if detailed and (sim_ok or backend.version is None):
        version = None
        success = False
        if backend.version is None:
            detail = "not configured"
        else:
            try:
                template = backend_for_version_probe(backend, workdir).version
                assert template is not None
                if backend.family == "fake" and template == FAKE.version:
                    fake_args = ["bash", "-c", fake_sim_source(), "fake_sim.sh"]
                    template = shlex.join([*fake_args, "+SOLOUVM_FAKE_MODE=version"])
                else:
                    template = template.replace("{root}", ".")
                marker = "SOLOUVM_DOCTOR_VERSION"
                prefix = f"{effective_setup} && " if effective_setup else ""
                rc_ver, stdout, stderr = _b_exec(f"{prefix}printf '%s\\n' {marker} && {template}")
                version_lines = stdout.partition(marker + "\n")[2].strip().splitlines()
                success = rc_ver == 0 and bool(version_lines)
                version = version_lines[0] if success else None
                detail = version or stderr or f"version command failed (rc={rc_ver})"
            except ConfigError as exc:
                detail = str(exc)
        _record(
            DoctorCheck(
                "simulator_version",
                "B",
                success,
                detail,
                required=False,
                summary_value=version,
            )
        )

    if (config.check.where == "remote" and detailed) or (
        config.check.where in ("remote", "auto") and not a_slang
    ):
        rc_sl, out_sl, err_sl = _b_exec(f"command -v {sh_quote(slang_bin)}")
        sl_err = _err_detail(out_sl, err_sl)
        _record(
            DoctorCheck(
                name="slang",
                location="B",
                ok=rc_sl == 0,
                detail=(
                    out_sl
                    if rc_sl == 0
                    else (
                        f"{slang_bin!r} not found on B ({sl_err})"
                        if sl_err
                        else f"{slang_bin!r} not found on B"
                    )
                ),
                hint="install slang on A or B",
                required=(config.check.where == "remote"),
            )
        )

    if queued:
        rc_lsf, out_lsf, err_lsf = _b_exec(
            "command -v bsub && command -v bjobs && command -v bkill && command -v bqueues"
        )
        lsf_err = _err_detail(out_lsf, err_lsf)
        tools = "bsub/bjobs/bkill/bqueues"
        _record(
            DoctorCheck(
                name="lsf",
                location="B",
                ok=rc_lsf == 0,
                detail=(f"{tools} available" if detailed else "bsub/bjobs/bkill available")
                if rc_lsf == 0
                else f"missing LSF tools: {lsf_err}",
                hint=None if rc_lsf == 0 else f"ensure LSF tools ({tools}) are in PATH",
                layer="queue",
            )
        )
        if rc_lsf == 0:
            queue = pcfg.launcher.queue
            command = f"bqueues -noheader -o status {sh_quote(queue)}" if queue else "bqueues"
            rc_q, out_q, err_q = _b_exec(command)
            q_err = _err_detail(out_q, err_q)
            status = out_q.splitlines()[-1].strip() if out_q else ""
            ready = rc_q == 0 and (not queue or status.casefold() == "open:active")
            if detailed or queue or not ready:
                detail = (
                    f"queue {queue!r}: {status}; use --probe-compile to verify submission"
                    if detailed and queue and ready
                    else f"queue {queue!r} found"
                    if queue and ready
                    else "queues queryable; use --probe-compile to verify submission"
                    if ready
                    else q_err or f"bqueues failed (rc={rc_q})"
                )
                _record(
                    DoctorCheck(
                        "lsf_queue",
                        "B",
                        ready,
                        detail,
                        hint=None if ready else "verify LSF queue configuration and status",
                        layer="queue",
                    )
                )

    all_ok = all(c.ok for c in checks if c.required)
    if all_ok and probe_timeout is not None:
        probe = _run_compile_probe(
            config,
            provider,
            workdir or str(root),
            effective_setup,
            probe_timeout,
        )
        _record(probe)
        all_ok = probe.ok
    return checks, all_ok


def format_doctor_check(chk: DoctorCheck) -> list[str]:
    """Format a single doctor check (and optional hint) for human terminal output."""
    lines: list[str] = []
    mark = "info" if chk.ok else ("error" if chk.required else "warn")
    prefix = f"{_tag_prefix(mark)}({chk.location}) {chk.name}: "
    lines.extend(wrap_prefixed(prefix, chk.detail))
    if not chk.ok and chk.hint:
        lines.extend(wrap_prefixed(f"{_tag_prefix('info')}hint: ", chk.hint))
    return lines


def format_doctor_summary(checks: Sequence[DoctorCheck]) -> str:
    """Format the trailing doctor pass-count summary line."""
    passed = sum(1 for c in checks if c.ok)
    return f"{_tag_prefix('info')}{passed}/{len(checks)} checks passed"


def format_doctor(checks: Sequence[DoctorCheck]) -> str:
    """Format doctor check table for human terminal output."""
    lines: list[str] = []
    for chk in checks:
        lines.extend(format_doctor_check(chk))
    lines.append("")
    lines.append(format_doctor_summary(checks))
    return "\n".join(lines)


# ---------------------------------------------------------------- help (Z-12)

HELP_TOPICS: dict[str, str] = {
    "architecture": "architecture.md",
    "cli": "cli.md",
    "config": "config.md",
    "formats": "formats.md",
    "verdict": "verdict.md",
    "fast-compile": "fast-compile.md",
    "ai-workflow": "ai-workflow.md",
    "uvm-style": "uvm-style.md",
    "requirements": "requirements.md",
}

_FALLBACK_SUMMARIES: dict[str, str] = {
    "architecture": "# Architecture\nA-side Python controller + B-side generated Makefile/bash.\n",
    "cli": "# CLI Reference\nRun 'solouvm --help' or pass '--json' on any command.\n",
    "config": (
        "# Configuration\nConfigure solouvm.conf.py (CFG), solouvm.local.py (LOCAL), "
        "filelist.py, case.py, tbspec.py.\n"
    ),
    "formats": (
        "# Formats & Error Codes\nSee schema 1 formats: job.facts, plan.json, env.json, "
        "results.json, tasks.json.\n"
    ),
    "verdict": (
        "# Verdict Rules\nFixed priority rule order from 0a (build) through 14 (pass), "
        "expect_fail and triage review.\n"
    ),
    "fast-compile": ("# Fast Compile\nslang lint.\n"),
    "ai-workflow": (
        "# AI Workflow\nMain agent runs regress & triage plan; --role triage subagents "
        "triage packets and write docs; main reviews.\n"
    ),
    "uvm-style": (
        "# UVM Style Guide\nStyle 1 templates, user code regions // solouvm:user begin/end, "
        "*_files.svh includes.\n"
    ),
    "requirements": (
        "# Requirements\nComplete M1-M4 verification orchestration and UVM generation toolkit.\n"
    ),
}


def show_help(topic: str | None = None, *, root: Path | None = None) -> dict[str, object]:
    """Return offline help topic listing or markdown documentation (Z-12)."""
    if topic is None:
        return {
            "topics": sorted(HELP_TOPICS),
            "usage": "solouvm help <topic>",
        }
    key = topic.lower().removesuffix(".md")
    if key not in HELP_TOPICS:
        close = get_close_matches(key, list(HELP_TOPICS), n=1)
        hint = (
            f"did you mean {close[0]!r}?"
            if close
            else f"available: {', '.join(sorted(HELP_TOPICS))}"
        )
        raise ConfigError(f"unknown help topic {topic!r}", code="CFG_INVALID", hint=hint)

    doc_name = HELP_TOPICS[key]
    package_dir = Path(__file__).resolve().parent
    doc_roots = [package_dir.parent]
    if root is not None:
        doc_roots.insert(0, Path(root))
    doc_dirs = [base / directory for directory in ("docs", "doc") for base in doc_roots]
    doc_dirs.append(package_dir / "_docs")
    env_doc = os.environ.get("SOLOUVM_DOC_DIR")
    if env_doc:
        doc_dirs.insert(0, Path(env_doc))

    for doc_dir in doc_dirs:
        candidate = doc_dir / doc_name
        if candidate.is_file():
            return {
                "topic": key,
                "file": doc_name,
                "content": candidate.read_text(encoding="utf-8", errors="replace"),
            }
    return {
        "topic": key,
        "file": doc_name,
        "content": _FALLBACK_SUMMARIES[key],
    }
