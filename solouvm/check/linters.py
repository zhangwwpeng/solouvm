"""Optional local SystemVerilog checks, run one source file at a time."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from solouvm.check.slang import (
    CheckDiagnostic,
    _expand_if_needed,
    _is_excluded,
    normalize_diag_path,
)
from solouvm.collect.files import GROUPS
from solouvm.config.schema import CHECK_LINTERS
from solouvm.errors import ConfigError, InfraError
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
    r"^(?P<level>Fail|Error|Warn(?:ing)?)\t(?P<location>.+?:\d+:\d+)\t(?P<detail>.*)$"
)
_SVLINT_MULTILINE = re.compile(r"^(Fail|Error|Warning): (.+)\n[ \t]+--> (.+?:\d+:\d+)$", re.M)
_SVLINT_GLOBAL = re.compile(r"^(?P<level>Fail|Error|Warning):\s*(?P<message>.+)$")
_VERILATOR_DIAG = re.compile(r"^%(?P<level>Error|Warning)(?:-[\w]+)?:\s*(?P<message>.+)$")
_VERILATOR_SUMMARY = re.compile(r"^Exiting due to \d+ (?P<kind>error|warning)\(s\)")


@dataclass
class LinterResult:
    diagnostics: list[CheckDiagnostic] = field(default_factory=list)
    skip_reason: str = ""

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
    elif name == "verilator":
        args.extend(f"-I{path}" for path in incdirs)
        args.extend(f"-D{define}" for define in defines)
    return args


def _parse_output(
    name: str, output: str, returncode: int, file: str, root: Path
) -> list[CheckDiagnostic]:
    diagnostics = []
    warning_exit = False
    clean = _ANSI.sub("", output)
    if name == "svlint":
        clean = _SVLINT_MULTILINE.sub(r"\1\t\3\t\2", clean)
    lines = clean.splitlines()
    for line in lines:
        severity = "warning"
        if name == "svlint":
            match = _SVLINT_ONELINE.match(line)
            if match:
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

        diagnostics.append(
            CheckDiagnostic(
                file=normalize_diag_path(
                    location["file"] if location else file, root, check_rel="."
                ),
                line=int(location["line"]) if location else 0,
                col=int(location["col"] or 0) if location else 0,
                severity=severity,
                message=(location["message"] if location else message).strip(),
                linter=name,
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


def run_linters(
    config: Config, files: FileList, selected: dict[str, str | None]
) -> dict[str, LinterResult]:
    """Check each eligible file with each available tool."""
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
    if selected.get("svlint") or selected.get("verilator"):
        incdirs = list(dict.fromkeys(map(_expand_if_needed, incdirs)))
        defines = list(dict.fromkeys(map(_expand_if_needed, defines)))
    for name, executable in selected.items():
        if executable is None:
            continue
        args = _linter_args(name, config, incdirs, defines)
        for path in sources:
            file = f"./{path}" if path.startswith("-") else path
            try:
                proc = subprocess.run(
                    [executable, *args, file],
                    cwd=config.root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    check=False,
                )
            except OSError as exc:
                results[name].diagnostics.append(
                    CheckDiagnostic(file, 0, 0, "error", str(exc), linter=name)
                )
                break
            results[name].diagnostics.extend(
                diag
                for diag in _parse_output(name, proc.stdout, proc.returncode, file, config.root)
                if project.contains(diag.file)
            )
    return results
