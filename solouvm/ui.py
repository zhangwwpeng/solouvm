"""Terminal UI and output formatting; sole entry point for vendored ``rich`` (N-02, N-22, Z-07)."""

from __future__ import annotations

import contextlib
import math
import os
import re
import shlex
import sys
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

_VENDOR = Path(__file__).parent / "_vendor"


def _load_vendor() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    """Load Rich components from ``_vendor/rich`` if present."""
    if not (_VENDOR / "rich").is_dir():
        return (None,) * 7
    vendor_str = str(_VENDOR)
    if vendor_str not in sys.path:
        sys.path.insert(0, vendor_str)
    try:
        from rich.console import Console as rich_console
        from rich.console import Group as rich_group
        from rich.live import Live as rich_live
        from rich.rule import Rule as rich_rule
        from rich.spinner import Spinner as rich_spinner
        from rich.table import Table as rich_table
        from rich.text import Text as rich_text
    except ImportError:
        return (None,) * 7
    return (
        rich_console,
        rich_table,
        rich_group,
        rich_live,
        rich_rule,
        rich_spinner,
        rich_text,
    )


Console, Table, _Group, _Live, _Rule, _Spinner, _Text = _load_vendor()


@dataclass
class _UIState:
    json_mode: bool = False
    quiet: bool = False
    verbose: int = 0
    log_file: Path | None = None
    limit: int = 50
    console: Any = None
    err_console: Any = None
    active_live: LiveRunner | None = None
    echo_stream: Any = None
    echo_source: str | None = None
    traced_commands: set[str] = field(default_factory=set)


_state = _UIState()
_MAX_STAGE_TAIL_LINES = 25
_STAGE_VIEW_HEIGHT = 5
_STAGE_DISPLAY_NAMES: dict[str, str] = {
    "gen": "Generate",
    "push": "Sync",
    "build": "Compile",
    "run": "Simulate",
    "judge": "Judge",
}
_STAGE_NAME_WIDTH = 8
_STAGE_DETAIL_WIDTH = 34
_TAG_WIDTH = len("[error]") + 1
_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_LEVEL_PREFIX_RE = re.compile(r"^\[(?:info|warn|error|cmd|hook)\](?:\s|$)")
_TAG_STYLES: dict[str, str] = {
    "info": "bold cyan",
    "warn": "bold yellow",
    "error": "bold red",
    "cmd": "dim",
    "hook": "bold yellow",
}

__all__ = [
    "Console",
    "LiveRunner",
    "Table",
    "command_log",
    "compact_table",
    "echo",
    "error",
    "format_kv",
    "format_table",
    "get_limit",
    "get_log_file",
    "hook_notice",
    "info",
    "is_json_mode",
    "is_quiet",
    "is_tty",
    "live_runner",
    "log_child_output",
    "print_run_summary",
    "raw",
    "reload_vendor",
    "reset",
    "set_log_file",
    "setup",
    "stage_done",
    "stage_info",
    "stage_start",
    "status_line",
    "summary",
    "table",
    "use_rich",
    "verbosity",
    "warn",
    "warning",
    "wrap_prefixed",
]


def reload_vendor() -> None:
    """Reload vendored ``rich`` classes or fall back to ``None`` when absent."""
    console_cls, table_cls, group_cls, live_cls, rule_cls, spinner_cls, text_cls = _load_vendor()
    module_ns = globals()
    module_ns["Console"] = console_cls
    module_ns["Table"] = table_cls
    module_ns["_Group"] = group_cls
    module_ns["_Live"] = live_cls
    module_ns["_Rule"] = rule_cls
    module_ns["_Spinner"] = spinner_cls
    module_ns["_Text"] = text_cls
    _state.console = None
    _state.err_console = None


