"""Tests for ``solouvm.ui``, ``solouvm.output``, ``solouvm.roles``, and ``solouvm.__main__``."""

from __future__ import annotations

import importlib
import io
import json
import re
import sys
import types
from pathlib import Path

import pytest

from solouvm import output, roles, ui
from solouvm.errors import BuildError, ConfigError, RoleError, SolouvmError


@pytest.fixture(autouse=True)
def _reset_ui_state():
    ui.reset()
    yield
    ui.reset()


class _TtyBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


# ---------- ui.py: vendor loading & fallback ----------


def test_vendor_rich_loaded_by_default():
    assert ui.Console is not None
    assert ui.Table is not None
    assert str(Path(ui.__file__).parent / "_vendor") in sys.path
    assert not (Path(ui.__file__).parent / "_vendor" / "__init__.py").exists()


def test_missing_vendor_dir_falls_back_cleanly(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(ui, "_VENDOR", tmp_path / "missing_vendor")
    try:
        ui.reload_vendor()
        assert ui.Console is None
        assert ui.Table is None
        assert ui.use_rich() is False

        ui.setup(json_mode=False, quiet=False)
        ui.info("plain info")
        shown, omitted = ui.table(["COL"], [["val"]])
        assert shown == [["val"]]
        assert omitted == 0

        out = capsys.readouterr().out
        assert "[info]  plain info" in out
        assert "COL" in out
        assert "val" in out
        assert "\x1b[" not in out
    finally:
        monkeypatch.undo()
        ui.reload_vendor()

    assert ui.Console is not None
    assert ui.Table is not None


def test_import_error_during_module_reload_falls_back_cleanly(monkeypatch):
    monkeypatch.setitem(sys.modules, "rich.console", None)
    try:
        reloaded = importlib.reload(ui)
        assert reloaded.Console is None
        assert reloaded.Table is None
        assert reloaded.use_rich() is False
    finally:
        monkeypatch.undo()
        importlib.reload(ui)

    assert ui.Console is not None
    assert ui.Table is not None


# ---------- ui.py: state & modes ----------


def test_setup_and_accessors(tmp_path):
    log_path = tmp_path / ".solouvm" / "solouvm.log"
    ui.setup(json_mode=True, quiet=True, verbose=2, log_file=log_path, limit=25)
    assert ui.is_json_mode() is True
    assert ui.is_quiet() is True
    assert ui.verbosity() == 2
    assert ui.get_limit() == 25
    assert ui.get_log_file() == log_path

    other = tmp_path / "other.log"
    ui.set_log_file(other)
    assert ui.get_log_file() == other

    ui.reset()
    assert ui.is_json_mode() is False
    assert ui.is_quiet() is False
    assert ui.verbosity() == 0
    assert ui.get_limit() == 50
    assert ui.get_log_file() is None


def test_setup_rejects_negative_values():
    with pytest.raises(ValueError, match="limit"):
        ui.setup(limit=-1)
    with pytest.raises(ValueError, match="verbose"):
        ui.setup(verbose=-1)


def test_non_tty_has_no_ansi_escapes(capsys):
    assert ui.is_tty() is False
    assert ui.use_rich() is False

    ui.setup(json_mode=False, quiet=False)
    ui.info("hello [red]world[/red]")
    ui.status_line("1/2 done")
    ui.summary("2 jobs from 2 cases")
    ui.table(["JOB", "CASE"], [["burst__1", "burst"], ["smoke__2", "smoke"]])

    captured = capsys.readouterr()
    assert "\x1b[" not in captured.out
    assert "\x1b[" not in captured.err
    assert "[info]  hello [red]world[/red]" in captured.out
    assert "[info]  1/2 done" in captured.out
    assert "[info]  2 jobs from 2 cases" in captured.out
    assert "JOB       CASE\nburst__1  burst\nsmoke__2  smoke" in captured.out


def test_tty_uses_rich_when_not_json(monkeypatch):
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")

    ui.setup(json_mode=False, quiet=False)
    assert ui.is_tty() is True
    assert ui.use_rich() is True

    ui.info("UVM_ERROR [AXI_SCB] [b]literal")
    ui.table(["JOB", "STAGE"], [["burst__1", "wip"]])
    out = buf.getvalue()
    plain = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", out)
    assert "[info]  UVM_ERROR [AXI_SCB] [b]literal" in plain
    assert "burst__1" in out
    assert "┏" not in plain
    assert "JOB       STAGE\nburst__1  wip" in plain
    assert "\x1b[" in out


def test_live_runner_tty_and_non_tty_modes(monkeypatch, capsys):
    # 1. Non-TTY mode: plain stdout, no ANSI, no live footer
    ui.setup(json_mode=False, quiet=False)
    with ui.live_runner("building default") as live:
        assert live.is_live is False
        live.log("[AXI_MON] plain line")
        live.update("building default (1 lines)")
    out = capsys.readouterr().out
    assert "[AXI_MON] plain line" in out
    assert "\x1b[" not in out

    # 2. --json and --quiet suppress live logs and Rich live footer
    for kwargs in ({"json_mode": True}, {"quiet": True}):
        buf = _TtyBuffer()
        monkeypatch.setattr(sys, "stdout", buf)
        ui.setup(**kwargs)
        with ui.live_runner("building") as live:
            assert live.is_live is False
            live.log("should stay silent")
        assert buf.getvalue() == ""

    # 3. TTY mode activates Rich Live with transient footer & literal brackets
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "160")
    ui.setup(json_mode=False, quiet=False)
    with ui.live_runner("building default (0 lines)") as live:
        assert live.is_live is True
        live.log("[AXI_MON] compiling a.sv")
        ui.info("via active live [uvm_pkg]")
        live.update("building default (1 lines)")
    assert live.is_live is False
    assert ui._state.active_live is None
    tty_out = buf.getvalue()
    tty_plain = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", tty_out)
    assert "[AXI_MON] compiling a.sv" in tty_out
    assert "[info]  via active live [uvm_pkg]" in tty_plain


