"""Run an isolated SpyGlass RTL check through the SSH transport."""

from __future__ import annotations

import fcntl
import io
import json
import os
import re
import tarfile
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING
from uuid import uuid4

from solouvm.check.linters import LinterResult, _filter_ignored, _LinterDiagnostic
from solouvm.check.slang import CheckDiagnostic, _expand_if_needed, _is_excluded
from solouvm.errors import InfraError
from solouvm.fmt import _matches_glob
from solouvm.providers import SshTransport

if TYPE_CHECKING:
    from solouvm.config.schema import Config

_LOCK_PATH = Path(tempfile.gettempdir()) / f"solouvm-spyglass-{os.getuid()}.lock"
_OP_TIMEOUT = 30
_SOURCE_SUFFIXES = {".sv", ".v"}
_HEADER_SUFFIXES = {".svh", ".vh"}
_SEVERITIES = {
    "fatal": "error",
    "error": "error",
    "synthesiserror": "error",
    "warning": "warning",
    "info": "info",
}
_REPORT_ROW = re.compile(
    r"^\s*\[\d+\]\s+(?P<rule>\S+)\s+(?:\S+\s+)?"
    r"(?P<severity>Fatal|Error|SynthesisError|Warning|Info)\s+"
    r"(?P<file>.+?)\s+(?P<line>\d+)\s+\d+(?:\s+(?P<message>.*))?$",
    re.IGNORECASE,
)
_LICENSE_FAILURE = re.compile(
    r"flexnet licensing error|licensed number of users already reached|"
    r"\b(?:failed|unable|cannot|could not|no valid|no available)\b.{0,80}\blicen[cs]e|"
    r"\blicen[cs]e\b.{0,80}\b(?:error|fail\w*|denied|unavailable|not available|not found)\b",
    re.IGNORECASE,
)
_RUN_REMOTE = """\
set -e
umask 077
directory=$1
report=$2
export SPYGLASS_HOME=$3
shift 3
trap 'rm -rf -- "$directory"' EXIT
cd -- "$directory"
tar -xzf inputs.tar.gz
mkdir -p work
status=0
flock -n -E 75 "/tmp/solouvm-spyglass-$(id -u).lock" timeout --kill-after=5s "$@" >&2 ||
    status=$?
case "$status" in
    75|124|137) exit "$status" ;;
esac
if [ ! -r "$report" ]; then
    printf 'SpyGlass report missing: %s (tool exit %s)\\n' "$report" "$status" >&2
    exit 74
fi
cat -- "$report"
exit "$status"
"""


@dataclass(frozen=True)
class _SpyGlassDiagnostic(_LinterDiagnostic):
    def to_dict(self) -> dict[str, object]:
        return {**super().to_dict(), "rule": self.rule}


class SpyGlassResult(LinterResult):
    def to_dict(self) -> dict[str, object]:
        return {
            **super().to_dict(),
            "infos": sum(diag.severity == "info" for diag in self.diagnostics),
        }


def parse_report(report: str) -> list[CheckDiagnostic]:
    diagnostics: list[CheckDiagnostic] = []
    for text in report.splitlines():
        match = _REPORT_ROW.match(text)
        if match is None:
            continue
        file = PurePosixPath(match["file"])
        if file.is_absolute():
            continue
        diagnostics.append(
            _SpyGlassDiagnostic(
                file=file.as_posix(),
                line=int(match["line"]),
                col=0,
                severity=_SEVERITIES[match["severity"].casefold()],
                message=match["message"] or "",
                linter="spyglass",
                rule=match["rule"],
            )
        )
    return diagnostics


def _rtl_inputs(config: Config) -> tuple[list[str], list[str]]:
    root = config.root.resolve()
    rtl = root / "rtl"
    scope = [PurePosixPath(pattern).parts for pattern in config.check.spyglass.scope]
    excludes = [_expand_if_needed(pattern) for pattern in config.check.exclude]
    sources, headers = [], []
    for path in sorted(rtl.rglob("*")):
        suffix = path.suffix.lower()
        if suffix not in _SOURCE_SUFFIXES | _HEADER_SUFFIXES or not path.is_file():
            continue
        relative = path.relative_to(root)
        resolved = path.resolve()
        if (
            not resolved.is_relative_to(rtl)
            or ".solouvm" in relative.parts
            or ".solouvm" in resolved.relative_to(rtl).parts
            or not any(_matches_glob(relative.parts, pattern) for pattern in scope)
            or _is_excluded(relative.as_posix(), excludes)
            or _is_excluded(resolved.relative_to(root).as_posix(), excludes)
        ):
            continue
        (sources if suffix in _SOURCE_SUFFIXES else headers).append(relative.as_posix())
    return sources, headers


