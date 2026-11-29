from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from solouvm.backends.base import Backend, SimulatorProfile
from solouvm.errors import ConfigError

_profile: SimulatorProfile | None = None
_loading_file: str | None = None
_entry_lock = threading.Lock()


def current_profile() -> SimulatorProfile:
    if _loading_file is not None:
        raise ConfigError(
            f"cannot read the active simulator while loading {_loading_file}; "
            "move the read into files()/cases()/hooks",
            file=_loading_file,
        )
    profile = _profile
    if profile is None:
        raise ConfigError("no active simulator in this runtime")
    return profile


def current_simulator() -> str:
    return current_profile().name


def current_backend() -> Backend:
    return current_profile().backend


def bind(profile: SimulatorProfile) -> None:
    global _profile
    if _profile is not None or _loading_file is not None:
        raise ConfigError("cannot bind a simulator in this runtime state")
    _profile = profile


def reset() -> None:
    global _profile, _loading_file
    _profile = None
    _loading_file = None


@contextmanager
def loading_config(file: str) -> Iterator[None]:
    global _loading_file
    if _profile is not None or _loading_file is not None:
        raise ConfigError("cannot load configuration while a simulator is already selected")
    _loading_file = file
    try:
        yield
    finally:
        _loading_file = None


@contextmanager
def use_simulator(profile: SimulatorProfile) -> Iterator[None]:
    global _profile
    if threading.current_thread() is not threading.main_thread():
        raise ConfigError("use_simulator must run in the main thread")
    previous = current_profile()
    _profile = profile
    try:
        yield
    finally:
        if _profile is profile:
            _profile = previous


@contextmanager
def simulator_context(profile: SimulatorProfile) -> Iterator[None]:
    """Select a simulator for a library operation, restoring its caller's state."""
    if _profile is not None:
        with use_simulator(profile):
            yield
        return
    if threading.current_thread() is not threading.main_thread():
        raise ConfigError("simulator_context must run in the main thread")
    if _loading_file is not None:
        current_profile()
    bind(profile)
    try:
        yield
    finally:
        reset()


@contextmanager
def command_scope() -> Iterator[None]:
    if not _entry_lock.acquire(blocking=False):
        raise ConfigError("another solouvm command is already active in this process")
    try:
        yield
    finally:
        reset()
        _entry_lock.release()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset)