class LiveRunner:
    """Context manager pinning an auto-refreshing footer above streaming logs in TTY mode."""

    def __init__(self, initial_status: str = "") -> None:
        self._status = initial_status
        self._stage_tag = ""
        self._dirty = False
        self._lock = threading.Lock()
        self._active = False
        self._fixed_view = False
        self._in_stage = False
        self._stage_header: tuple[str, str, str] | None = None
        self._stage_lines: deque[tuple[str, str, str]] = deque(maxlen=_MAX_STAGE_TAIL_LINES)
        self._started_at = time.monotonic()
        self._live: Any = None
        self._prev_live: LiveRunner | None = None
        self._delegate: LiveRunner | None = None

    @property
    def is_live(self) -> bool:
        """Return True when a Rich ``Live`` footer is currently active."""
        if self._delegate is not None:
            return self._delegate.is_live
        return self._live is not None

    @property
    def is_collapsible_stage(self) -> bool:
        """Return True when an interactive stage viewport should collapse on completion."""
        if self._delegate is not None:
            return self._delegate.is_collapsible_stage
        with self._lock:
            return self._live is not None and self._in_stage and _state.verbose == 0

    def set_stage(
        self,
        stage: str,
        *,
        index: int | None = None,
        total: int | None = None,
    ) -> None:
        """Set the active pipeline stage label displayed on the pinned footer."""
        if self._delegate is not None:
            self._delegate.set_stage(stage, index=index, total=total)
            return
        new_tag = _format_stage_tag(stage, index=index, total=total)
        with self._lock:
            if new_tag != self._stage_tag:
                self._stage_tag = new_tag
                self._dirty = True

    def begin_stage(
        self,
        stage: str,
        detail: str = "",
        *,
        index: int | None = None,
        total: int | None = None,
    ) -> bool:
        """Start a stage viewport inside the Live area; return True if collapsible."""
        if self._delegate is not None:
            return self._delegate.begin_stage(stage, detail, index=index, total=total)
        idx_tag, stage_col = _format_stage_cols(stage, index=index, total=total)
        new_tag = _format_stage_tag(stage, index=index, total=total)
        with self._lock:
            self._stage_tag = new_tag
            self._status = detail or stage
            self._dirty = False
            live = self._live
            collapsible = live is not None and _state.verbose == 0
            if collapsible:
                self._fixed_view = True
                self._in_stage = True
                self._stage_header = (idx_tag, stage_col, detail)
                self._stage_lines.clear()
            else:
                self._in_stage = False
                self._stage_header = None
                self._stage_lines.clear()
        if live is not None:
            live.refresh()
        return collapsible

    def add_stage_entries(self, entries: Sequence[tuple[str, str, str]]) -> None:
        """Append styled/plain log entries to the active collapsible stage viewport."""
        if self._delegate is not None:
            self._delegate.add_stage_entries(entries)
            return
        if not entries:
            return
        with self._lock:
            self._stage_lines.extend(entries)
            live = self._live
        if live is not None:
            live.refresh()

    def end_stage(
        self,
        summary_renderable: Any,
        *,
        ok: bool,
        is_final: bool = False,
    ) -> bool:
        """Collapse the live stage viewport into a single permanent summary line."""
        if self._delegate is not None:
            return self._delegate.end_stage(summary_renderable, ok=ok, is_final=is_final)
        with self._lock:
            live = self._live
            if live is None or not self._in_stage:
                return False
            header = self._stage_header
            tail = list(self._stage_lines)
            self._in_stage = False
            self._stage_header = None
            self._stage_lines.clear()
            if is_final:
                self._fixed_view = False

        # Refresh first so Rich clears/updates the viewport cleanly at its current height
        # before printing permanent failure tail lines and the collapsed summary above it.
        with contextlib.suppress(OSError):
            live.refresh()
        permanent: list[Any] = []
        if not ok and (header is not None or tail):
            if header is not None and _Text is not None:
                h_idx, h_col, h_detail = header
                lines = _stage_lines("error", h_idx, h_col, h_detail)
                permanent.append(_render_stage_lines("error", h_idx, h_col, lines))
            for p_style, prefix, text in tail:
                if _Text is not None:
                    margin = "  │ "
                    line = _wrap_tagged(f"{margin}{prefix}", text) if prefix else f"{margin}{text}"
                    ltxt = _Text(line)
                    ltxt.stylize("dim", 0, len(margin))
                    if prefix:
                        ltxt.stylize(p_style, len(margin), len(margin) + len(prefix.rstrip()))
                    permanent.append(ltxt)
                else:
                    permanent.append(f"  | {prefix}{text}")
        permanent.append(summary_renderable)
        with contextlib.suppress(OSError):
            self._print_locked(*permanent)
        return True

    def _render_footer(self) -> Any:
        with self._lock:
            if not self._active:
                return ""
            fixed_view = self._fixed_view
            in_stage = self._in_stage
            header = self._stage_header
            lines_snap = list(self._stage_lines)
            stage_tag = self._stage_tag
            status = self._status
            live = self._live
            started_at = self._started_at

        renderables: list[Any] = []
        if fixed_view:
            console_h = getattr(getattr(live, "console", None), "height", 24) or 24
            view_rows = max(1, min(_STAGE_VIEW_HEIGHT, console_h - 8))
            if in_stage and header is not None:
                h_idx, h_col, h_detail = header
                htxt = _Text(no_wrap=True, overflow="ellipsis")
                htxt.append(_tag_prefix("info"), style=_TAG_STYLES["info"])
                if h_idx:
                    htxt.append(f"{h_idx} ", style="bold cyan")
                if h_col:
                    htxt.append(h_col, style="bold")
                if h_detail:
                    htxt.append(f"  {h_detail}")
                htxt.truncate(_MAX_LINE_WIDTH, overflow="ellipsis")
                renderables.append(htxt)
            else:
                renderables.append(_Text(""))

            if in_stage:
                visible = lines_snap[-view_rows:]
                used_rows = len(visible)
                for p_style, prefix, text in visible:
                    ltxt = _Text(no_wrap=True, overflow="ellipsis")
                    ltxt.append("  │ ", style="dim")
                    if prefix:
                        ltxt.append(prefix, style=p_style)
                    ltxt.append(text)
                    if prefix:
                        ltxt.truncate(_MAX_LINE_WIDTH, overflow="ellipsis")
                    renderables.append(ltxt)
                pad_rows = view_rows - used_rows
            else:
                pad_rows = view_rows
            for _ in range(max(0, pad_rows)):
                renderables.append(_Text(""))

        now = time.monotonic()
        elapsed = f"{now - started_at:.1f}s"
        frame = _SPINNER_FRAMES[int((now - started_at) * 10) % len(_SPINNER_FRAMES)]
        body = f"{stage_tag}  {status}".strip() if stage_tag else (status or "running")
        footer_line = _Text(no_wrap=True, overflow="ellipsis")
        footer_line.append(f"{frame} ", style="cyan")
        footer_line.append(f"{body} | {elapsed}", style="bold cyan")
        renderables.append(_Rule(style="dim"))
        renderables.append(footer_line)
        return _Group(*renderables)

    def __enter__(self) -> LiveRunner:  # noqa: PYI034
        if _state.active_live is not None:
            self._delegate = _state.active_live
            if self._status:
                self._delegate.update(self._status)
            return self
        self._started_at = time.monotonic()
        if (
            use_rich()
            and not _state.quiet
            and Console is not None
            and _Live is not None
            and _Text is not None
            and _Rule is not None
            and _Group is not None
        ):
            live_console = Console(file=sys.stdout, highlight=False)
            live = _Live(
                console=live_console,
                get_renderable=self._render_footer,
                refresh_per_second=8,
                transient=True,
                redirect_stdout=False,
                redirect_stderr=False,
            )
            self._active = True
            self._live = live
            self._prev_live = _state.active_live
            _state.active_live = self
            try:
                live.start(refresh=True)
            except BaseException:
                _state.active_live = self._prev_live
                self._prev_live = None
                self._live = None
                self._active = False
                raise
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._delegate is not None:
            self._delegate = None
            return
        with self._lock:
            live = self._live
            prev = self._prev_live
            self._prev_live = None
            self._fixed_view = False
            self._in_stage = False
            self._stage_header = None
            self._stage_lines.clear()
        if _state.active_live is self:
            _state.active_live = prev
        try:
            if live is not None:
                with contextlib.suppress(OSError):
                    live.stop()
        finally:
            with self._lock:
                self._live = None
                self._active = False

    def update(self, status: str) -> None:
        """Update the pinned footer status text and trigger a refresh when live."""
        if self._delegate is not None:
            self._delegate.update(status)
            return
        with self._lock:
            if status == self._status and not self._dirty:
                return
            self._status = status
            self._dirty = False
            live = self._live
        if live is not None:
            live.refresh()

    def log_batch(self, lines: Sequence[str]) -> None:
        """Print multiple log lines into the stage viewport or live console."""
        if self._delegate is not None:
            self._delegate.log_batch(lines)
            return
        if _state.json_mode or _state.quiet or not lines:
            return
        if self.is_collapsible_stage:
            self.add_stage_entries([("", "", line) for line in lines])
            return
        if self._print_locked(*lines):
            return
        for line in lines:
            print(line)

    def _print_locked(self, *renderables: Any) -> bool:
        """Print one or more renderables under the Rich Live lock.

        The lock order is ``live._lock -> console._lock``. Do not acquire
        ``LiveRunner._lock`` here: the refresh thread already holds ``live._lock``
        before calling back into the runner.
        """
        live = self._live
        if live is None:
            return False
        with live._lock:
            for renderable in renderables:
                live.console.print(renderable, markup=False, highlight=False)
        return True

    def log(self, line: str) -> None:
        """Print one log line above the footer (or to plain stdout outside Rich TTY)."""
        self.log_batch((line,))

    def print_permanent(self, lines: Sequence[str], *, source: str = "") -> None:
        """Print lines permanently above any active stage viewport without folding them."""
        if self._delegate is not None:
            self._delegate.print_permanent(lines, source=source)
            return
        if _state.json_mode or _state.quiet or not lines:
            return
        with self._lock:
            live = self._live
        if live is not None:
            with live._lock:
                _print_echo_lines(live.console, lines, source=source)
        else:
            stream = _state.echo_stream
            out = stream if stream is not None else sys.stdout
            _print_echo_lines(None, lines, source=source, stream=out)


def live_runner(initial_status: str = "") -> LiveRunner:
    """Create a :class:`LiveRunner` for live log streaming and bottom status updates."""
    return LiveRunner(initial_status=initial_status)


def _format_stage_cols(
    stage: str,
    *,
    index: int | None = None,
    total: int | None = None,
) -> tuple[str, str]:
    _ = (index, total)
    label = _STAGE_DISPLAY_NAMES.get(stage, stage)
    stage_col = f"{label:<{_STAGE_NAME_WIDTH}}" if label else ""
    return "", stage_col


def _format_stage_tag(
    stage: str,
    *,
    index: int | None = None,
    total: int | None = None,
) -> str:
    idx_tag, stage_col = _format_stage_cols(stage, index=index, total=total)
    if idx_tag and stage_col:
        return f"{idx_tag} {stage_col}"
    return idx_tag or stage_col


def _fmt_aligned_dur(duration_s: float | None) -> str:
    if duration_s is None:
        return ""
    return f"{duration_s:6.2f}s"