def test_live_runner_collapsible_stages_and_verbose_mode(monkeypatch):
    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

    # 1. Default TTY (verbose=0): collapsible 5-line rolling viewport hides on success
    assert ui._STAGE_VIEW_HEIGHT == 5
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    ui.setup(json_mode=False, quiet=False, verbose=0)
    with ui.live_runner("run r1") as live:
        assert live.is_live is True
        ui.stage_start("gen", "planning 1 job (run.mk, filelist)", index=1, total=5)
        assert live.is_collapsible_stage is True
        h_empty = len(live._render_footer().renderables)
        assert live._render_footer().renderables[-1].no_wrap is True
        ui.hook_notice("pre", "gen", "hooks/pre_hook_gen.py", status="start")
        live.log_batch(["line_one", "line_two"])
        assert [entry[2] for entry in live._stage_lines][-2:] == ["line_one", "line_two"]
        assert len(live._render_footer().renderables) == h_empty
        live.log_batch([f"extra_{i}" for i in range(20)])
        assert len(live._render_footer().renderables) == h_empty
        viewport_rows = [r.plain for r in live._render_footer().renderables[1:-2]]
        assert len(viewport_rows) == 5
        assert all("earlier lines" not in row for row in viewport_rows)
        assert viewport_rows == [f"  │ extra_{i}" for i in range(15, 20)]
        ui.stage_done(
            "gen",
            "planned 1 job (run.mk, filelist)",
            index=1,
            total=5,
            ok=True,
            duration_s=0.05,
        )
        assert live.is_collapsible_stage is False
        assert len(live._render_footer().renderables) == h_empty

        ui.stage_start("build", "compiling mode=default", index=3, total=5)
        live.log_batch(["FAIL_LINE_A", "FAIL_LINE_B"])
        ui.stage_done(
            "build",
            "failed mode=default (rc=2)",
            index=3,
            total=5,
            ok=False,
            duration_s=0.2,
        )
        assert live.is_collapsible_stage is False

    plain = ansi_re.sub("", buf.getvalue())
    gen_line = f"[info]  Generate  {'planned 1 job (run.mk, filelist)':<34}    0.05s"
    fail_line = f"[error] Compile   {'failed mode=default (rc=2)':<34}    0.20s"
    assert gen_line in plain
    assert "[error] Compile   compiling mode=default" in plain
    assert "FAIL_LINE_A" in plain
    assert "FAIL_LINE_B" in plain
    assert fail_line in plain
    assert gen_line.index("0.05s") == fail_line.index("0.20s")

    # 2. TTY with verbose=1 (-v): stages stay permanently expanded (is_collapsible_stage=False)
    buf_v = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf_v)
    ui.setup(json_mode=False, quiet=False, verbose=1)
    with ui.live_runner("run r2") as live_v:
        ui.stage_start("gen", "planning 1 job (run.mk, filelist)", index=1, total=5)
        assert live_v.is_collapsible_stage is False
        live_v.log_batch(["VERBOSE_LINE_1"])
        ui.stage_done(
            "gen",
            "planned 1 job (run.mk, filelist)",
            index=1,
            total=5,
            ok=True,
            duration_s=0.02,
        )

    plain_v = ansi_re.sub("", buf_v.getvalue())
    assert "[info]  Generate  planning 1 job (run.mk, filelist)" in plain_v
    assert "VERBOSE_LINE_1" in plain_v
    assert f"[info]  Generate  {'planned 1 job (run.mk, filelist)':<34}    0.02s" in plain_v


def test_live_direct_writes_route_through_locked_printer(monkeypatch):
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    ui.setup(json_mode=False, quiet=False, verbose=1)

    with ui.live_runner("run r-direct") as live:
        seen: list[object] = []
        original = live._print_locked

        def spy(*renderables):
            seen.extend(renderables)
            return original(*renderables)

        monkeypatch.setattr(live, "_print_locked", spy)
        live.log_batch(["batch_line"])
        ui.info("info_line")
        ui.raw("raw_line")
        ui.stage_start("run", "working", index=1, total=2)
        ui.stage_done("run", "done", index=1, total=2)

    assert len(seen) >= 5
    plain = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", buf.getvalue())
    assert "batch_line" in plain
    assert "info_line" in plain
    assert "raw_line" in plain


def test_live_end_stage_failure_and_summary_use_locked_printer(monkeypatch):
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    ui.setup(json_mode=False, quiet=False, verbose=0)

    with ui.live_runner("run r-fail") as live:
        ui.stage_start("run", "working", index=1, total=1)
        live.log_batch(["failure_tail"])
        seen: list[object] = []
        original = live._print_locked

        def spy(*renderables):
            seen.append(renderables)
            return original(*renderables)

        monkeypatch.setattr(live, "_print_locked", spy)
        ui.stage_done("run", "failed", index=1, total=1, ok=False, duration_s=0.1)

    assert len(seen) == 1
    assert len(seen[0]) >= 3
    plain = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", buf.getvalue())
    assert "failure_tail" in plain
    assert "failed" in plain


def test_live_print_locked_holds_live_lock():
    class _Lock:
        held = False

        def __enter__(self):
            self.held = True
            return self

        def __exit__(self, *_exc):
            self.held = False

    class _Console:
        def __init__(self, lock):
            self.lock = lock

        def print(self, renderable, **_kwargs):
            assert self.lock.held
            assert renderable == "locked_line"

    lock = _Lock()
    live = ui.LiveRunner()
    live._live = types.SimpleNamespace(_lock=lock, console=_Console(lock))
    assert live._print_locked("locked_line") is True
    assert lock.held is False


