"""solouvm: a runner for SystemVerilog/UVM regressions."""

from solouvm._version import __version__
from solouvm.config.pkg import use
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
from solouvm.runtime import current_backend, current_simulator
from solouvm.testplan import Testpoint
from solouvm.ui import echo, error, info, warn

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
    "Testpoint",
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