def _fmt_dur(duration_s: float | None) -> str:
    if duration_s is None:
        return ""
    if duration_s < 1.0:
        return f" ({duration_s:.2f}s)"
    return f" ({duration_s:.1f}s)"


def _print_rich_or_plain(plain_text: str, rich_builder: Callable[[], Any]) -> None:
    active = _state.active_live
    if active is not None and _Text is not None and active._print_locked(rich_builder()):
        return
    if use_rich() and _Text is not None:
        _get_console().print(rich_builder())
    else:
        stream = _state.echo_stream
        print(plain_text, file=stream if stream is not None else sys.stdout)


@contextlib.contextmanager
def echo_stream_scope(stream: Any, *, source: str | None = None) -> Iterator[None]:
    """Temporarily bind fallback stream and source label for :func:`echo` and hook logs."""
    prev_stream = _state.echo_stream
    prev_source = _state.echo_source
    _state.echo_stream = stream
    _state.echo_source = source
    try:
        yield
    finally:
        _state.echo_stream = prev_stream
        _state.echo_source = prev_source


def _infer_caller_source() -> str:
    skip_files = {
        Path(__file__).resolve(),
        (Path(__file__).parent / "hooks.py").resolve(),
    }
    cwd = Path.cwd().resolve()
    frame: Any = sys._getframe(1)
    for _ in range(8):
        raw_name = frame.f_code.co_filename
        if raw_name and not raw_name.startswith("<"):
            try:
                resolved = Path(raw_name).resolve()
            except OSError:
                resolved = None
            if resolved is not None and resolved not in skip_files:
                try:
                    return str(resolved.relative_to(cwd))
                except ValueError:
                    return resolved.name
        if frame.f_back is None:
            break
        frame = frame.f_back
    return ""


def _print_echo_lines(con: Any, lines: Sequence[str], *, source: str, stream: Any = None) -> None:
    for line in lines:
        label = f"[{source}]" if source else ""
        message = f"{label} {line}".rstrip() if label else line
        style, prefix, body = _split_tagged("info", message, parse_tag=not source)
        wrapped = _wrap_tagged(prefix, body)
        if con is not None and _Text is not None:
            text = _render_tagged(wrapped, prefix, style)
            if label:
                text.stylize("cyan", len(prefix), len(prefix) + len(label))
            con.print(text)
        elif con is not None:
            con.print(wrapped, markup=False, highlight=False)
        else:
            print(wrapped, file=stream)


def echo(message: str, *, source: str | None = None) -> None:
    """Print a persistent user message tagged with its source script path."""
    if _state.json_mode or _state.quiet:
        return
    eff_source = (
        source
        if source is not None
        else (_state.echo_source if _state.echo_source is not None else _infer_caller_source())
    )
    text = str(message)
    lines = text.splitlines() or [""]
    active = _state.active_live
    if active is not None and active.is_live:
        active.print_permanent(lines, source=eff_source)
        return
    if use_rich():
        _print_echo_lines(_get_console(), lines, source=eff_source)
    else:
        stream = _state.echo_stream
        out = stream if stream is not None else sys.stdout
        _print_echo_lines(None, lines, source=eff_source, stream=out)


def _child_output_lines(text: str) -> list[str]:
    """Normalize ``\\r`` progress refreshes and drop empty child-output lines."""
    lines: list[str] = []
    for raw_line in str(text).replace("\r\n", "\n").split("\n"):
        line = raw_line.split("\r")[-1]
        if line.strip():
            lines.append(line)
    return lines


def log_child_output(text: str, *, source: str = "exec") -> None:
    """Show captured child-process output through the active UI channel."""
    if _state.json_mode or _state.quiet:
        return
    lines = _child_output_lines(text)
    if not lines:
        return
    active = _state.active_live
    if active is not None and active.is_collapsible_stage:
        active.log_batch(lines)
        return
    if active is not None and active.is_live:
        echo("\n".join(lines), source=source)
        return
    for line in lines:
        info(line)


def stage_start(
    stage: str,
    detail: str = "",
    *,
    index: int | None = None,
    total: int | None = None,
) -> None:
    """Announce transition into a pipeline stage and update the live footer."""
    handled = False
    active = _state.active_live
    if active is not None:
        handled = active.begin_stage(stage, detail, index=index, total=total)
    if _state.json_mode or _state.quiet or handled:
        return
    idx_tag, stage_col = _format_stage_cols(stage, index=index, total=total)
    lines = _stage_lines("info", idx_tag, stage_col, detail)
    _print_rich_or_plain(lines, lambda: _render_stage_lines("info", idx_tag, stage_col, lines))


def _stage_lines(tag: str, idx_tag: str, stage_col: str, body: str) -> str:
    index = f"{idx_tag} " if idx_tag else ""
    prefix = f"{_tag_prefix(tag)}{index}{stage_col}  "
    return _wrap_tagged(prefix, body)


def _render_stage_lines(
    tag: str,
    idx_tag: str,
    stage_col: str,
    lines: str,
    duration: str = "",
) -> Any:
    prefix = _tag_prefix(tag)
    end = len(prefix) + (len(idx_tag) + 1 if idx_tag else 0)
    txt = _render_tagged(lines, prefix, _TAG_STYLES[tag])
    if idx_tag:
        txt.stylize(_TAG_STYLES[tag], len(prefix), end)
    if stage_col:
        txt.stylize("bold", end, end + len(stage_col.rstrip()))
    if duration:
        txt.stylize("dim", len(lines) - len(duration.lstrip()), len(lines))
    return txt


def stage_done(
    stage: str,
    detail: str = "",
    *,
    index: int | None = None,
    total: int | None = None,
    ok: bool = True,
    duration_s: float | None = None,
) -> None:
    """Announce completion of a pipeline stage above the live footer."""
    if _state.json_mode or _state.quiet:
        return
    idx_tag, stage_col = _format_stage_cols(stage, index=index, total=total)
    msg = detail or ("done" if ok else "failed")
    msg_col = f"{msg:<{_STAGE_DETAIL_WIDTH}}" if len(msg) <= _STAGE_DETAIL_WIDTH else f"{msg}  "
    dur_col = _fmt_aligned_dur(duration_s)
    tag = "info" if ok else "error"
    dur_part = f"  {dur_col}" if dur_col else ""
    plain = _stage_lines(tag, idx_tag, stage_col, f"{msg_col}{dur_part}")

    def _build() -> Any:
        return _render_stage_lines(tag, idx_tag, stage_col, plain, dur_col)

    is_final = index is not None and total is not None and index >= total
    active = _state.active_live
    if (
        active is not None
        and _Text is not None
        and active.end_stage(_build(), ok=ok, is_final=is_final)
    ):
        return
    _print_rich_or_plain(plain, _build)


def stage_info(
    stage: str,
    detail: str,
    *,
    ok: bool = True,
    duration_s: float | None = None,
    persist: bool = False,
) -> None:
    """Emit a stage-aligned sub-status line (e.g. build cache/finish or job status).

    ``persist=True`` skips the collapsible stage viewport so the line is printed
    above it and survives the viewport collapsing.
    """
    if _state.json_mode or _state.quiet:
        return
    idx_tag, stage_col = _format_stage_cols(stage)
    tag = "info" if ok else "error"
    dur_col = _fmt_aligned_dur(duration_s)
    if dur_col:
        msg_col = (
            f"{detail:<{_STAGE_DETAIL_WIDTH}}"
            if len(detail) <= _STAGE_DETAIL_WIDTH
            else f"{detail}  "
        )
        dur_part = f"  {dur_col}"
    else:
        msg_col = detail
        dur_part = ""
    detail_col = f"{msg_col}{dur_part}"

    active = _state.active_live
    if not persist and active is not None and active.is_collapsible_stage:
        body = f"{stage_col}  {detail_col}".rstrip()
        active.add_stage_entries([(_TAG_STYLES[tag], _tag_prefix(tag), body)])
        return

    plain = _stage_lines(tag, idx_tag, stage_col, detail_col)
    _print_rich_or_plain(
        plain, lambda: _render_stage_lines(tag, idx_tag, stage_col, plain, dur_col)
    )