def test_warning_on_shared_terminal_uses_live_frame_and_stays_on_stderr(monkeypatch):
    stdout = _TtyBuffer()
    stderr = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(ui, "stderr_shares_stdout_tty", lambda: True)
    ui.setup()

    with ui.live_runner() as live:
        ui.stage_start("run", "working")
        ui.warning("shared terminal warning")
        assert live.is_collapsible_stage
        ui.stage_done("run", "finished")
        assert not live.is_collapsible_stage
        ui.warning("between stages warning")

    assert "shared terminal warning" not in stdout.getvalue()
    assert "\x1b[2K" in stderr.getvalue()
    assert "shared terminal warning" in stderr.getvalue()
    assert "between stages warning" not in stdout.getvalue()
    warning_segment = stderr.getvalue().split("shared terminal warning", 1)[1]
    assert "\x1b[2K" in warning_segment
    assert "between stages warning" in warning_segment


def test_stage_info_aligns_with_stage_lines(monkeypatch, capsys):
    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
    ui.setup(json_mode=False, quiet=False, verbose=0)
    ui.stage_start("build", "compiling mode=default", index=3, total=5)
    ui.stage_info("build", "[build/default] cached (abc123)")
    ui.stage_info("build", "[build/default] finished", duration_s=0.0)
    ui.stage_info("build", "[build/default] failed (rc=2)", ok=False, duration_s=0.12)
    ui.stage_done("build", "compiled mode=default", index=3, total=5, ok=True, duration_s=0.16)

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 5
    for ln in lines:
        assert ln.index("Compile") == 8
    assert lines[0].index("compiling mode=default") == 18
    assert lines[1].index("[build/default] cached (abc123)") == 18
    assert lines[2].index("[build/default] finished") == 18
    assert lines[3].index("[build/default] failed (rc=2)") == 18
    assert lines[4].index("compiled mode=default") == 18
    assert lines[2].index("0.00s") == lines[3].index("0.12s") == lines[4].index("0.16s")

    # Collapsible TTY stage folds stage_info inside viewport and collapses on success
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    ui.setup(json_mode=False, quiet=False, verbose=0)
    with ui.live_runner("run r1") as live:
        ui.stage_start("build", "compiling mode=default", index=3, total=5)
        ui.stage_info("build", "[build/default] finished", duration_s=0.04)
        assert any("[build/default] finished" in entry[2] for entry in live._stage_lines)
        ui.stage_done("build", "compiled mode=default", index=3, total=5, ok=True, duration_s=0.05)
        assert not live._stage_lines

    plain = ansi_re.sub("", buf.getvalue())
    plain_lines = [ln.lstrip("\r") for ln in plain.splitlines()]
    assert any(ln.startswith("[info]  Compile   compiled mode=default") for ln in plain_lines)
    fin = "[info]  Compile   [build/default] finished"
    assert any(ln.startswith(f"  │ {fin}") for ln in plain_lines)
    assert not any(ln.startswith(fin) for ln in plain_lines)


def test_stage_info_persist_prints_above_collapsible_viewport(monkeypatch):
    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    ui.setup(json_mode=False, quiet=False, verbose=0)

    with ui.live_runner("run r-persist") as live:
        ui.stage_start("build", "compiling mode=default", index=3, total=5)
        assert live.is_collapsible_stage is True
        printed: list[str] = []
        original = live._print_locked

        def spy(*renderables):
            printed.extend(getattr(item, "plain", str(item)) for item in renderables)
            return original(*renderables)

        monkeypatch.setattr(live, "_print_locked", spy)

        # Default (persist=False) still folds into the collapsible viewport.
        ui.stage_info("build", "[build/cov] finished", duration_s=0.01)
        # persist=True skips the viewport and prints permanently above it.
        ui.stage_info("build", "[build/default] cached (abc123)", persist=True)

        folded = [entry[2] for entry in live._stage_lines]
        assert any("[build/cov] finished" in body for body in folded)
        assert not any("cached (abc123)" in body for body in folded)
        assert [ln for ln in printed if "cached (abc123)" in ln] == [
            "[info]  Compile   [build/default] cached (abc123)"
        ]

        monkeypatch.setattr(live, "_print_locked", original)
        ui.stage_done("build", "compiled mode=default", index=3, total=5, ok=True, duration_s=0.05)
        assert not live._stage_lines

    plain_lines = [ln.lstrip("\r") for ln in ansi_re.sub("", buf.getvalue()).splitlines()]
    assert "[info]  Compile   [build/default] cached (abc123)" in plain_lines
    assert any(ln.startswith("  │ [info]  Compile   [build/cov] finished") for ln in plain_lines)

    # Non-TTY keeps the unchanged plain line and no ANSI escapes.
    plain_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", plain_buf)
    ui.setup(json_mode=False, quiet=False, verbose=0)
    ui.stage_info("build", "[build/default] cached (abc123)", persist=True)
    assert plain_buf.getvalue() == "[info]  Compile   [build/default] cached (abc123)\n"

    # --json / --quiet still suppress the line.
    for kwargs in ({"json_mode": True}, {"quiet": True}):
        silent = _TtyBuffer()
        monkeypatch.setattr(sys, "stdout", silent)
        ui.setup(**kwargs)
        ui.stage_info("build", "[build/default] cached (abc123)", persist=True)
        assert silent.getvalue() == ""


