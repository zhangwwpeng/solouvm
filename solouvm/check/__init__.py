"""Fast compile checks (``solouvm check``): the slang layer (E-01..E-03, E-09)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from solouvm.check.slang import (
    VALID_FORMATS,
    CheckDiagnostic,
    CheckResult,
    format_check_result,
    generate_check_dotf,
    resolve_check_where,
    run_slang,
)
from solouvm.errors import ConfigError

if TYPE_CHECKING:
    from solouvm.collect.files import FileList
    from solouvm.config.schema import Config
    from solouvm.providers.base import Provider

__all__ = [
    "CheckDiagnostic",
    "CheckResult",
    "format_check_result",
    "generate_check_dotf",
    "resolve_check_where",
    "run_check",
    "run_slang",
]


def run_check(
    *,
    config: Config,
    files: FileList,
    provider: Provider,
    where: str | None = None,
    fmt: str = "text",
) -> tuple[CheckResult, int]:
    """Run the ``slang`` fast-compile check and return ``(CheckResult, exit_code)``.

    Raises ``InfraError`` (exit code 2) when setup fails or ``slang`` cannot execute.
    """
    if fmt not in VALID_FORMATS:
        raise ConfigError(
            f"unsupported check format {fmt!r}; expected one of: text, gcc, json",
            code="CFG_INVALID",
        )

    if not config.check.enabled:
        return CheckResult(
            skipped=True,
            skip_reason=config.check.reason or "disabled",
            sim=config.active_simulator,
        ), 0

    from solouvm.gen.pkg import package_files

    result = run_slang(
        config=config,
        files=package_files(config, files, local=True),
        provider=provider,
        where=where,
        log_to_stderr=fmt != "text",
    )
    return result, (0 if result.ok else 1)