def hook_notice(
    phase: str,
    stage: str,
    path: str,
    *,
    status: str = "start",
    detail: str = "",
    duration_s: float | None = None,
) -> None:
    """Emit a hook execution status or log line without disrupting JSON or Rich Live."""
    active = _state.active_live
    if status == "start" and active is not None:
        active.update(f"hook {phase}:{stage}")
    if _state.json_mode or _state.quiet:
        return

    if status == "start":
        prefix_style, body = "bold yellow", f"{phase}:{stage} ({path})"
    elif status == "log":
        prefix_style, body = "dim", f"[{phase}:{stage}] {detail}"
    elif status == "done":
        dur = _fmt_dur(duration_s)
        prefix_style, body = "green", f"{phase}:{stage} ok{dur}"
    else:
        prefix_style, body = "bold red", f"{phase}:{stage} failed: {detail}"
    prefix = _tag_prefix("hook")

    if active is not None and active.is_collapsible_stage:
        active.add_stage_entries([(prefix_style, prefix, body)])
        return

    plain = _wrap_tagged(prefix, body)
    _print_rich_or_plain(plain, lambda: _render_tagged(plain, prefix, prefix_style))


def setup(
    *,
    json_mode: bool = False,
    quiet: bool = False,
    verbose: int = 0,
    log_file: str | Path | None = None,
    limit: int = 50,
) -> None:
    """Configure global UI state for the current command invocation."""
    if limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit}")
    if verbose < 0:
        raise ValueError(f"verbose must be >= 0, got {verbose}")
    _state.json_mode = bool(json_mode)
    _state.quiet = bool(quiet)
    _state.verbose = int(verbose)
    _state.log_file = None if log_file is None else Path(log_file)
    _state.limit = int(limit)
    _state.console = None if (Console is None or _state.json_mode) else Console(highlight=False)
    _state.err_console = None
    _state.traced_commands.clear()


def reset() -> None:
    """Restore default UI state."""
    _state.json_mode = False
    _state.quiet = False
    _state.verbose = 0
    _state.log_file = None
    _state.limit = 50
    _state.console = None
    _state.err_console = None
    _state.active_live = None
    _state.echo_stream = None
    _state.echo_source = None
    _state.traced_commands.clear()


def set_log_file(path: str | Path | None) -> None:
    """Set or clear the debug log path (typically ``.solouvm/solouvm.log``)."""
    _state.log_file = None if path is None else Path(path)


def get_log_file() -> Path | None:
    """Return the configured debug log path, if any."""
    return _state.log_file


def is_tty() -> bool:
    """Return True when ``sys.stdout`` is attached to an interactive terminal."""
    isatty = getattr(sys.stdout, "isatty", None)
    if isatty is None:
        return False
    return bool(isatty())


def is_json_mode() -> bool:
    """Return True when ``--json`` mode is active."""
    return _state.json_mode


def is_quiet() -> bool:
    """Return True when ``--quiet`` mode is active."""
    return _state.quiet


def verbosity() -> int:
    """Return the configured verbosity level (0, 1 for ``-v``, 2+ for ``-vv``)."""
    return _state.verbose


def get_limit() -> int:
    """Return the configured output row limit (``0`` means unlimited)."""
    return _state.limit


def use_rich() -> bool:
    """Return True only when vendored ``rich`` is loaded, non-JSON, and stdout is a TTY."""
    return Console is not None and not _state.json_mode and is_tty()


def _get_console() -> Any:
    if _state.console is None and Console is not None:
        _state.console = Console(highlight=False)
    return _state.console


def _is_stderr_tty() -> bool:
    isatty = getattr(sys.stderr, "isatty", None)
    if isatty is None:
        return False
    return bool(isatty())


def stderr_shares_stdout_tty() -> bool:
    """Return whether stderr is connected directly to the live display terminal."""
    active = _state.active_live
    stdout = active._live.console.file if active is not None and active._live else sys.stdout
    try:
        return os.ttyname(sys.stderr.fileno()) == os.ttyname(stdout.fileno())
    except (AttributeError, OSError, ValueError):
        return False


def _use_rich_stderr() -> bool:
    return Console is not None and not _state.json_mode and _is_stderr_tty()


def _get_err_console() -> Any:
    if Console is None:
        return None
    if _state.err_console is None or getattr(_state.err_console, "file", None) is not sys.stderr:
        _state.err_console = Console(file=sys.stderr, highlight=False)
    return _state.err_console


def _emit_stdout(message: str) -> None:
    active = _state.active_live
    if active is not None and active.is_collapsible_stage:
        active.log(message)
    elif active is not None and active._print_locked(message):
        return
    elif use_rich():
        _get_console().print(message, markup=False, highlight=False)
    else:
        print(message)


def _format_tagged(tag: str, message: str) -> str:
    if _LEVEL_PREFIX_RE.match(message):
        return message
    return f"[{tag}] {message}" if message else f"[{tag}]"


def _tag_prefix(tag: str) -> str:
    return f"[{tag}]".ljust(_TAG_WIDTH)


def _split_tagged(tag: str, message: str, *, parse_tag: bool = True) -> tuple[str, str, str]:
    if parse_tag and _LEVEL_PREFIX_RE.match(message):
        tag_part, rest = message.split("]", 1)
        tag = tag_part[1:]
        message = rest.lstrip(" \t")
    return _TAG_STYLES[tag], _tag_prefix(tag), message


def _wrap_tagged(prefix: str, body: str) -> str:
    indent = " " * _display_width(prefix)
    lines = body.splitlines() or [""]
    return "\n".join(
        line
        for index, text in enumerate(lines)
        for line in wrap_prefixed(prefix if index == 0 else indent, text, cont_indent=indent)
    )


def _render_tagged(text: str, prefix: str, style: str) -> Any:
    renderable = _Text(text)
    renderable.stylize(style, 0, len(prefix.rstrip()))
    return renderable


def _emit_tagged(
    tag: str,
    message: str,
    *,
    style: str | None = None,
    stream: Any = None,
) -> None:
    eff_style, prefix, body = _split_tagged(tag, message)
    if style is not None and not _LEVEL_PREFIX_RE.match(message):
        eff_style = style
    active = _state.active_live
    if active is not None and active.is_collapsible_stage:
        active.add_stage_entries([(eff_style, prefix, body)])
        return
    plain = _wrap_tagged(prefix, body)
    if active is not None and active.is_live:
        renderable = _render_tagged(plain, prefix, eff_style) if _Text is not None else plain
        if active._print_locked(renderable):
            return
    con = _get_console() if use_rich() else None
    if con is not None and _Text is not None:
        con.print(_render_tagged(plain, prefix, eff_style))
    elif con is not None:
        con.print(plain, markup=False, highlight=False)
    else:
        out = (
            stream
            if stream is not None
            else (_state.echo_stream if _state.echo_stream is not None else sys.stdout)
        )
        print(plain, file=out, flush=True)