def test_ui_echo_persists_above_collapsible_stage_and_respects_json_quiet(monkeypatch):
    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    ui.setup(json_mode=False, quiet=False, verbose=0)
    with ui.live_runner("run r1") as live:
        ui.stage_start("gen", "planning 1 job (run.mk, filelist)", index=1, total=5)
        live.log("EPHEMERAL_MSG")
        ui.echo("PERSIST_MSG [OK]", source="hooks/post_hook_judge.py")
        ui.echo("AUTO_SRC_MSG")
        assert "EPHEMERAL_MSG" in [entry[2] for entry in live._stage_lines]
        assert "PERSIST_MSG [OK]" not in [entry[2] for entry in live._stage_lines]
        assert "AUTO_SRC_MSG" not in [entry[2] for entry in live._stage_lines]
        ui.stage_done(
            "gen",
            "planned 1 job (run.mk, filelist)",
            index=1,
            total=5,
            ok=True,
            duration_s=0.03,
        )
        assert not live._stage_lines

    plain = ansi_re.sub("", buf.getvalue())
    assert "[info]  [hooks/post_hook_judge.py] PERSIST_MSG [OK]" in plain
    assert "[info] " in plain and "test_ui.py] AUTO_SRC_MSG" in plain
    assert f"[info]  Generate  {'planned 1 job (run.mk, filelist)':<34}    0.03s" in plain

    for kwargs in ({"json_mode": True}, {"quiet": True}):
        silent = _TtyBuffer()
        monkeypatch.setattr(sys, "stdout", silent)
        ui.setup(**kwargs)
        ui.echo("SHOULD_NOT_EMIT")
        assert silent.getvalue() == ""


def test_print_run_summary_rich_tables_and_non_tty_fallback(monkeypatch, capsys):
    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
    payload = {
        "schema": 1,
        "run_id": "r_tbl",
        "partial": False,
        "build_reused_unverified": True,
        "build_reuse_warnings": ["unverified source search: $VIP_HOME"],
        "summary": {
            "total": 2,
            "passed": 1,
            "duration_s": 2.5,
            "by_status": {"pass": 1, "xfail": 0, "fail": 1},
            "by_category": {"design": 1, "execution": 0, "environment": 0},
        },
        "jobs": [
            {
                "job_id": "smoke__1",
                "case": "smoke",
                "seed": 1,
                "status": "pass",
                "weak_signals": ["no UVM messages"],
                "attempts": [{"try": 1, "duration_s": 1.25, "wave": False}],
            },
            {
                "job_id": "burst__2",
                "case": "burst",
                "seed": 2,
                "status": "fail",
                "category": "design",
                "reason": "UVM_ERROR=1",
                "attempts": [
                    {
                        "try": 1,
                        "duration_s": 1.25,
                        "wave": False,
                        "log": ".solouvm/runs/r_tbl/burst__2/try1/sim.log",
                    }
                ],
            },
        ],
        "signatures": [
            {"id": "sig1", "count": 1, "cases": ["burst"], "text": "scoreboard mismatch"}
        ],
    }
    compare = {
        "baseline_run_id": "r_base",
        "new_failures": [
            {"job_id": "burst__2", "prev_status": "pass", "status": "fail", "reason": "UVM_ERROR=1"}
        ],
    }

    # 1. TTY mode: one Rich table rendered, zero-count omitted, weak & failure details shown
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "160")
    ui.setup(json_mode=False, quiet=False)
    ui.print_run_summary(payload, compare=compare, fallback_text="FALLBACK_TEXT")
    out = buf.getvalue()
    plain = ansi_re.sub("", out)
    assert "┏" not in plain
    assert "FALLBACK_TEXT" not in plain
    assert "Run r_tbl" in plain
    assert "WARNING: unverified source search: $VIP_HOME" in plain
    assert "JOB       STATUS    TIME  CAT     DETAIL" in plain
    assert re.search(r"burst__2\s+fail\s+1\.250s\s+design\s+UVM_ERROR=1", plain)
    assert re.search(r"smoke__1\s+pass\s+1\.250s\s+-\s+weak: no UVM messages", plain)
    assert "Logs:" in plain
    assert re.search(r"burst__2\s+\.solouvm/runs/r_tbl/burst__2/try1/sim\.log", plain)
    assert "Total (1/2) : 50.0%  |  2.500s" in plain
    assert "pass=1" in plain and "fail=1" in plain
    assert "xfail=0" not in plain
    assert "ID    COUNT  CASES  TEXT" in plain
    assert re.search(r"sig1\s+1\s+burst\s+scoreboard mismatch", plain)
    assert "Compare vs r_base" in plain
    assert re.search(r"new failure\s+burst__2\s+pass -> fail\s+UVM_ERROR=1", plain)

    # Empty jobs payload still renders cleanly without box tables
    buf_empty = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf_empty)
    ui.print_run_summary(
        {
            "schema": 1,
            "run_id": "r_empty",
            "partial": False,
            "summary": {
                "total": 0,
                "passed": 0,
                "duration_s": 0.0,
                "by_status": {},
                "by_category": {},
            },
            "jobs": [],
        },
        fallback_text="FALLBACK_TEXT",
    )
    plain_empty = ansi_re.sub("", buf_empty.getvalue())
    assert "┏" not in plain_empty
    assert "Total (0/0)" in plain_empty
    assert "(no jobs)" in plain_empty

    # 2. --quiet on TTY still renders summary tables; --json stays silent
    buf_q = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf_q)
    ui.setup(quiet=True)
    ui.print_run_summary(payload, fallback_text="FALLBACK_TEXT")
    assert "r_tbl" in buf_q.getvalue()

    buf_j = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf_j)
    ui.setup(json_mode=True)
    ui.print_run_summary(payload, fallback_text="FALLBACK_TEXT")
    assert buf_j.getvalue() == ""

    # 3. Non-TTY mode emits fallback_text cleanly without ANSI escapes
    monkeypatch.undo()
    ui.setup(json_mode=False, quiet=False)
    ui.print_run_summary(payload, fallback_text="FALLBACK_PLAIN\n")
    cap = capsys.readouterr().out
    assert "FALLBACK_PLAIN" in cap
    assert "\x1b[" not in cap


