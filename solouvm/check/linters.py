"""Optional local SystemVerilog checks."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from solouvm import ui
from solouvm.check.slang import (
    CheckDiagnostic,
    _check_file_lines,
    _expand_if_needed,
    _is_excluded,
    normalize_diag_path,
)
from solouvm.collect.files import GROUPS
from solouvm.config.schema import CHECK_LINTERS
from solouvm.errors import ConfigError, InfraError
from solouvm.fmt import _matches_glob
from solouvm.gen.pkg import package_files

if TYPE_CHECKING:
    from solouvm.collect.files import FileList
    from solouvm.config.schema import CheckConfig, Config


_COMMANDS = {
    "verible": "verible-verilog-lint",
    "svlint": "svlint",
    "verilator": "verilator",
}
_DEFAULT_ARGS = {
    "verible": [
        "--parse_fatal=false",
        "--lint_fatal=false",
        "--rules=-always-comb,-parameter-name-style,-parameter-type-name-style,-line-length",
    ],
    "svlint": ["--oneline"],
    "verilator": [
        "-sv",
        "-Wall",
        "--bbox-sys",
        "--bbox-unsup",
        "--lint-only",
        "-Wno-MODMISSING",
        "-Wno-PROCASSINIT",
    ],
}
_SOURCE_SUFFIXES = {".sv", ".v"}
_EXCLUDED_DIRS = {".solouvm", ".git", "build", "dist", "node_modules", "__pycache__"}
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\([A-Z])")
_LOCATION = re.compile(r"^(?P<file>.+?):(?P<line>\d+)(?::(?P<col>\d+)(?:-\d+)?)?:(?P<message>.*)$")
_SVLINT_ONELINE = re.compile(
    r"^(?P<level>Fail|Error|Warn(?:ing)?)\t(?P<location>.+?:\d+:\d+)\t"
    r"(?:rule: (?P<rule>[\w-]+)\t)?(?P<detail>.*)$"
)
_SVLINT_MULTILINE = re.compile(
    r"^(?P<level>Fail|Error|Warning): (?P<description>[^\n]+)\n"
    r"[ \t]+--> (?P<location>.+?:\d+:\d+)$"
    r"(?:\n[ \t]+\|\n[ \t]*\d+ \|[^\n]*\n[ \t]+\|[ \t]*\^*[ \t]+"
    r"hint[ \t]*: (?P<hint>[^\n]+))?",
    re.M,
)
_SVLINT_GLOBAL = re.compile(r"^(?P<level>Fail|Error|Warning):\s*(?P<message>.+)$")
_VERIBLE_RULE = re.compile(r"\[(?:Style: )?([\w-]+)\]$")
_VERILATOR_DIAG = re.compile(r"^%(?P<level>Error|Warning)(?:-(?P<rule>\w+))?:\s*(?P<message>.+)$")
_VERILATOR_SUMMARY = re.compile(r"^Exiting due to \d+ (?P<kind>error|warning)\(s\)")
_VERILATOR_RULE_GROUPS = {
    "UNUSED": {"UNUSED", "UNUSEDGENVAR", "UNUSEDPARAM", "UNUSEDSIGNAL"},
    "WIDTH": {"WIDTH", "WIDTHDIGITS", "WIDTHEXPAND", "WIDTHTRUNC", "WIDTHXZEXPAND"},
}
_LINE_DIRECTIVE = re.compile(r'^`line\s+(\d+)\s+"(.*)"\s+([012])\s*$')


@dataclass(frozen=True)
class _LinterDiagnostic(CheckDiagnostic):
    rule: str | None = None


@dataclass
class LinterResult:
    diagnostics: list[CheckDiagnostic] = field(default_factory=list)
    skip_reason: str = ""
    ignored: int = 0

    @property
    def errors(self) -> int:
        return sum(diag.severity == "error" for diag in self.diagnostics)

    @property
    def warnings(self) -> int:
        return sum(diag.severity == "warning" for diag in self.diagnostics)

    def to_dict(self) -> dict[str, object]:
        return {
            "status": "skipped" if self.skip_reason else ("failed" if self.errors else "ok"),
            "errors": self.errors,
            "warnings": self.warnings,
            "ignored": self.ignored,
            "diagnostics": [diag.to_dict() for diag in self.diagnostics],
        }


def select_linters(check: CheckConfig, cli_values: list[str]) -> dict[str, str | None]:
    """Resolve the configured and explicitly requested tools on the local PATH."""
    explicit = dict.fromkeys(name.strip() for value in cli_values for name in value.split(","))
    unknown = explicit.keys() - CHECK_LINTERS
    if unknown:
        raise ConfigError(
            f"unknown linter {', '.join(repr(name) for name in sorted(unknown))}; "
            f"expected one of: {', '.join(CHECK_LINTERS)}",
            code="CFG_INVALID",
        )
    if not check.enabled:
        return {}
    selected = {}
    for name in dict.fromkeys([*check.linters, *explicit]):
        executable = shutil.which(_COMMANDS[name])
        if executable is None and name in explicit:
            raise InfraError(
                f"{name}: executable {_COMMANDS[name]!r} not found on local PATH",
                code="CHECK_UNAVAILABLE",
            )
        selected[name] = str(Path(executable).absolute()) if executable else None
    return selected


def _linter_args(name: str, config: Config, incdirs: list[str], defines: list[str]) -> list[str]:
    args = list(config.check.linter_args.get(name, _DEFAULT_ARGS[name]))
    if name == "svlint":
        if config.check.svlint_config is not None:
            args.extend(["--config", _expand_if_needed(config.check.svlint_config)])
        args.extend(arg for path in incdirs for arg in ("-I", path))
        args.extend(arg for define in defines for arg in ("-D", define))
    return args


def _svlint_record(match: re.Match[str], *, prefer_hint: bool) -> str:
    description = match["description"]
    rule = ""
    if match["level"] == "Fail" and re.fullmatch(r"[\w-]+", description):
        rule = f"rule: {description}\t"
    message = (match["hint"] if prefer_hint else None) or description
    return f"{match['level']}\t{match['location']}\t{rule}{message}"


def _parse_output(
    name: str, output: str, returncode: int, file: str, root: Path, *, svlint_hints: bool = False
) -> list[CheckDiagnostic]:
    diagnostics = []
    warning_exit = False
    clean = _ANSI.sub("", output)
    if name == "svlint":
        clean = _SVLINT_MULTILINE.sub(
            lambda match: _svlint_record(match, prefer_hint=svlint_hints), clean
        )
    lines = clean.splitlines()
    for line in lines:
        severity = "warning"
        rule = None
        if name == "svlint":
            match = _SVLINT_ONELINE.match(line)
            if match:
                rule = match["rule"]
                detail = match["detail"]
                message = detail.partition("\thint: ")[2] or detail
                location = _LOCATION.match(f"{match['location']}:{message}")
            else:
                match = _SVLINT_GLOBAL.match(line)
                if not match:
                    continue
                location = None
                message = match["message"]
            if match["level"] in {"Fail", "Error"}:
                severity = "error"
        elif name == "verilator":
            match = _VERILATOR_DIAG.match(line)
            if not match:
                continue
            rule = match["rule"]
            message = match["message"]
            summary = _VERILATOR_SUMMARY.match(message)
            if summary:
                warning_exit = summary["kind"] == "warning"
                continue
            location = _LOCATION.match(message)
            if match["level"] == "Error":
                severity = "error"
        else:
            location = _LOCATION.match(line)
            if not location:
                continue
            message = location["message"].strip()
            if message.startswith(("syntax error", "lexical error")):
                severity = "error"
            elif match := _VERIBLE_RULE.search(message):
                rule = match[1]

        diagnostics.append(
            _LinterDiagnostic(
                file=normalize_diag_path(
                    location["file"] if location else file, root, check_rel="."
                ),
                line=int(location["line"]) if location else 0,
                col=int(location["col"] or 0) if location else 0,
                severity=severity,
                message=(location["message"] if location else message).strip(),
                linter=name,
                rule=rule,
            )
        )
    if (
        returncode
        and not any(diag.severity == "error" for diag in diagnostics)
        and not (returncode == 1 and warning_exit and diagnostics)
    ):
        detail = next((line.strip() for line in lines if line.strip()), "")
        message = f"{_COMMANDS[name]} exited with status {returncode}"
        if detail:
            message += f": {detail}"
        diagnostics.append(
            CheckDiagnostic(
                normalize_diag_path(file, root, check_rel="."),
                0,
                0,
                "error",
                message,
                linter=name,
            )
        )
    return diagnostics


class _ProjectSources:
    def __init__(self, config: Config) -> None:
        self.root = config.root.resolve()
        self.package_roots = {
            pkg.root
            for pkg in (config.pkgs or {}).values()
            if (pkg.git is not None or pkg.external)
            and pkg.root != self.root
            and pkg.root.is_relative_to(self.root)
        }
        self.exclude = [_expand_if_needed(pattern) for pattern in config.check.exclude]

    def contains(self, path: str | Path) -> bool:
        candidate = self.root / path
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            return False
        for location in (Path(os.path.normpath(candidate)), resolved):
            if not location.is_relative_to(self.root):
                return False
            relative = location.relative_to(self.root)
            if (
                _EXCLUDED_DIRS.intersection(relative.parts[:-1])
                or any(location.is_relative_to(pkg_root) for pkg_root in self.package_roots)
                or _is_excluded(relative.as_posix(), self.exclude)
            ):
                return False
        return True

    def compile_files(self, files: FileList) -> list[str]:
        candidates = [
            *files.files,
            *(
                lib[3:]
                for group in GROUPS
                for lib in files.libs.get(group, [])
                if lib.startswith("-v ")
            ),
        ]
        return list(
            dict.fromkeys(
                path
                for path in map(_expand_if_needed, candidates)
                if Path(path).suffix.lower() in _SOURCE_SUFFIXES and self.contains(path)
            )
        )


def _run(argv: list[str], root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=root, capture_output=True, text=True, errors="replace", check=False
    )


def _lint(
    name: str,
    argv: list[str],
    file: str,
    root: Path,
    *,
    svlint_hints: bool = False,
) -> tuple[list[CheckDiagnostic], int]:
    try:
        proc = _run(argv, root)
    except OSError as exc:
        return [CheckDiagnostic(file, 0, 0, "error", str(exc), linter=name)], 1
    text = "\n".join((proc.stdout, proc.stderr))
    return _parse_output(
        name, text, proc.returncode, file, root, svlint_hints=svlint_hints
    ), proc.returncode


def _manifest_source(line: str, root: Path) -> str | None:
    if line.startswith("-v "):
        line = line[3:]
    elif line.startswith(("-", "+")):
        return None
    if line.startswith('"'):
        line = shlex.split(line)[0]
    return normalize_diag_path(line, root, check_rel=".")


def _write_manifest(path: Path, lines: list[str]) -> None:
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def _expand_source(
    file: str,
    root: Path,
    preprocessor: str,
    manifest: list[str],
    scratch: Path,
) -> list[str]:
    primary = normalize_diag_path(file, root, check_rel=".")
    entries = [_manifest_source(line, root) for line in manifest]
    if primary not in entries:
        return []
    end = entries.index(primary)
    prefix = scratch / "prefix.f"
    _write_manifest(
        prefix,
        [line for index, line in enumerate(manifest) if index <= end or entries[index] is None],
    )
    try:
        expanded = _run([preprocessor, "-E", "--preproc-comments", "-f", str(prefix)], root)
    except OSError:
        return []
    if expanded.returncode:
        return []
    lines = expanded.stdout.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        marker = _LINE_DIRECTIVE.match(lines[index])
        if marker and marker[3] == "1":
            source = normalize_diag_path(marker[2], root, check_rel=".")
            if source == primary:
                return lines[index:]
    return []


def _retry_verible(
    argv: list[str],
    file: str,
    root: Path,
    preprocessor: str,
    manifest: list[str],
    scratch: Path,
) -> list[CheckDiagnostic] | None:
    primary = normalize_diag_path(file, root, check_rel=".")
    content: list[str] = []
    locations: list[tuple[str, int]] = []
    source, line_number = "", 0
    for line in _expand_source(file, root, preprocessor, manifest, scratch):
        marker = _LINE_DIRECTIVE.match(line)
        if marker:
            line_number = int(marker[1])
            source = normalize_diag_path(marker[2], root, check_rel=".")
        else:
            content.append(line if line.strip() else "")
            locations.append((source, line_number))
            line_number += 1
    if not any(content):
        return None

    contextual = scratch / Path(primary).name
    contextual.write_text("\n".join(content) + "\n", encoding="utf-8")
    diagnostics, _ = _lint("verible", [*argv, str(contextual)], primary, root)
    return [
        replace(diag, file=locations[diag.line - 1][0], line=locations[diag.line - 1][1])
        if 0 < diag.line <= len(locations)
        else replace(diag, file=primary)
        for diag in diagnostics
    ]


def _lint_verilator(
    argv: list[str],
    manifest: list[str],
    project: _ProjectSources,
    files: FileList,
    scratch: Path,
) -> list[CheckDiagnostic]:
    manifest_path = scratch / "lint.f"
    _write_manifest(manifest_path, manifest)
    full, _ = _lint("verilator", [*argv, "-f", str(manifest_path)], "", project.root)
    diagnostics = [diag for diag in full if project.contains(diag.file)]
    dependency_error = next(
        (diag for diag in full if diag.severity == "error" and not project.contains(diag.file)),
        None,
    )
    if dependency_error is None:
        return diagnostics

    diagnostics.append(
        _LinterDiagnostic(
            "",
            0,
            0,
            "error",
            f"Verilator could not check the full compilation unit. "
            f"Dependency {Path(dependency_error.file).name}:{dependency_error.line}: "
            f"{dependency_error.message}",
            linter="verilator",
        )
    )
    rtl = dict.fromkeys(
        normalize_diag_path(path, project.root, check_rel=".")
        for path in files.groups.get("rtl", [])
        if Path(path).suffix.lower() in _SOURCE_SUFFIXES and project.contains(path)
    )
    rtl_files = []
    for file in rtl:
        content = _expand_source(file, project.root, argv[0], manifest, scratch)
        if not content:
            return diagnostics
        contextual = scratch / "rtl" / file
        contextual.parent.mkdir(parents=True, exist_ok=True)
        _write_manifest(contextual, content)
        rtl_files.append(str(contextual))
    if rtl_files:
        partial, _ = _lint("verilator", [*argv, *rtl_files], "", project.root)
        diagnostics.extend(
            diag for diag in partial if diag not in diagnostics and project.contains(diag.file)
        )
    return diagnostics


def _filter_ignored(name: str, result: LinterResult, entries: list[dict]) -> None:
    selectors = []
    for entry in entries:
        rule = entry.get("rule")
        rules = _VERILATOR_RULE_GROUPS.get(rule, {rule}) if name == "verilator" else {rule}
        message = entry.get("message")
        selectors.append(
            (
                PurePosixPath(entry["file"]).parts if "file" in entry else None,
                rules,
                entry.get("line"),
                message.casefold() if message is not None else None,
            )
        )

    kept = []
    for diag in result.diagnostics:
        if isinstance(diag, _LinterDiagnostic) and any(
            (
                pattern is None
                or (diag.file and _matches_glob(PurePosixPath(diag.file).parts, pattern))
            )
            and (line is None or diag.line == line)
            and (None in rules or diag.rule in rules)
            and (message is None or message in diag.message.casefold())
            for pattern, rules, line, message in selectors
        ):
            result.ignored += 1
        else:
            kept.append(diag)
    result.diagnostics = kept
    if result.ignored:
        ui.raw(f"{name}: {result.ignored} ignored by check.ignore", stderr=True)


def run_linters(
    config: Config, files: FileList, selected: dict[str, str | None]
) -> dict[str, LinterResult]:
    """Check the project sources using the active compilation unit when needed."""
    results = {
        name: LinterResult(skip_reason="" if executable else f"{_COMMANDS[name]} not found on PATH")
        for name, executable in selected.items()
    }
    if not any(selected.values()):
        return results

    files = package_files(config, files, local=True)
    project = _ProjectSources(config)
    sources = project.compile_files(files)
    if not sources:
        return results

    build = config.builds.get("default")
    incdirs = [
        *config.incdirs,
        *(build.incdirs if build is not None else []),
        *(value for group in GROUPS for value in files.incdirs.get(group, [])),
    ]
    defines = [
        *config.defines,
        *(build.defines if build is not None else []),
        *(value for group in GROUPS for value in files.defines.get(group, [])),
    ]
    if selected.get("svlint"):
        incdirs = list(dict.fromkeys(map(_expand_if_needed, incdirs)))
        defines = list(dict.fromkeys(map(_expand_if_needed, defines)))
    preprocessor = shutil.which("verilator") if selected.get("verible") else None
    manifest, _ = (
        _check_file_lines(config, files) if preprocessor or selected.get("verilator") else ([], 0)
    )
    ignores = {
        name: [entry for entry in config.check.ignore if entry["linter"] == name]
        for name in selected
    }
    with tempfile.TemporaryDirectory(prefix="solouvm-lint-") as directory:
        scratch = Path(directory)
        for name, executable in selected.items():
            if executable is None:
                continue
            args = _linter_args(name, config, incdirs, defines)
            svlint_hints = False
            if name == "svlint" and any("rule" in entry for entry in ignores[name]):
                oneline = {"-1", "--oneline"}
                svlint_hints = bool(oneline.intersection(args))
                args = [arg for arg in args if arg not in oneline]
            argv = [executable, *args]
            if name == "svlint":
                manifest_path = scratch / "svlint.f"
                entries = []
                for path in sources:
                    relative = os.path.relpath(path, config.root) if os.path.isabs(path) else path
                    if relative.startswith(("-", "+", "#")) or relative[0].isspace():
                        relative = f"./{relative}"
                    entries.append(relative)
                _write_manifest(manifest_path, entries)
                file = entries[0] if len(entries) == 1 else ""
                diagnostics, _ = _lint(
                    name,
                    [*argv, "-f", str(manifest_path)],
                    file,
                    config.root,
                    svlint_hints=svlint_hints,
                )
                results[name].diagnostics = [
                    diag for diag in diagnostics if project.contains(diag.file)
                ]
                continue
            if name == "verilator":
                results[name].diagnostics = _lint_verilator(argv, manifest, project, files, scratch)
                continue

            contextual = name == "verible" and preprocessor is not None
            if contextual:
                argv.append("--parse_fatal=true")
            for path in sources:
                file = f"./{path}" if path.startswith("-") else path
                diagnostics, rc = _lint(name, [*argv, file], file, config.root)
                if rc == 1 and contextual and preprocessor is not None:
                    retry = _retry_verible(argv, file, config.root, preprocessor, manifest, scratch)
                    if retry is not None:
                        diagnostics = retry
                results[name].diagnostics.extend(
                    diag for diag in diagnostics if project.contains(diag.file)
                )
    for name, entries in ignores.items():
        if entries:
            _filter_ignored(name, results[name], entries)
    return results
