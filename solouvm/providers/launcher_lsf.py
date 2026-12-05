"""LSF launcher injecting ``bsub -K`` via ``SUBMIT`` and cancelling via ``bkill``."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from solouvm.errors import ConfigError
from solouvm.gen.shell import check_no_newlines, make_escape
from solouvm.providers.base import Transport

if TYPE_CHECKING:
    from solouvm.model import Plan

__all__ = ["LsfLauncher"]


class LsfLauncher:
    """Launcher submitting each Make target synchronously through ``bsub -K``."""

    kind: str = "lsf"

    def __init__(
        self,
        queue: str | None = None,
        resources: str | None = None,
        extra: Sequence[str] = (),
    ) -> None:
        self.queue: str | None = (
            check_no_newlines(queue, field="launcher.queue") if queue is not None else None
        )
        self.resources: str | None = (
            check_no_newlines(resources, field="launcher.resources")
            if resources is not None
            else None
        )
        self.extra: tuple[str, ...] = tuple(
            check_no_newlines(str(arg), field="launcher.extra") for arg in extra
        )

    def _submit_options(self) -> list[str]:
        parts = []
        if self.queue:
            parts.extend(["-q", self.queue])
        if self.resources:
            parts.extend(["-R", self.resources])
        parts.extend(self.extra)
        return parts

    def submit_argv(self, job_name: str, command: str) -> list[str]:
        """Use the regression submission flags for one synchronous diagnostic job."""
        return ["bsub", "-K", *self._submit_options(), "-J", job_name, command]

    def make_vars(self, plan: Plan) -> dict[str, str]:
        """Build ``SUBMIT`` variable assigning ``bsub -K`` flags and per-job ``-J`` name."""
        run_id = check_no_newlines(plan.run_id, field="plan.run_id")
        if "'" in run_id:
            raise ConfigError(
                f"plan.run_id cannot contain single quotes: {run_id!r}",
                code="CFG_INVALID",
            )
        run_id_make = run_id.replace("$", "$$")
        parts = ["bsub", "-K", *(make_escape(opt) for opt in self._submit_options())]
        # Single-quoted for shell, with $(notdir $@) expanded per target by Make.
        parts.extend(["-J", f"'solouvm_{run_id_make}_$(notdir $@)'"])
        return {"SUBMIT": " ".join(parts)}

    def jobs(self, requested: int) -> int:
        """Return requested concurrency; ``make -j`` bounds active ``bsub -K`` jobs."""
        return requested

    def stop(self, transport: Transport, run_id: str) -> None:
        """Cancel all LSF jobs belonging to ``run_id`` via ``bkill -J``."""
        clean_id = check_no_newlines(run_id, field="run_id")
        transport.exec(["bkill", "-J", f"solouvm_{clean_id}_*"], cwd=".", check=False)