def test_json_mode_suppresses_human_stdout_and_disables_rich(monkeypatch, capsys):
    buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", buf)
    ui.setup(json_mode=True)
    assert ui.use_rich() is False
    ui.info("should not appear")
    ui.status_line("should not appear")
    ui.summary("should not appear")
    shown, omitted = ui.table(["A"], [["1"]])
    assert shown == [["1"]]
    assert omitted == 0
    assert buf.getvalue() == ""

    # Undo stdout monkeypatch before testing capsys stderr capture
    monkeypatch.undo()
    ui.setup(json_mode=True)
    ui.info("x")
    ui.warning("careful")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "[warn] careful\n"


def test_quiet_mode_suppresses_info_status_and_table_but_keeps_summary_and_errors(capsys):
    ui.setup(quiet=True)
    ui.info("hidden info")
    ui.status_line("hidden status")
    ui.table(["A"], [["1"]])
    ui.summary("final summary")
    ui.warning("deprecated case")
    ui.error("bad thing")

    captured = capsys.readouterr()
    assert captured.out == "[info]  final summary\n"
    assert "[warn]  deprecated case\n" in captured.err
    assert "[error] bad thing\n" in captured.err


def test_error_does_not_double_prefix(capsys):
    ui.info("[info] already tagged info")
    ui.warning("warning: legacy warn")
    ui.warning("[warn] already tagged warn")
    ui.error("[error] already formatted")
    ui.error("solouvm: error: legacy prefix")
    ui.error("error: short prefix")
    captured = capsys.readouterr()
    assert captured.out.splitlines() == ["[info]  already tagged info"]
    assert captured.err.splitlines() == [
        "[warn]  legacy warn",
        "[warn]  already tagged warn",
        "[error] already formatted",
        "[error] legacy prefix",
        "[error] short prefix",
    ]


def test_unified_coloring_and_top_level_logging_api(monkeypatch, capsys):
    from solouvm import echo as top_echo
    from solouvm import error as top_error
    from solouvm import info as top_info
    from solouvm import warn as top_warn
    from solouvm.ops import DoctorCheck, format_doctor

    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
    out_buf = _TtyBuffer()
    err_buf = _TtyBuffer()
    monkeypatch.setattr(sys, "stdout", out_buf)
    monkeypatch.setattr(sys, "stderr", err_buf)
    monkeypatch.setenv("TERM", "xterm-256color")

    ui.setup(json_mode=False, quiet=False, verbose=2)
    checks = [
        DoctorCheck(name="python", location="A", ok=True, detail="3.13"),
        DoctorCheck(name="slang", location="A", ok=False, detail="missing", required=False),
        DoctorCheck(
            name="vcs", location="B", ok=False, detail="missing", hint="install vcs", required=True
        ),
    ]
    ui.summary(format_doctor(checks))
    top_info("top info")
    top_echo("top echo", source="custom.py")
    top_warn("top warn")
    top_error("top error")
    ui.command_log(["echo", "hi"])

    tty_out = out_buf.getvalue()
    tty_err = err_buf.getvalue()
    for line in [ln for ln in tty_out.splitlines() if ln.strip()]:
        assert "\x1b[" in line
    for line in [ln for ln in tty_err.splitlines() if ln.strip()]:
        assert "\x1b[" in line

    plain_out = ansi_re.sub("", tty_out)
    plain_err = ansi_re.sub("", tty_err)
    assert "[info]  (A) python: 3.13" in plain_out
    assert "[warn]  (A) slang: missing" in plain_out
    assert "[error] (B) vcs: missing" in plain_out
    assert "[info]  hint: install vcs" in plain_out
    assert "[info]  1/3 checks passed" in plain_out
    assert "[info]  top info" in plain_out
    assert "[info]  [custom.py] top echo" in plain_out
    assert "[warn]  top warn" in plain_err
    assert "[error] top error" in plain_err
    assert "[cmd]   echo hi" in plain_err

    monkeypatch.undo()
    ui.setup(json_mode=False, quiet=False, verbose=2)
    top_info("plain top info")
    top_warn("plain top warn")
    top_error("plain top error")
    ui.command_log(["echo", "plain"])
    cap = capsys.readouterr()
    assert "\x1b[" not in cap.out and "\x1b[" not in cap.err
    assert cap.out == "[info]  plain top info\n"
    assert cap.err == "[warn]  plain top warn\n[error] plain top error\n[cmd]   echo plain\n"


# ---------- ui.py: -vv command tracing (Z-07) ----------


def test_command_log_only_traces_when_verbose_at_least_two(tmp_path, capsys):
    log_file = tmp_path / ".solouvm" / "solouvm.log"
    ui.setup(verbose=1, log_file=log_file)
    ui.command_log(["echo", "ignored"])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert not log_file.exists()

    ui.setup(verbose=2, log_file=log_file, json_mode=True)
    ui.command_log(["ssh", "simbox01", "make build"])
    ui.command_log("rsync -a src dst")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ssh simbox01 'make build'" in captured.err
    assert "rsync -a src dst" in captured.err

    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "ssh simbox01 'make build'" in lines[0]
    assert "rsync -a src dst" in lines[1]
    # ISO 8601 timestamp prefix with timezone offset
    assert "T" in lines[0].split(" ", 1)[0]