def _emit_stderr_tagged(tag: str, message: str) -> None:
    text = _format_tagged(tag, message)
    if _state.json_mode:
        print(text, file=sys.stderr, flush=True)
        return

    con = _get_err_console() if _use_rich_stderr() and _Text is not None else None
    active = _state.active_live
    live = (
        active._live
        if con is not None and active is not None and active.is_live and stderr_shares_stdout_tty()
        else None
    )
    with contextlib.ExitStack() as scope:
        if live is not None:
            scope.enter_context(live._lock)
            con.push_render_hook(live)
            scope.callback(con.pop_render_hook)
        for line in text.splitlines() or [""]:
            if _LEVEL_PREFIX_RE.match(line):
                style, prefix, body = _split_tagged(tag, line)
                plain = _wrap_tagged(prefix, body)
            else:
                style, prefix, plain = "", "", _wrap_tagged("", line)
            if con is not None:
                con.print(_render_tagged(plain, prefix, style))
            else:
                print(plain, file=sys.stderr, flush=True)


def _strip_legacy_prefix(message: str, prefixes: tuple[str, ...]) -> str:
    for legacy in prefixes:
        if message.startswith(legacy):
            return message[len(legacy) :].lstrip()
    return message


def raw(message: str, *, respect_quiet: bool = False, stderr: bool = False) -> None:
    """Print raw unprefixed data/tables unless ``--json`` (or optionally ``--quiet``) is active."""
    if _state.json_mode or (respect_quiet and _state.quiet):
        return
    if stderr:
        print(message, file=sys.stderr, flush=True)
    else:
        _emit_stdout(message)


def info(message: str, *, source: str | None = None, stderr: bool = False) -> None:
    """Print an ``[info]`` message unless ``--json`` or ``--quiet`` is active."""
    if _state.json_mode or _state.quiet:
        return
    if stderr:
        _emit_stderr_tagged("info", str(message))
        return
    eff_source = source if source is not None else _state.echo_source
    if eff_source:
        echo(message, source=eff_source)
        return
    _emit_tagged("info", str(message))