def _input_archive(config: Config, directory: str, sources: list[str], headers: list[str]) -> bytes:
    sourcelist = "\n".join(
        json.dumps(path, ensure_ascii=False) if re.search(r'[\s"\\]', path) else path
        for path in sources
    )
    project = [
        "read_file -type sourcelist ./files.f",
        "set_option enableSV yes",
        "set_option language_mode mixed",
        f"set_option projectwdir {directory}/work",
    ]
    if config.check.spyglass.top is not None:
        project.append(f"set_option top {{{config.check.spyglass.top}}}")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", dereference=True) as archive:
        for name, text in (("files.f", sourcelist), ("lint.prj", "\n".join(project))):
            content = (text + "\n").encode()
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        for path in [*sources, *headers]:
            archive.add(config.root / path, arcname=path, recursive=False)
    return buffer.getvalue()


def _remote_error(message: str) -> InfraError:
    return InfraError(message, code="CHECK_UNAVAILABLE")


def _remote_check(config: Config, sources: list[str], headers: list[str]) -> list[CheckDiagnostic]:
    settings = config.check.spyglass
    transport = SshTransport(host=settings.host, workdir="/tmp")
    prefix = f"/tmp/solouvm-spyglass-{uuid4().hex}-"
    rc, stdout, stderr = transport.exec_capture(
        ["mktemp", "-d", f"{prefix}XXXXXX"], check=False, timeout=_OP_TIMEOUT
    )
    if rc:
        detail = stderr.strip() or stdout.strip() or f"exit {rc}"
        raise _remote_error(f"could not create an SSH work directory on {settings.host}: {detail}")
    directories = stdout.strip().splitlines()
    if not directories or not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9]{6}", directories[-1]):
        raise _remote_error(f"unexpected mktemp output from {settings.host}")
    directory = directories[-1]
    report = f"work/lint/{settings.goal}/spyglass_reports/moresimple.rpt"
    try:
        transport.put(
            f"{directory}/inputs.tar.gz", _input_archive(config, directory, sources, headers)
        )
        rc, stdout, stderr = transport.exec_capture(
            [
                "bash",
                "-lc",
                _RUN_REMOTE,
                "solouvm-spyglass",
                directory,
                report,
                settings.home,
                f"{settings.timeout_s}s",
                str(PurePosixPath(settings.home) / "bin/spyglass"),
                "-project",
                "lint.prj",
                "-goal",
                settings.goal,
                "-batch",
                *settings.args,
            ],
            cwd=directory,
            check=False,
            timeout=settings.timeout_s + _OP_TIMEOUT,
        )
    finally:
        with suppress(InfraError):
            transport.exec(["rm", "-rf", "--", directory], check=False, timeout=_OP_TIMEOUT)

    if rc == 75:
        raise _remote_error("另一个 SpyGlass 检查在跑")
    if rc in (124, 137):
        raise _remote_error(f"SpyGlass timed out after {settings.timeout_s}s")
    details = stderr.strip().splitlines()
    detail = details[-1] if details else f"exit {rc}"
    if rc == 255:
        raise _remote_error(f"SSH to {settings.host} failed: {detail}")
    diagnostics = parse_report(stdout)
    if rc:
        license_error = next(
            (line.strip() for line in details if _LICENSE_FAILURE.search(line)), ""
        )
        if license_error:
            raise _remote_error(f"SpyGlass license checkout failed: {license_error}")
        if rc == 74 or not any(diag.severity == "error" for diag in diagnostics):
            raise _remote_error(f"SpyGlass failed on {settings.host}: {detail}")
    return diagnostics


def run_spyglass(config: Config) -> SpyGlassResult:
    result = SpyGlassResult()
    try:
        sources, headers = _rtl_inputs(config)
        if not sources:
            return result
        with _LOCK_PATH.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _remote_error("另一个 SpyGlass 检查在跑") from None
            result.diagnostics = _remote_check(config, sources, headers)
    except (InfraError, OSError, tarfile.TarError) as exc:
        result.diagnostics = [CheckDiagnostic("", 0, 0, "error", str(exc), linter="spyglass")]

    entries = [entry for entry in config.check.ignore if entry["linter"] == "spyglass"]
    if entries:
        _filter_ignored("spyglass", result, entries)
    return result