# ---------- ui.py: table & format_table ----------


def test_format_table_and_table_truncation(capsys):
    assert ui.format_table([], []) == ""
    assert ui.format_table(["JOB", "CASE"], []) == "JOB  CASE"
    rendered = ui.format_table(["JOB", "DETAIL"], [["j1", "first line\nsecond line"]])
    assert rendered == "JOB  DETAIL\nj1   first line\n     second line"

    rows = [[f"job_{i}", f"case_{i}"] for i in range(10)]
    ui.setup(limit=5)
    shown, omitted = ui.table(["JOB", "CASE"], rows)
    assert len(shown) == 5
    assert omitted == 5
    out = capsys.readouterr().out
    assert "JOB    CASE\njob_0  case_0" in out
    assert "job_4" in out
    assert "job_5" not in out

    shown_all, omitted_none = ui.table(["JOB", "CASE"], rows, limit=0)
    assert len(shown_all) == 10
    assert omitted_none == 0
    assert "job_9" in capsys.readouterr().out


# ---------- output.py ----------


def test_truncate_items():
    items = list(range(10))
    kept, trunc = output.truncate_items(items, 5, more="solouvm list --limit 0")
    assert kept == [0, 1, 2, 3, 4]
    assert trunc == {"omitted": 5, "more": "solouvm list --limit 0"}

    kept_all, trunc_none = output.truncate_items(items, 0, more="solouvm list --limit 0")
    assert kept_all == items
    assert trunc_none is None

    kept_exact, trunc_exact = output.truncate_items(items, 10, more="x")
    assert kept_exact == items
    assert trunc_exact is None

    with pytest.raises(ValueError, match="limit"):
        output.truncate_items(items, -1, more="x")


def test_emit_json_key_order_and_utf8(capsys):
    output.emit_json(
        "list",
        {"msg": "中文测试", "jobs": []},
        truncated={"omitted": 5, "more": "solouvm list --limit 0"},
        next_=["solouvm gen --tag nightly"],
    )
    raw = capsys.readouterr().out
    assert raw.endswith("\n")
    assert "中文测试" in raw  # ensure_ascii=False

    parsed = json.loads(raw)
    assert list(parsed.keys()) == ["schema", "command", "ok", "data", "truncated", "next"]
    assert parsed == {
        "schema": 1,
        "command": "list",
        "ok": True,
        "data": {"msg": "中文测试", "jobs": []},
        "truncated": {"omitted": 5, "more": "solouvm list --limit 0"},
        "next": ["solouvm gen --tag nightly"],
    }


def test_emit_event_jsonl(capsys):
    output.emit_event("job_done", job_id="burst__4417", status="pass", msg="成功")
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1
    assert "成功" in lines[0]
    parsed = json.loads(lines[0])
    assert list(parsed.keys()) == ["schema", "event", "job_id", "status", "msg"]
    assert parsed["schema"] == 1
    assert parsed["event"] == "job_done"

    with pytest.raises(ValueError, match="reserved"):
        output.emit_event("job_done", schema=2)


def test_emit_next_modes(capsys):
    ui.setup(json_mode=False, quiet=False)
    output.emit_next(["solouvm gen --tag nightly", "solouvm validate"])
    assert capsys.readouterr().out == (
        "[info]  next: solouvm gen --tag nightly\n[info]  next: solouvm validate\n"
    )

    ui.setup(quiet=True)
    output.emit_next(["solouvm gen"])
    assert capsys.readouterr().out == ""

    ui.setup(json_mode=True)
    output.emit_next(["solouvm gen"])
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("tty", [False, True])
def test_mixed_tagged_output_uses_one_text_column(monkeypatch, tty):
    stdout = _TtyBuffer() if tty else io.StringIO()
    stderr = _TtyBuffer() if tty else io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "120")
    ui.setup()

    long_text = " ".join(["details"] * 16)
    ui.stage_start("gen", long_text)
    ui.stage_done("gen", "planned")
    ui.stage_info("build", "failed", ok=False)
    ui.summary("[info] generated run")
    ui.echo("persistent", source="hook.py")
    ui.hook_notice("post", "gen", "", status="done")
    output.emit_next([f"solouvm gen {long_text}"])
    ui.warning(long_text)
    ui.error("[error] invalid\n[info] hint: try again")

    ansi = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
    lines = ansi.sub("", stdout.getvalue() + stderr.getvalue()).splitlines()
    tagged = [re.match(r"^\[\w+\]\s+(\S)", line) for line in lines if line.startswith("[")]
    assert len(tagged) == 10
    assert all(match is not None and match.start(1) == 8 for match in tagged)
    assert all(len(line) <= 100 for line in lines)
    assert sum(line.startswith(" " * 8) for line in lines) == 3


def test_fail_json_and_human_modes(capsys):
    err = ConfigError(
        "unknown key 'regres' in CFG",
        code="CFG_UNKNOWN_KEY",
        file="solouvm.conf.py",
        line=12,
        hint="did you mean 'regress'?",
    )

    ui.setup(json_mode=True)
    code = output.fail(err, command="gen")
    assert code == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    parsed = json.loads(captured.out)
    assert list(parsed.keys()) == ["schema", "command", "ok", "error"]
    assert parsed["schema"] == 1
    assert parsed["command"] == "gen"
    assert parsed["ok"] is False
    assert list(parsed["error"].keys()) == ["code", "message", "file", "line", "hint"]
    assert parsed["error"] == err.to_dict()

    ui.setup(json_mode=False)
    code = output.fail(err, command="gen")
    assert code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "[error] solouvm.conf.py:12: unknown key 'regres' in CFG\n"
        "[info]  hint: did you mean 'regress'?\n"
    )