def one_line_warning(message: str, *, limit: int = 110) -> str:
    """Collapse a multi-line warning into one line, truncating long details."""
    text = " ".join(str(message).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def status_line(message: str) -> None:
    """Print a progress/status line unless ``--json`` or ``--quiet`` is active."""
    if _state.json_mode or _state.quiet:
        return
    _emit_tagged("info", message)


def summary(message: str) -> None:
    """Print final summary text; shown even in ``--quiet``, suppressed in ``--json``."""
    if _state.json_mode:
        return
    if "\n" in message:
        lines = message.splitlines()
        if not any(_LEVEL_PREFIX_RE.match(line) for line in lines):
            _emit_stdout(message)
            return
        for line in lines:
            if _LEVEL_PREFIX_RE.match(line):
                _emit_tagged("info", line)
            else:
                _emit_stdout(line)
    elif not message.strip():
        _emit_stdout(message)
    else:
        _emit_tagged("info", message)


def warning(message: str, *, source: str | None = None) -> None:
    """Write a ``[warn]`` warning to ``sys.stderr`` so stdout stays clean."""
    msg = str(message)
    eff_source = source if source is not None else _state.echo_source
    if _LEVEL_PREFIX_RE.match(msg):
        text = msg
    else:
        body = _strip_legacy_prefix(msg, ("solouvm: warning:", "warning:"))
        if eff_source:
            lines = body.splitlines() or [""]
            text = "\n".join(
                f"[warn] [{eff_source}] {ln}" if ln else f"[warn] [{eff_source}]" for ln in lines
            )
        else:
            text = f"[warn] {body}" if body else "[warn]"
    _emit_stderr_tagged("warn", text)


warn = warning


def error(message: str, *, source: str | None = None) -> None:
    """Write a formatted ``[error]`` message to ``sys.stderr``."""
    msg = str(message)
    eff_source = source if source is not None else _state.echo_source
    if _LEVEL_PREFIX_RE.match(msg):
        text = msg
    else:
        body = _strip_legacy_prefix(msg, ("solouvm: error:", "error:"))
        if eff_source:
            lines = body.splitlines() or [""]
            text = "\n".join(
                f"[error] [{eff_source}] {ln}" if ln else f"[error] [{eff_source}]" for ln in lines
            )
        else:
            text = f"[error] {body}" if body else "[error]"
    _emit_stderr_tagged("error", text)


def command_log(cmd: str | Sequence[str], *, dedupe: bool = False) -> None:
    """Trace an external command when ``-vv`` (``verbose >= 2``) is active (Z-07).

    ``dedupe`` collapses repeated read-only polling commands (log tails, status
    probes) so a long run does not repeat the same ``[cmd]`` line every poll.
    The ``.solouvm/solouvm.log`` debug log still records every invocation.
    """
    if _state.verbose < 2:
        return
    cmd_str = cmd if isinstance(cmd, str) else shlex.join([str(part) for part in cmd])
    repeated = dedupe and cmd_str in _state.traced_commands
    if dedupe:
        _state.traced_commands.add(cmd_str)
    if not repeated:
        _emit_stderr_tagged("cmd", cmd_str)
    if _state.log_file is not None:
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        _state.log_file.parent.mkdir(parents=True, exist_ok=True)
        with _state.log_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{timestamp} {cmd_str}\n")


_MAX_LINE_WIDTH = 100
_NUMERIC_CELL_RE = re.compile(r"^(?:[+-]?\d+(?:\.\d+)?(?:%|s|ms|us|ns|ps|fs)?|\d+/\d+)$")
_NON_NUMERIC_HEADERS: frozenset[str] = frozenset(
    {
        "ID",
        "RUN",
        "RUN_ID",
        "JOB",
        "CASE",
        "TASK",
        "NAME",
        "PKG",
        "COMMIT",
        "REF/COMMIT",
        "PATH",
        "SOURCE",
        "HOST",
        "OWNER",
        "AUTHOR",
        "BUG",
        "SIGNALS",
        "TAGS",
        "KIND",
        "TYPE",
        "STATUS",
        "STAGE",
        "BUILD",
        "GROUP",
        "NOTE",
        "TITLE",
        "REASON",
        "DETAIL",
        "VERDICT",
        "TEXT",
        "CASES",
        "SIMULATOR",
        "SIMULATORS",
        "DEPENDS",
        "CREATED",
        "CHANGE",
        "TRANSITION",
        "LOG",
        "TOPIC",
        "METRIC",
    }
)


def _display_width(text: str) -> int:
    """Return terminal display width of ``text`` (CJK wide chars count as 2)."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_cell(text: str, width: int, *, right: bool = False) -> str:
    pad = max(0, width - _display_width(text))
    return (" " * pad + text) if right else (text + " " * pad)


def _normalize_cell(value: object) -> str:
    """Normalize empty or ``None`` table/KV values to ``'-'``."""
    if value is None:
        return "-"
    text = str(value)
    return text if text.strip() else "-"


def _is_numeric_cell(text: str) -> bool:
    return bool(_NUMERIC_CELL_RE.match(text.strip()))


def _infer_right_align(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[bool]:
    ncols = len(headers)
    if not rows:
        return [False] * ncols
    result: list[bool] = []
    for col in range(ncols):
        hdr = str(headers[col]).strip().upper()
        if hdr in _NON_NUMERIC_HEADERS:
            result.append(False)
            continue
        non_empty = [
            row[col].strip() for row in rows if col < len(row) and row[col].strip() not in ("", "-")
        ]
        result.append(bool(non_empty) and all(_is_numeric_cell(v) for v in non_empty))
    return result


def _wrap_line_words(line: str, width: int) -> list[str]:
    """Wrap ``line`` at whitespace without breaking unsplittable tokens."""
    if width <= 0 or _display_width(line) <= width:
        return [line]
    words = line.split()
    if len(words) <= 1:
        return [line]
    out: list[str] = []
    cur = words[0]
    cur_w = _display_width(cur)
    for word in words[1:]:
        w_len = _display_width(word)
        if cur_w + 1 + w_len <= width:
            cur = f"{cur} {word}"
            cur_w += 1 + w_len
        else:
            out.append(cur)
            cur = word
            cur_w = w_len
    out.append(cur)
    return out


def _wrap_cell_lines(text: str, width: int) -> list[str]:
    raw_lines = text.splitlines() or ["-"]
    out: list[str] = []
    for raw_line in raw_lines:
        out.extend(_wrap_line_words(raw_line, width))
    return out or ["-"]


def wrap_prefixed(
    prefix: str,
    text: str,
    *,
    max_width: int = _MAX_LINE_WIDTH,
    cont_indent: str | None = None,
) -> list[str]:
    """Wrap ``prefix + text`` onto lines within ``max_width`` without breaking paths."""
    indent = (" " * _display_width(prefix)) if cont_indent is None else cont_indent
    avail_first = max(16, max_width - _display_width(prefix))
    avail_cont = max(16, max_width - _display_width(indent))
    words = text.split()
    if len(words) <= 1 or _display_width(prefix) + _display_width(text) <= max_width:
        return [f"{prefix}{text}".rstrip()]
    lines: list[str] = []
    cur = words[0]
    cur_w = _display_width(cur)
    limit = avail_first
    cur_prefix = prefix
    for word in words[1:]:
        w_len = _display_width(word)
        if cur_w + 1 + w_len <= limit:
            cur = f"{cur} {word}"
            cur_w += 1 + w_len
        else:
            lines.append(f"{cur_prefix}{cur}".rstrip())
            cur_prefix = indent
            limit = avail_cont
            cur = word
            cur_w = w_len
    lines.append(f"{cur_prefix}{cur}".rstrip())
    return lines


def format_kv(
    pairs: Sequence[tuple[str, object]],
    *,
    indent: str = "",
    max_width: int = _MAX_LINE_WIDTH,
) -> str:
    """Format a single record as vertically aligned ``KEY : VALUE`` lines."""
    if not pairs:
        return ""
    keys = [str(k) for k, _ in pairs]
    key_w = max(_display_width(k) for k in keys)
    out: list[str] = []
    for key, raw_val in pairs:
        val = _normalize_cell(raw_val)
        prefix = f"{indent}{_pad_cell(str(key), key_w)} : "
        cont = " " * _display_width(prefix)
        val_lines = val.splitlines() or ["-"]
        out.extend(wrap_prefixed(prefix, val_lines[0], max_width=max_width, cont_indent=cont))
        for extra in val_lines[1:]:
            out.extend(wrap_prefixed(cont, extra, max_width=max_width, cont_indent=cont))
    return "\n".join(out)


def _layout_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    right_align: Sequence[bool] | None = None,
    max_width: int = _MAX_LINE_WIDTH,
) -> tuple[list[str], list[list[list[str]]], list[int], list[bool]]:
    """Compute column widths, alignments, and wrapped cell lines for a horizontal table."""
    ncols = max([len(headers), *(len(row) for row in rows)], default=0)
    if ncols == 0:
        return [], [], [], []
    header_cells = [str(headers[i]) if i < len(headers) else "" for i in range(ncols)]
    body_rows = [
        [_normalize_cell(row[i]) if i < len(row) else "-" for i in range(ncols)] for row in rows
    ]
    if right_align is not None:
        right_cols = [bool(right_align[i]) if i < len(right_align) else False for i in range(ncols)]
    else:
        right_cols = _infer_right_align(header_cells, body_rows)

    widths = [_display_width(h) for h in header_cells]
    min_widths = list(widths)
    for col in range(ncols):
        for row in body_rows:
            for line in row[col].splitlines() or ["-"]:
                widths[col] = max(widths[col], _display_width(line))
                words = line.split()
                if col < ncols - 1:
                    token_w = max((_display_width(w) for w in words), default=1)
                    min_widths[col] = max(min_widths[col], token_w)
                elif len(words) <= 1:
                    min_widths[col] = max(
                        min_widths[col],
                        min(widths[col], max(16, _display_width(header_cells[col]))),
                    )
                else:
                    min_widths[col] = max(min_widths[col], 16)
        if right_cols[col]:
            min_widths[col] = widths[col]

    wrap_widths = list(widths)
    if max_width > 0 and body_rows:
        gap_total = 2 * max(0, ncols - 1)
        excess = sum(wrap_widths) + gap_total - max_width
        while excess > 0:
            shrinkable = [
                c for c in range(ncols) if not right_cols[c] and wrap_widths[c] > min_widths[c]
            ]
            if not shrinkable:
                break
            widest = max(shrinkable, key=lambda c: wrap_widths[c])
            wrap_widths[widest] -= 1
            excess -= 1

    wrapped_rows: list[list[list[str]]] = []
    for row in body_rows:
        wrapped_rows.append([_wrap_cell_lines(row[c], wrap_widths[c]) for c in range(ncols)])

    final_widths = [_display_width(h) for h in header_cells]
    for wrow in wrapped_rows:
        for col in range(ncols):
            for line in wrow[col]:
                if col < ncols - 1 or right_cols[col] or _display_width(line) <= wrap_widths[col]:
                    final_widths[col] = max(final_widths[col], _display_width(line))
    return header_cells, wrapped_rows, final_widths, right_cols


def _render_table_lines(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    right_align: Sequence[bool] | None = None,
    max_width: int = _MAX_LINE_WIDTH,
) -> list[str]:
    header_cells, wrapped_rows, widths, right_cols = _layout_table(
        headers, rows, right_align=right_align, max_width=max_width
    )
    if not widths:
        return []
    if not wrapped_rows:
        return ["  ".join(header_cells).rstrip()] if any(header_cells) else []

    lines: list[str] = []
    if any(header_cells):
        lines.append(
            "  ".join(
                _pad_cell(header_cells[c], widths[c], right=right_cols[c])
                for c in range(len(widths))
            ).rstrip()
        )
    for wrow in wrapped_rows:
        height = max(len(col_lines) for col_lines in wrow)
        for line_idx in range(height):
            parts = [
                _pad_cell(
                    wrow[c][line_idx] if line_idx < len(wrow[c]) else "",
                    widths[c],
                    right=right_cols[c],
                )
                for c in range(len(widths))
            ]
            lines.append("  ".join(parts).rstrip())
    return lines


def format_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    right_align: Sequence[bool] | None = None,
    max_width: int = _MAX_LINE_WIDTH,
) -> str:
    """Format rows as a horizontal, column-aligned plain-text table."""
    return "\n".join(
        _render_table_lines(headers, rows, right_align=right_align, max_width=max_width)
    )


def compact_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    right_align: Sequence[bool] | None = None,
    max_width: int = _MAX_LINE_WIDTH,
) -> None:
    """Render one aligned line per row, including when stdout is a terminal."""
    if _state.json_mode or _state.quiet:
        return
    rendered = format_table(headers, rows, right_align=right_align, max_width=max_width)
    if rendered:
        print(rendered)
    print()


def _print_rich_horizontal_table(
    con: Any,
    headers: Sequence[str],
    shown: Sequence[Sequence[str]],
    *,
    right_align: Sequence[bool] | None = None,
    max_width: int = _MAX_LINE_WIDTH,
) -> None:
    header_cells, wrapped_rows, widths, right_cols = _layout_table(
        headers, shown, right_align=right_align, max_width=max_width
    )
    if not widths:
        return
    if not wrapped_rows:
        if any(header_cells):
            con.print(_Text("  ".join(header_cells).rstrip(), style="dim"))
        return

    if any(header_cells):
        hdr = "  ".join(
            _pad_cell(header_cells[c], widths[c], right=right_cols[c]) for c in range(len(widths))
        ).rstrip()
        con.print(_Text(hdr, style="dim"))

    upper_headers = [h.strip().upper() for h in header_cells]
    for wrow in wrapped_rows:
        height = max(len(col_lines) for col_lines in wrow)
        for line_idx in range(height):
            line = _Text()
            for col in range(len(widths)):
                if col > 0:
                    line.append("  ")
                val = wrow[col][line_idx] if line_idx < len(wrow[col]) else ""
                padded = _pad_cell(val, widths[col], right=right_cols[col])
                if col == len(widths) - 1:
                    padded = padded.rstrip()
                style = ""
                if val == "-":
                    style = "dim"
                elif upper_headers[col] == "STATUS" and val.lower() in _STATUS_ORDER:
                    style = _status_style(val.lower())
                elif upper_headers[col] == "CHANGE" and val:
                    if "new failure" in val:
                        style = "bold red"
                    elif "newly fixed" in val:
                        style = "bold green"
                    elif "still failing" in val:
                        style = "yellow"
                elif col == 0 and line_idx == 0 and val:
                    style = "bold"
                line.append(padded, style=style)
            con.print(line)


def table(
    headers: Sequence[str],
    rows: Sequence[Sequence[str]],
    *,
    limit: int | None = None,
    right_align: Sequence[bool] | None = None,
    max_width: int = _MAX_LINE_WIDTH,
) -> tuple[list[list[str]], int]:
    """Render a horizontal, column-aligned table with optional row truncation.

    Returns ``(shown_rows, omitted_count)``.
    """
    effective_limit = _state.limit if limit is None else limit
    if effective_limit < 0:
        raise ValueError(f"limit must be >= 0, got {effective_limit}")
    if effective_limit > 0 and len(rows) > effective_limit:
        shown = [[str(cell) for cell in row] for row in rows[:effective_limit]]
        omitted = len(rows) - effective_limit
    else:
        shown = [[str(cell) for cell in row] for row in rows]
        omitted = 0

    if _state.json_mode or _state.quiet:
        return shown, omitted

    ncols = max([len(headers), *(len(row) for row in shown)], default=0)
    if ncols == 0:
        return shown, omitted

    if use_rich() and _Text is not None:
        _print_rich_horizontal_table(
            _get_console(), headers, shown, right_align=right_align, max_width=max_width
        )
    else:
        rendered = format_table(headers, shown, right_align=right_align, max_width=max_width)
        if rendered:
            print(rendered)

    return shown, omitted


_STATUS_ORDER: tuple[str, ...] = (
    "pass",
    "xfail",
    "skip",
    "fail",
    "timeout",
    "killed",
    "incomplete",
    "error",
    "xpass",
    "false_pass",
)
_PASS_STATUSES: frozenset[str] = frozenset({"pass", "xfail", "skip"})
_CATEGORY_ORDER: tuple[str, ...] = ("design", "execution", "environment")


def _status_style(status: str) -> str:
    if status in ("pass", "xfail"):
        return "bold green"
    if status == "skip":
        return "dim"
    if status == "incomplete":
        return "bold yellow"
    return "bold red"


def _job_duration(job: dict[str, object]) -> float:
    attempts = job.get("attempts")
    if isinstance(attempts, list) and attempts:
        total = 0.0
        found = False
        for att in attempts:
            if isinstance(att, dict) and not att.get("wave"):
                dur = att.get("duration_s")
                if (
                    isinstance(dur, (int, float))
                    and not isinstance(dur, bool)
                    and math.isfinite(dur)
                ):
                    total += float(dur)
                    found = True
        if found:
            return round(total, 3)
    raw = job.get("duration_s")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return round(float(raw), 3)
    return 0.0


def _job_last_log(job: dict[str, object]) -> str:
    attempts = job.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        return "-"
    non_wave = [a for a in attempts if isinstance(a, dict) and not a.get("wave")]
    target = non_wave[-1] if non_wave else attempts[-1]
    if isinstance(target, dict) and isinstance(target.get("log"), str) and target["log"]:
        return target["log"]
    return "-"


def _format_job_detail_text(job: dict[str, object], status: str) -> str:
    if status in _PASS_STATUSES:
        weak = job.get("weak_signals")
        if isinstance(weak, list) and weak:
            return "weak: " + "; ".join(str(s) for s in weak)
        return "-"

    reason = str(job.get("reason", "") or "")
    flaky_tag = " [flaky]" if job.get("flaky") else ""
    case = str(job.get("case", "") or "")
    seed = job.get("seed", "")
    head = f"{reason}{flaky_tag}".strip() or f"case={case}, seed={seed}"

    notes: list[str] = []
    first_err = job.get("first_error")
    if isinstance(first_err, dict):
        notes.append(f"L{first_err.get('line')}: {first_err.get('text')}")
    known = job.get("known")
    if isinstance(known, list) and known:
        notes.append("known=" + ", ".join(str(k) for k in known))
    triage = job.get("triage")
    if isinstance(triage, dict):
        stale_tag = " (stale)" if triage.get("stale") else ""
        notes.append(
            f"triage={triage.get('task')} {triage.get('verdict')} "
            f"[{triage.get('review')}]{stale_tag}"
        )
    if notes:
        return head + " | " + " | ".join(notes)
    return head


def _print_wrapped_tokens(
    con: Any,
    label: str,
    tokens: Sequence[tuple[str, str]],
    *,
    label_style: str = "cyan",
    max_width: int = _MAX_LINE_WIDTH,
) -> None:
    prefix = f"  {label:<11} : "
    cont = " " * len(prefix)
    if not tokens:
        line = _Text(prefix, style=label_style)
        line.append("-", style="dim")
        con.print(line)
        return

    cur_line = _Text(prefix, style=label_style)
    cur_w = len(prefix)
    first_on_line = True
    for text, style in tokens:
        tok_w = _display_width(text)
        sep_w = 0 if first_on_line else 2
        if not first_on_line and cur_w + sep_w + tok_w > max_width:
            con.print(cur_line)
            cur_line = _Text(cont)
            cur_w = len(cont)
            sep_w = 0
            first_on_line = True
        if sep_w:
            cur_line.append("  ")
            cur_w += 2
        cur_line.append(text, style=style)
        cur_w += tok_w
        first_on_line = False
    con.print(cur_line)


def _print_run_summary_horizontal(con: Any, payload: dict[str, object]) -> None:
    run_id = str(payload.get("run_id", ""))
    partial = bool(payload.get("partial", False))
    summary_raw = payload.get("summary")
    sdict = summary_raw if isinstance(summary_raw, dict) else {}
    total = int(sdict.get("total", 0) or 0)
    passed = int(sdict.get("passed", 0) or 0)
    duration_s = float(sdict.get("duration_s", 0.0) or 0.0)
    by_status = sdict.get("by_status") if isinstance(sdict.get("by_status"), dict) else {}
    by_category = sdict.get("by_category") if isinstance(sdict.get("by_category"), dict) else {}

    jobs = [j for j in (payload.get("jobs") or []) if isinstance(j, dict)]
    ordered = sorted(
        jobs,
        key=lambda j: (
            0 if str(j.get("status", "")) not in _PASS_STATUSES else 1,
            "" if str(j.get("status", "")) in _PASS_STATUSES else str(j.get("status", "")),
            -_job_duration(j),
            str(j.get("job_id", "")),
        ),
    )
    eff_limit = _state.limit
    if eff_limit > 0 and len(ordered) > eff_limit:
        shown = ordered[:eff_limit]
        omitted = len(ordered) - eff_limit
    else:
        shown = ordered
        omitted = 0

    if partial:
        pass_style = "bold yellow"
    elif total > 0 and passed == total:
        pass_style = "bold green"
    else:
        pass_style = "bold red"
    rate_str = f"{100.0 * passed / total:.1f}%" if total else "-"

    title = _Text()
    title.append("Run ", style="dim")
    title.append(run_id, style="bold")
    if partial:
        title.append(" [PARTIAL]", style="bold yellow")
    con.print(title)
    if payload.get("build_reused_unverified"):
        for warning in payload.get("build_reuse_warnings") or ["build_reused_unverified=true"]:
            con.print(_Text(f"WARNING: {one_line_warning(warning)}", style="bold yellow"))
    if "simulator" in payload or payload.get("legacy"):
        name = str(payload.get("simulator") or "-")
        sim_txt = f"Simulator : {name}" + (" (legacy)" if payload.get("legacy") else "")
        con.print(_Text(sim_txt, style="dim"))
    if _Rule is not None:
        con.print(_Rule(style="dim"))

    if not shown:
        con.print(_Text("  (no jobs)", style="dim"))
    else:
        job_rows = [
            [
                str(job.get("job_id", "")),
                str(job.get("status", "")),
                f"{_job_duration(job):.3f}s",
                _normalize_cell(job.get("category")),
                _format_job_detail_text(job, str(job.get("status", ""))),
            ]
            for job in shown
        ]
        _print_rich_horizontal_table(
            con,
            ["JOB", "STATUS", "TIME", "CAT", "DETAIL"],
            job_rows,
            right_align=[False, False, True, False, False],
        )
        log_rows = [
            [str(job.get("job_id", "")), _job_last_log(job)]
            for job in shown
            if str(job.get("status", "")) not in _PASS_STATUSES and _job_last_log(job) != "-"
        ]
        if log_rows:
            con.print(_Text("Logs:", style="bold"))
            _print_rich_horizontal_table(con, ["JOB", "LOG"], log_rows)

    if omitted:
        con.print(
            _Text(
                f"  ... omitted {omitted} job(s) (pass --limit 0 to show all)",
                style="dim",
            )
        )
    if _Rule is not None:
        con.print(_Rule(style="dim"))

    total_line = _Text("  ")
    total_line.append(f"Total ({passed}/{total})", style=pass_style)
    total_line.append(" : ", style="dim")
    total_line.append(rate_str, style=pass_style)
    total_line.append("  |  ", style="dim")
    total_line.append(f"{duration_s:.3f}s", style="bold")
    con.print(total_line)

    status_tokens = [
        (f"{s}={int(by_status.get(s, 0) or 0)}", _status_style(s))
        for s in _STATUS_ORDER
        if int(by_status.get(s, 0) or 0) > 0
    ]
    _print_wrapped_tokens(con, "Status", status_tokens)

    cat_tokens = [
        (f"{c}={int(by_category.get(c, 0) or 0)}", "dim")
        for c in _CATEGORY_ORDER
        if int(by_category.get(c, 0) or 0) > 0
    ]
    if cat_tokens:
        _print_wrapped_tokens(con, "Categories", cat_tokens)


def _print_signatures(con: Any, signatures: list[dict[str, object]]) -> None:
    hdr = _Text()
    hdr.append(f"Signatures ({len(signatures)}):", style="bold")
    con.print(hdr)
    rows = [
        [
            str(sig.get("id", "")),
            str(sig.get("count", 0)),
            ", ".join(str(c) for c in (sig.get("cases") or [])) or "-",
            str(sig.get("text", "")),
        ]
        for sig in signatures
    ]
    _print_rich_horizontal_table(
        con,
        ["ID", "COUNT", "CASES", "TEXT"],
        rows,
        right_align=[False, True, False, False],
    )


def _print_waivers_and_hints(con: Any, payload: dict[str, object]) -> None:
    waivers = payload.get("waivers")
    if isinstance(waivers, dict):
        used = waivers.get("used") or []
        unused = waivers.get("unused") or []
        expired = waivers.get("expired") or []
        if used or unused or expired:
            con.print(_Text("Waivers:", style="bold"))
            if used:
                used_str = ", ".join(
                    f"{w.get('id')} ({w.get('lines')} lines)" for w in used if isinstance(w, dict)
                )
                for idx, ln in enumerate(wrap_prefixed("  used   : ", used_str)):
                    line = _Text()
                    if idx == 0:
                        line.append("  used   : ", style="green")
                        line.append(ln[len("  used   : ") :])
                    else:
                        line.append(ln)
                    con.print(line)
            if unused:
                for idx, ln in enumerate(
                    wrap_prefixed("  unused : ", ", ".join(str(u) for u in unused))
                ):
                    line = _Text()
                    if idx == 0:
                        line.append("  unused : ", style="dim")
                        line.append(ln[len("  unused : ") :])
                    else:
                        line.append(ln)
                    con.print(line)
            if expired:
                for idx, ln in enumerate(
                    wrap_prefixed("  expired: ", ", ".join(str(e) for e in expired))
                ):
                    line = _Text()
                    if idx == 0:
                        line.append("  expired: ", style="yellow")
                        line.append(ln[len("  expired: ") :])
                    else:
                        line.append(ln)
                    con.print(line)

    hints = payload.get("hints")
    if isinstance(hints, list) and hints:
        for hint in hints:
            prefix = _tag_prefix("info")
            text = _wrap_tagged(prefix, f"hint: {hint}")
            con.print(_render_tagged(text, prefix, _TAG_STYLES["info"]))


def _print_compare(con: Any, compare: dict[str, object]) -> None:
    baseline = str(compare.get("baseline_run_id", ""))
    hdr = _Text()
    hdr.append(f"Compare vs {baseline}:", style="bold")
    con.print(hdr)
    rows: list[list[str]] = []
    for key, label in (
        ("new_failures", "new failure"),
        ("newly_fixed", "newly fixed"),
        ("still_failing", "still failing"),
    ):
        for item in compare.get(key) or []:
            if not isinstance(item, dict):
                continue
            prev = item.get("prev_status")
            cur = item.get("status")
            trans = f"{prev} -> {cur}" if prev else str(cur)
            rows.append(
                [
                    label,
                    str(item.get("job_id", "")),
                    trans,
                    _normalize_cell(item.get("reason")),
                ]
            )
    if rows:
        _print_rich_horizontal_table(con, ["CHANGE", "JOB", "TRANSITION", "REASON"], rows)
    else:
        con.print(_Text("  (no status changes)", style="dim"))


def print_run_summary(
    payload: dict[str, object],
    *,
    compare: dict[str, object] | None = None,
    fallback_text: str = "",
) -> None:
    """Render regression results horizontally as column-aligned tables on TTY."""
    if _state.json_mode:
        return
    if not (use_rich() and _Text is not None):
        if fallback_text:
            raw(fallback_text)
        return

    con = _get_console()
    _print_run_summary_horizontal(con, payload)

    sigs = [s for s in (payload.get("signatures") or []) if isinstance(s, dict)]
    if sigs:
        _print_signatures(con, sigs)

    _print_waivers_and_hints(con, payload)

    if compare is not None:
        _print_compare(con, compare)
