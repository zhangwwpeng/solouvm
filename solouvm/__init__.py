"""solouvm: a runner for SystemVerilog/UVM regressions."""

from solouvm.model import (
    Bug,
    Case,
    Checks,
    Expect,
    Log,
    Note,
    Result,
    Stage,
    Suite,
    Todo,
    Triage,
    Waiver,
)
from solouvm.ui import echo, error, info, warn
from solouvm.runtime import current_backend, current_simulator
from solouvm.config.pkg import use

__version__ = "0.1.0"

__all__ = [
    "Bug",
    "Case",
    "Checks",
    "Expect",
    "Log",
    "Note",
    "Result",
    "Stage",
    "Suite",
    "Todo",
    "Triage",
    "Waiver",
    "__version__",
    "current_backend",
    "current_simulator",
    "echo",
    "error",
    "info",
    "use",
    "warn",
]