def test_fail_exit_codes():
    ui.setup(json_mode=False)
    assert output.fail(SolouvmError("failed", code="TESTS_FAILED")) == 1
    assert output.fail(SolouvmError("stopped", code="INTERRUPTED")) == 130
    assert output.fail(BuildError("compile failed")) == 2


# ---------- roles.py ----------


@pytest.mark.parametrize(
    "command", sorted(roles.TRIAGE_READONLY_COMMANDS | roles.TRIAGE_WRITE_COMMANDS)
)
def test_triage_allowed_commands(command):
    assert command in roles.ROLE_ALLOWED["triage"]
    assert command in roles.ROLE_ALLOWED["main"]
    roles.check_role("triage", command)
    roles.check_role("main", command)


@pytest.mark.parametrize(
    "command",
    [
        "gen",
        "build",
        "run",
        "regress",
        "rerun",
        "stop",
        "clean",
        "judge",
        "report",
        "check",
        "init",
        "doctor",
        "new",
        "uvm sync",
        "triage plan",
        "triage review",
        "todo done",
        "doc",
        "cov merge",
        "cov report",
        "bisect",
    ],
)
def test_triage_denied_commands(command):
    assert command not in roles.ROLE_ALLOWED["triage"]
    roles.check_role("main", command)
    with pytest.raises(RoleError) as exc_info:
        roles.check_role("triage", command)
    assert exc_info.value.code == "ROLE_DENIED"
    assert exc_info.value.exit_code == 2
    assert exc_info.value.hint


def test_unknown_role_rejected():
    with pytest.raises(RoleError) as exc_info:
        roles.check_role("reviewer", "list")
    assert exc_info.value.code == "ROLE_DENIED"
    assert exc_info.value.exit_code == 2


def test_main_role_allows_custom_or_future_commands():
    roles.check_role("main", "future-subcommand")


# ---------- __main__.py ----------


def test_dunder_main_imports_without_cli_and_delegates(monkeypatch):
    import solouvm.__main__ as entry

    fake_cli = types.ModuleType("solouvm.cli")
    seen: list[list[str] | None] = []

    def fake_cli_main(argv=None):
        seen.append(argv)
        return 7

    fake_cli.main = fake_cli_main
    monkeypatch.setitem(sys.modules, "solouvm.cli", fake_cli)
    assert entry.main(["--version"]) == 7
    assert seen == [["--version"]]


# ---------- task-17: horizontal alignment, <=100 cols, '-' empty, JSON unchanged ----------


def test_format_table_right_align_empty_dash_and_wrap_width():
    rendered = ui.format_table(
        ["ID", "SEED", "RATE", "NOTE"],
        [
            ["1", "4417", "100.0%", ""],
            ["20", "7", "5.5%", None],  # type: ignore[list-item]
            [
                "300",
                "12",
                "-",
                "this is a very long descriptive note that should wrap cleanly across lines "
                "without ever exceeding one hundred terminal columns",
            ],
        ],
    )
    lines = rendered.splitlines()
    assert lines[0] == "ID   SEED    RATE  NOTE"
    assert lines[1] == "1    4417  100.0%  -"
    assert lines[2] == "20      7    5.5%  -"
    assert all(len(ln) <= 100 for ln in lines)
    assert "exceeding" in rendered and "columns" in rendered


def test_format_kv_vertical_empty_and_wrap():
    rendered = ui.format_kv(
        [
            ("RUN", "20261130-000000-abcd"),
            ("SIMULATOR", ""),
            ("DETAIL", "word " * 25),
        ]
    )
    lines = rendered.splitlines()
    assert lines[0].startswith("RUN       : 20261130-000000-abcd")
    assert lines[1] == "SIMULATOR : -"
    assert all(len(ln) <= 100 for ln in lines)


def test_cli_aligned_outputs_and_json_unchanged(tmp_path, monkeypatch, capsys):
    import json
    import subprocess
    from datetime import datetime, timezone

    from solouvm.cli import main
    from solouvm.init import init_project
    from solouvm.model import Job, Plan, Result
    from solouvm.plan import write_plan
    from solouvm.report import results_to_payload, write_reports

    repo = tmp_path / "vip_repo"
    (repo / "filelist.py").parent.mkdir(parents=True, exist_ok=True)
    (repo / "filelist.py").write_text('FILES = ["vip.sv"]\n', encoding="utf-8")
    (repo / "vip.sv").write_text("package vip; endpackage\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    proj = tmp_path / "proj"
    init_project(root=proj, simulator="fake")
    (proj / "solouvm.conf.py").write_text(
        f"""CFG = {{
    "top": "tb_top",
    "simulators": [{{"name": "fake", "builtin": "fake"}}],
    "pkgs": {{"project": {{"path": "."}}, "vip": {{"git": {str(repo)!r}, "ref": "main"}}}},
    "use": [use("vip"), use("project")],
}}
""",
        encoding="utf-8",
    )
    (proj / "case.py").write_text(
        "from solouvm import Case\n"
        "CASES = [\n"
        '    Case(name="smoke", uvm_test="axi_smoke_test", seeds=[1, 4417]),\n'
        '    Case(name="burst", uvm_test="axi_burst_test", tags=["nightly"], seeds=[2]),\n'
        "]\n",
        encoding="utf-8",
    )

    # pkg sync + pkg list + files + plan
    assert main(["-c", str(proj), "pkg", "sync"]) == 0
    sync_out = capsys.readouterr().out
    assert "ORDER" in sync_out and "NAME" in sync_out and "STATUS" in sync_out
    assert all(len(ln) <= 100 for ln in sync_out.splitlines())

    assert main(["-c", str(proj), "pkg", "list"]) == 0
    pkg_out = capsys.readouterr().out
    assert "NAME" in pkg_out and "SIMULATORS" in pkg_out
    assert all(len(ln) <= 100 for ln in pkg_out.splitlines())

    assert main(["-c", str(proj), "files"]) == 0
    files_out = capsys.readouterr().out
    assert "PKG" in files_out and "GROUP" in files_out

    assert main(["-c", str(proj), "plan"]) == 0
    preview_out = capsys.readouterr().out
    preview_lines = preview_out.splitlines()
    assert preview_lines[0].startswith("JOB") and "SEED" in preview_lines[0]
    assert "smoke__1" in preview_out and "-" in preview_out
    assert all(len(ln) <= 100 for ln in preview_lines)

    # Create a run + results to test status, status --run, history, report
    run_id = "20261130-120000-test"
    rdir = proj / ".solouvm" / "runs" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    plan = Plan(
        run_id=run_id,
        created_at=datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
        parent_run=None,
        provider="local",
        selection={},
        builds={"default": "b1"},
        jobs=[
            Job(
                job_id="smoke__1",
                case="smoke",
                seed=1,
                build="default",
                uvm_test="axi_smoke_test",
                params={},
                opts=[],
                env={},
                timeout_s=60.0,
                hang_s=None,
                retry=0,
                expect_fail=False,
                tags=(),
                dir=f".solouvm/runs/{run_id}/smoke__1",
            )
        ],
        simulator="fake",
        sim_builtin="fake",
    )
    write_plan(rdir / "plan.json", plan)
    payload = results_to_payload(
        [
            Result(
                job_id="smoke__1",
                case="smoke",
                seed=1,
                status="pass",
                judged_status="pass",
                raw_status="pass",
                category=None,
                reason="clean",
                attempts=[{"try": 1, "status": "pass", "duration_s": 0.5, "wave": False}],
            )
        ],
        run_id=run_id,
        simulator="fake",
        partial=False,
        judged_at=datetime(2026, 11, 30, 12, 1, tzinfo=timezone.utc),
    )
    write_reports(rdir, payload, formats=("json", "text"))

    assert main(["-c", str(proj), "status"]) == 0
    st_list = capsys.readouterr().out
    assert "RUN" in st_list and "SIMULATOR" in st_list and run_id in st_list
    assert all(len(ln) <= 100 for ln in st_list.splitlines())

    assert main(["-c", str(proj), "status", "--run", run_id]) == 0
    st_one = capsys.readouterr().out
    assert "RUN       : " + run_id in st_one
    assert "SIMULATOR : fake" in st_one
    assert all(len(ln) <= 100 for ln in st_one.splitlines())

    assert main(["-c", str(proj), "history"]) == 0
    hist_out = capsys.readouterr().out
    assert "RUN_ID" in hist_out and "PASSED" in hist_out and "1/1" in hist_out
    assert all(len(ln) <= 100 for ln in hist_out.splitlines())

    assert main(["-c", str(proj), "history", "smoke"]) == 0
    chist_out = capsys.readouterr().out
    assert "RUN_ID" in chist_out and "0.500s" in chist_out
    assert all(len(ln) <= 100 for ln in chist_out.splitlines())

    assert main(["-c", str(proj), "report", "--run", run_id]) == 0
    rep_out = capsys.readouterr().out
    assert "JOB" in rep_out and "Slowest jobs" in rep_out
    assert all(len(ln) <= 100 for ln in rep_out.splitlines())

    # cov report aligned table + JSON unchanged
    monkeypatch.setattr(
        "solouvm.cli.cov_report",
        lambda **kw: {
            "run_id": run_id,
            "simulator": "fake",
            "merged_dir": ".solouvm/runs/cov",
            "report_dir": ".solouvm/runs/cov/report",
            "tool": "fake",
            "metrics": {"total": 87.5, "line": 92.3},
            "output": "Total: 87.50%\nLine: 92.30%\n",
        },
    )
    assert main(["-c", str(proj), "cov", "report", "--run", run_id]) == 0
    cov_out = capsys.readouterr().out
    assert "METRIC  COVERAGE" in cov_out
    assert "total     87.50%" in cov_out
    assert "line      92.30%" in cov_out
    assert all(len(ln) <= 100 for ln in cov_out.splitlines())

    assert main(["-c", str(proj), "--json", "cov", "report", "--run", run_id]) == 0
    cov_json = json.loads(capsys.readouterr().out)
    assert cov_json["ok"] is True
    assert cov_json["data"]["metrics"] == {"total": 87.5, "line": 92.3}

    assert main(["-c", str(proj), "--json", "plan"]) == 0
    preview_json = json.loads(capsys.readouterr().out)
    assert preview_json["data"]["total_jobs"] == 3
    assert set(preview_json["data"]["jobs"][0].keys()) == {
        "job_id",
        "case",
        "alias",
        "seed",
        "build",
        "tags",
        "stage",
    }

    for json_cmd in (
        ["pkg", "list"],
        ["pkg", "sync"],
        ["files"],
        ["status"],
        ["history"],
        ["report", "--run", run_id],
    ):
        assert main(["-c", str(proj), "--json", *json_cmd]) == 0
        env = json.loads(capsys.readouterr().out)
        assert list(env.keys()) == ["schema", "command", "ok", "data", "truncated", "next"]
        assert env["ok"] is True

    assert main(["help"]) == 0
    help_out = capsys.readouterr().out
    assert "TOPIC" in help_out
    assert all(len(ln) <= 100 for ln in help_out.splitlines())
