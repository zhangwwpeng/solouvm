"""Tests for solouvm.providers (task 16 + M2/M4 ssh, lsf, rsync, git, plugins, prefilter)."""

from __future__ import annotations

import inspect
import json
import os
import shlex
import shutil
import subprocess
import sys
import textwrap
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from solouvm import ui
from solouvm.backends import get_backend
from solouvm.config import load_config
from solouvm.errors import ConfigError, InfraError
from solouvm.judge.prefilter import extract_keywords, extract_literal, keywords_for
from solouvm.judge.rules import Verdict, decide
from solouvm.judge.scan import scan
from solouvm.model import Case, Checks, Expect, Facts, Job, Plan, Waiver
from solouvm.pipeline import _LogTailer
from solouvm.providers import (
    GitSync,
    LocalTransport,
    LsfLauncher,
    MakeLauncher,
    NoneSync,
    Provider,
    RsyncSync,
    SshTransport,
    get_provider,
    known_kinds,
    load_plugins,
    register_launcher,
    register_sync,
    register_transport,
)
from solouvm.providers.base import ProviderRegistry


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def _make_plan(run_id: str = "20261118-120000-abcd") -> Plan:
    return Plan(
        run_id=run_id,
        created_at=datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc),
        parent_run=None,
        provider="local",
        selection={"case": [], "tag": []},
        builds={"default": "a1b2c3d4"},
        jobs=[
            Job(
                job_id="smoke__1",
                case="smoke",
                seed=1,
                build="default",
                uvm_test="smoke_test",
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
    )


def _install_stub(bin_dir: Path, name: str, script: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = bin_dir / name
    header = "#!/usr/bin/env bash\nset -euo pipefail\n"
    target.write_text(header + textwrap.dedent(script), encoding="utf-8")
    target.chmod(0o755)
    return target


# ---------------------------------------------------------------- get_provider / local


def test_get_provider_default_local(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _write(
        proj / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top"}\n',
    )
    cfg = load_config(proj)
    prov = get_provider(cfg)
    assert isinstance(prov, Provider)
    assert prov.name == "local"
    assert isinstance(prov.transport, LocalTransport)
    assert isinstance(prov.launcher, MakeLauncher)
    assert isinstance(prov.sync, NoneSync)
    assert prov.setup == ""


def test_get_provider_cli_override(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _write(
        proj / "solouvm.conf.py",
        """
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "top": "tb_top",
            "providers": {
                "farm": {
                    "launcher": {"kind": "lsf", "queue": "normal"},
                    "setup": "module load vcs",
                }
            },
        }
        """,
    )
    cfg = load_config(proj)
    assert get_provider(cfg).name == "local"
    farm = get_provider(cfg, "farm")
    assert farm.name == "farm"
    assert isinstance(farm.launcher, LsfLauncher)
    assert farm.launcher.queue == "normal"
    assert farm.setup == "module load vcs"

    cli_cfg = load_config(proj, cli={"provider": "farm"})
    assert get_provider(cli_cfg).name == "farm"


def test_get_provider_unknown_raises_cfg_invalid(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    _write(
        proj / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top"}\n',
    )
    cfg = load_config(proj)
    with pytest.raises(ConfigError) as exc_info:
        get_provider(cfg, "missing_box")
    assert exc_info.value.code == "CFG_INVALID"
    assert "local" in exc_info.value.message


# ---------------------------------------------------------------- LocalTransport


def test_local_exec_success_and_failure(tmp_path: Path) -> None:
    t = LocalTransport()
    assert t.exec(["true"], cwd=str(tmp_path)) == 0

    with pytest.raises(InfraError) as exc_info:
        t.exec(["false"], cwd=str(tmp_path))
    assert exc_info.value.code == "PROVIDER_FAILED"
    assert "false" in exc_info.value.message
    assert "1" in exc_info.value.message

    assert t.exec(["false"], cwd=str(tmp_path), check=False) == 1

    with pytest.raises(InfraError) as missing_exc:
        t.exec(["definitely-no-such-solouvm-cmd"], cwd=str(tmp_path))
    assert missing_exc.value.code == "PROVIDER_FAILED"
    assert "definitely-no-such-solouvm-cmd" in missing_exc.value.message


def test_local_exec_output_and_capture(tmp_path: Path) -> None:
    t = LocalTransport(root=tmp_path)
    rc, out = t.exec_output(["sh", "-c", "echo hi; echo err >&2"], cwd=".")
    assert rc == 0
    assert "hi" in out and "err" in out

    rc2, stdout, stderr = t.exec_capture(["sh", "-c", "echo out; echo bad >&2"], cwd=".")
    assert rc2 == 0
    assert stdout.strip() == "out"
    assert stderr.strip() == "bad"


def test_local_exec_captures_routes_and_reports_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    t = LocalTransport(root=tmp_path)
    ui.reset()
    try:
        ui.setup()
        assert t.exec(["sh", "-c", "echo out_line; echo err_line >&2"], cwd=".") == 0
        shown = capsys.readouterr()
        assert "out_line" in shown.out
        assert "err_line" in shown.out
        assert shown.err == ""

        progress = "printf 'progress 10%%\\rprogress 20%%\\r\\nkeep\\n'"
        assert t.exec(["sh", "-c", progress], cwd=".") == 0
        routed = capsys.readouterr().out
        assert "progress 10%" not in routed
        assert routed.count("progress 20%") == 1
        assert "keep" in routed

        failing = "printf 'before\\n'; printf 'fatal_tail\\n' >&2; exit 9"
        with pytest.raises(InfraError) as exc_info:
            t.exec(["sh", "-c", failing], cwd=".")
        assert "exit code 9" in exc_info.value.message
        assert "fatal_tail" in exc_info.value.message
        capsys.readouterr()

        for mode in ({"json_mode": True}, {"quiet": True}):
            ui.setup(**mode)
            assert t.exec(["sh", "-c", "echo hidden; echo hidden_err >&2"], cwd=".") == 0
            silent = capsys.readouterr()
            assert silent.out == ""
            assert silent.err == ""
    finally:
        ui.reset()


def test_local_spawn_terminate(tmp_path: Path) -> None:
    t = LocalTransport()
    proc = t.spawn(["sleep", "10"], cwd=str(tmp_path))
    assert proc.pid > 0
    assert proc.poll() is None
    proc.terminate()
    rc = proc.wait(timeout=5)
    assert rc != 0


def test_local_read_lines_streaming_and_filters(tmp_path: Path) -> None:
    log = tmp_path / "sim.log"
    log.write_bytes(b"header\n\nUVM_INFO a.sv(1): ok\n\nUVM_ERROR b.sv(9): bad \xff\nfooter\n")
    t = LocalTransport()

    assert "yield" in inspect.getsource(LocalTransport.read_lines)
    gen = t.read_lines(str(log))
    assert inspect.isgenerator(gen)

    all_lines = list(gen)
    assert all_lines == [
        (1, "header"),
        (2, ""),
        (3, "UVM_INFO a.sv(1): ok"),
        (4, ""),
        (5, "UVM_ERROR b.sv(9): bad \ufffd"),
        (6, "footer"),
    ]
    assert list(t.read_lines(str(log), keywords=["UVM_ERROR"])) == [
        (5, "UVM_ERROR b.sv(9): bad \ufffd")
    ]
    assert list(t.read_lines(str(log), lines=(3, 5))) == [
        (3, "UVM_INFO a.sv(1): ok"),
        (4, ""),
        (5, "UVM_ERROR b.sv(9): bad \ufffd"),
    ]
    assert t.line_count(str(log)) == 6
    assert t.line_count(str(tmp_path / "absent.log")) is None


@pytest.mark.parametrize(
    "content,expected",
    [(b"", True), (b"done\n", True), (b"partial", False), (b"done\npartial", False)],
)
def test_local_last_line_complete(tmp_path: Path, content: bytes, expected: bool) -> None:
    log = tmp_path / "sim.log"
    log.write_bytes(content)
    transport = LocalTransport()
    assert transport.last_line_complete(str(log)) is expected
    assert transport.last_line_complete(str(tmp_path / "absent.log")) is True


@pytest.mark.parametrize(
    "content,expected",
    [(b"", 0), (b"only", 1), (b"a\nb\n", 2), (b"a\nb\nc", 3)],
)
def test_ssh_line_count_matches_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, expected: int
) -> None:
    bin_dir, _calls_log, remote_root = _setup_ssh_stub(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    ssh = SshTransport(host="simbox", workdir=str(remote_root))
    (remote_root / "sim.log").write_bytes(content)
    local = tmp_path / "sim.log"
    local.write_bytes(content)
    assert ssh.line_count("sim.log") == expected
    assert LocalTransport().line_count(str(local)) == expected


@pytest.mark.parametrize(
    "content",
    [
        b"a\r\nb\r\n",
        b"Building 10%\rBuilding 50%\nUVM_FATAL boom\n",
        b"ok\r\nprogress\rUVM_ERROR bad\nnext\n",
        b"start\nprogress\x00UVM_ERROR bad\nUVM_FATAL end\x00tail",
        b"a\rb\n",
        b"\n\n\n",
        b"a\r\n\r\nb\r\n",
        b"a\nb\nc",
        b"a\r",
        b"",
        "中文\nx\r\n".encode(),
    ],
)
def test_ssh_and_local_read_lines_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    bin_dir, _calls_log, remote_root = _setup_ssh_stub(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    ssh = SshTransport(host="simbox", workdir=str(remote_root))
    (remote_root / "sim.log").write_bytes(content)
    local = tmp_path / "sim.log"
    local.write_bytes(content)
    transport = LocalTransport()

    assert list(ssh.read_lines("sim.log")) == list(transport.read_lines(str(local)))
    assert list(ssh.read_lines("sim.log", lines=(2, 3))) == list(
        transport.read_lines(str(local), lines=(2, 3))
    )
    assert list(ssh.read_lines("sim.log", keywords=["UVM_"])) == list(
        transport.read_lines(str(local), keywords=["UVM_"])
    )
    assert ssh.line_count("sim.log") == transport.line_count(str(local))


def test_ssh_tailer_tracks_split_writes_and_rotation(tmp_path: Path, monkeypatch) -> None:
    bin_dir, _, remote_root = _setup_ssh_stub(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    ssh = SshTransport(host="simbox", workdir=str(remote_root))
    tailer = _LogTailer(ssh, tmp_path)
    log = remote_root / "sim.log"
    log.write_bytes(b"start\r\nprogress\x00UVM_ERR")
    assert tailer.drain("sim.log") == ["start"]
    with log.open("ab") as handle:
        handle.write(b"OR bad\n")
    assert tailer.drain("sim.log") == ["progress\x00UVM_ERROR bad"]
    log.write_bytes(b"new\nUVM_FATAL end")
    assert tailer.drain("sim.log") == ["new"]
    assert tailer.drain("sim.log", flush=True) == ["UVM_FATAL end"]
    assert tailer.drain("sim.log", flush=True) == []


def test_ssh_last_line_complete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir, _calls_log, remote_root = _setup_ssh_stub(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    ssh = SshTransport(host="simbox", workdir=str(remote_root))
    remote_root.mkdir(parents=True, exist_ok=True)
    target = remote_root / "sim.log"
    target.write_bytes(b"ERR")
    assert ssh.last_line_complete("sim.log") is False
    target.write_bytes(b"ERROR bad\n")
    assert ssh.last_line_complete("sim.log") is True
    target.write_bytes(b"")
    assert ssh.last_line_complete("sim.log") is True
    assert ssh.last_line_complete("absent.log") is True


def test_local_read_many_put_exists_rm_tree(tmp_path: Path) -> None:
    t = LocalTransport()
    target = tmp_path / "nested" / "dir" / "a.facts"
    assert t.exists(str(target)) is False
    t.put(str(target), b"state=done\n")
    assert t.exists(str(target)) is True

    other = tmp_path / "nested" / "dir" / "b.facts"
    t.put(str(other), b"state=running\n")
    (tmp_path / "nested" / "dir" / "sub.facts").mkdir()  # directory should be skipped

    many = t.read_many(str(tmp_path / "nested" / "dir" / "*.facts"))
    assert many == {
        str(target): "state=done\n",
        str(other): "state=running\n",
    }

    t.rm_tree(str(tmp_path / "nested"))
    assert t.exists(str(tmp_path / "nested")) is False


def test_ui_command_log_integration(tmp_path: Path) -> None:
    log_file = tmp_path / "solouvm.log"
    ui.reset()
    ui.setup(verbose=2, log_file=log_file)
    try:
        t = LocalTransport()
        t.exec(["true"], cwd=str(tmp_path))
        content = log_file.read_text(encoding="utf-8")
        assert "true" in content
    finally:
        ui.reset()


# ---------------------------------------------------------------- MakeLauncher & NoneSync


def test_make_launcher_and_none_sync(tmp_path: Path) -> None:
    plan = _make_plan()
    launcher = MakeLauncher()
    assert launcher.make_vars(plan) == {}
    assert launcher.jobs(8) == 8
    launcher.stop(LocalTransport(), plan.run_id)

    before = set(tmp_path.iterdir())
    NoneSync().push(LocalTransport(), str(tmp_path), ["a.txt"])
    assert set(tmp_path.iterdir()) == before


# ---------------------------------------------------------------- LsfLauncher


def test_lsf_launcher_vars_jobs_and_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _make_plan("run_42")
    launcher = LsfLauncher(queue="normal", resources="rusage[mem=8000]", extra=["-P", "asic"])
    vars_dict = launcher.make_vars(plan)
    assert set(vars_dict) == {"SUBMIT"}
    submit = vars_dict["SUBMIT"]
    assert submit.startswith("bsub -K ")
    assert "-q normal" in submit
    assert "-R 'rusage[mem=8000]'" in submit
    assert "-P asic" in submit
    assert "-J 'solouvm_run_42_$(notdir $@)'" in submit
    assert launcher.jobs(16) == 16

    calls_file = tmp_path / "bkill.log"
    bin_dir = tmp_path / "bin"
    _install_stub(
        bin_dir,
        "bkill",
        f'printf "%s\\n" "$*" >> {shlex.quote(str(calls_file))}\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    launcher.stop(LocalTransport(), "run_42")
    assert calls_file.read_text(encoding="utf-8").strip() == "-J solouvm_run_42_*"

    if shutil.which("make") is not None:
        mk = tmp_path / "run.mk"
        mk.write_text("SUBMIT ?=\nrun/smoke__1:\n\t@printf '%s\\n' $(SUBMIT)\n", encoding="utf-8")
        # Verify Make expands $(notdir $@) cleanly to smoke__1
        proc = subprocess.run(
            ["make", "-C", str(tmp_path), "-f", "run.mk", f"SUBMIT={submit}", "run/smoke__1"],
            capture_output=True,
            text=True,
            check=False,
        )
        # Note: bsub isn't executed here since recipe prints args or use echo wrapper:
        mk2 = tmp_path / "check.mk"
        mk2.write_text("SUBMIT ?=\nrun/smoke__1:\n\techo $(SUBMIT)\n", encoding="utf-8")
        sub_echo = submit.replace("bsub ", "", 1)
        proc2 = subprocess.run(
            ["make", "-C", str(tmp_path), "-f", "check.mk", f"SUBMIT={sub_echo}", "run/smoke__1"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "solouvm_run_42_smoke__1" in proc2.stdout
        _ = proc


# ---------------------------------------------------------------- SshTransport


def test_ssh_read_lines_drains_large_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = SshTransport(host="stub", workdir="/tmp")
    script = "import sys; sys.stderr.write('x' * 2000000); print('OK')"
    monkeypatch.setattr(transport, "_ssh_base", lambda **kwargs: [sys.executable, "-c", script])
    assert list(transport.read_lines("sim.log", timeout=3)) == [(1, "OK")]


def _setup_ssh_stub(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create an executable ``ssh`` stub that records calls and runs remote_cmd locally."""
    bin_dir = tmp_path / "bin"
    log_file = tmp_path / "ssh_calls.jsonl"
    remote_root = tmp_path / "remote_b"
    remote_root.mkdir(parents=True, exist_ok=True)
    helper = tmp_path / "ssh_stub.py"
    helper.write_text(
        textwrap.dedent(
            """
            import json
            import subprocess
            import sys

            log_path = sys.argv[1]
            args = sys.argv[2:]
            opts = []
            i = 0
            while i < len(args) and args[i].startswith("-"):
                opts.append(args[i])
                if args[i] in ("-p", "-o", "-i", "-l", "-F") and i + 1 < len(args):
                    opts.append(args[i + 1])
                    i += 2
                else:
                    i += 1
            host = args[i] if i < len(args) else ""
            cmd = args[i + 1] if i + 1 < len(args) else ""
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"opts": opts, "host": host, "cmd": cmd}) + "\\n")
            proc = subprocess.run(["sh", "-c", cmd])
            sys.exit(proc.returncode)
            """
        ),
        encoding="utf-8",
    )
    _install_stub(
        bin_dir,
        "ssh",
        f'exec python3 {shlex.quote(str(helper))} {shlex.quote(str(log_file))} "$@"\n',
    )
    return bin_dir, log_file, remote_root


def test_ssh_validation() -> None:
    with pytest.raises(ConfigError) as e1:
        SshTransport(host="", workdir="/w")
    assert e1.value.code == "CFG_INVALID"
    with pytest.raises(ConfigError) as e2:
        SshTransport(host="simbox", workdir="  ")
    assert e2.value.code == "CFG_INVALID"


def test_ssh_op_timeout_validation_and_zero_disables() -> None:
    assert SshTransport(host="simbox", workdir="/w").op_timeout == 60.0
    assert SshTransport(host="simbox", workdir="/w", op_timeout=0).op_timeout is None
    assert SshTransport(host="simbox", workdir="/w", op_timeout=None).op_timeout is None
    assert SshTransport(host="simbox", workdir="/w", op_timeout=1.5).op_timeout == 1.5

    for invalid in (-1, 10**400, -(10**400), float("nan"), float("inf"), True, "1"):
        with pytest.raises(ConfigError) as exc:
            SshTransport(host="simbox", workdir="/w", op_timeout=invalid)  # type: ignore[arg-type]
        assert exc.value.code == "CFG_INVALID"
        assert "finite number >= 0 or None" in exc.value.message


def test_ssh_transport_operations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir, calls_log, remote_root = _setup_ssh_stub(tmp_path)
    local_root = tmp_path / "local_a"
    local_root.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    ssh = SshTransport(
        host="simbox",
        workdir=str(remote_root),
        ssh_opts=["-p", "2222"],
        root=local_root,
    )

    # put + exists
    assert ssh.exists("sub/hello.txt") is False
    ssh.put(str(local_root / "sub" / "hello.txt"), b"alpha\nbeta\nUVM_ERROR hit\ngamma")
    assert ssh.exists("sub/hello.txt") is True
    assert (remote_root / "sub" / "hello.txt").read_text(encoding="utf-8") == (
        "alpha\nbeta\nUVM_ERROR hit\ngamma"
    )

    # exec
    assert ssh.exec(["test", "-f", "hello.txt"], cwd="sub") == 0
    assert ssh.exec(["false"], cwd=".", check=False) == 1
    with pytest.raises(InfraError) as exc_exec:
        ssh.exec(["false"], cwd=".")
    assert exc_exec.value.code == "PROVIDER_FAILED"

    # spawn
    proc = ssh.spawn(["sleep", "5"], cwd=".")
    assert proc.poll() is None
    proc.terminate()
    assert proc.wait(timeout=5) != 0

    # read_lines: keywords (with grep -n -F and -C), bounded range, full stream
    assert inspect.isgenerator(ssh.read_lines("sub/hello.txt"))
    assert list(ssh.read_lines("sub/hello.txt", keywords=["UVM_"])) == [(3, "UVM_ERROR hit")]
    # grep rc == 1 (no matches) -> empty, no error!
    assert list(ssh.read_lines("sub/hello.txt", keywords=["NO_SUCH_TOKEN"])) == []
    # grep rc >= 2 (missing file) -> InfraError
    with pytest.raises(InfraError):
        list(ssh.read_lines("sub/missing.txt", keywords=["UVM_"]))

    assert list(ssh.read_lines("sub/hello.txt", lines=(2, 3))) == [
        (2, "beta"),
        (3, "UVM_ERROR hit"),
    ]
    assert list(ssh.read_lines("sub/hello.txt")) == [
        (1, "alpha"),
        (2, "beta"),
        (3, "UVM_ERROR hit"),
        (4, "gamma"),
    ]

    # line_count
    assert ssh.line_count("sub/hello.txt") == 4  # counts final line without newline
    assert ssh.line_count("sub/missing.txt") is None

    # read_many (multiple files, including no trailing newline, and zero matches)
    ssh.put("runs/r1/j1/try1/job.facts", b"state=done\nrc=0")
    ssh.put("runs/r1/j2/try1/job.facts", b"state=running\n")
    facts = ssh.read_many("runs/r1/*/try*/job.facts")
    assert facts == {
        str(remote_root / "runs/r1/j1/try1/job.facts"): "state=done\nrc=0",
        str(remote_root / "runs/r1/j2/try1/job.facts"): "state=running\n",
    }
    assert ssh.read_many("runs/r1/*/try*/nope.facts") == {}

    # Inspect recorded ssh calls to confirm compression -C and grep -n -F
    recorded = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    grep_calls = [c for c in recorded if "grep -n -F" in c["cmd"]]
    assert grep_calls
    assert "-C" in grep_calls[0]["opts"]
    assert "-p" in grep_calls[0]["opts"]
    assert "2222" in grep_calls[0]["opts"]

    # kill_pgid / stop_pgid
    ssh.stop_pgid(999999)
    recorded_after = [
        json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()
    ]
    assert "kill -TERM -999999" in recorded_after[-1]["cmd"]

    # rm_tree
    ssh.rm_tree("sub")
    assert ssh.exists("sub") is False
    outside = tmp_path / "another-project"
    (outside / "R1").mkdir(parents=True)
    (remote_root / ".solouvm").mkdir(exist_ok=True)
    (remote_root / ".solouvm/runs").symlink_to(outside, target_is_directory=True)
    with pytest.raises(InfraError):
        ssh.rm_tree(".solouvm/runs/R1")
    assert (outside / "R1").exists()


def test_ssh_exists_255_raises_infra_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    _install_stub(bin_dir, "ssh", "exit 255\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    ssh = SshTransport(host="simbox", workdir="/work")
    with pytest.raises(InfraError) as exc_info:
        ssh.exists("foo")
    assert exc_info.value.code == "PROVIDER_FAILED"


def test_ssh_default_opts_order_nul_read_many_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir, calls_log, remote_root = _setup_ssh_stub(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    ssh = SshTransport(
        host="simbox",
        workdir=str(remote_root),
        ssh_opts=["-p", "2222", "-o", "ConnectTimeout=3"],
    )
    assert ssh.exists("missing") is False
    recorded = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    opts = recorded[-1]["opts"]
    # User ssh_opts appear before defaults so OpenSSH first-match-wins honors overrides.
    assert opts.index("ConnectTimeout=3") < opts.index("ConnectTimeout=10")
    assert "BatchMode=yes" in opts
    assert "ServerAliveInterval=15" in opts
    assert "ServerAliveCountMax=3" in opts

    # NUL-delimited read_many handles filenames with newlines and 0-byte files cleanly.
    nl_dir = remote_root / "nl"
    nl_dir.mkdir(parents=True, exist_ok=True)
    (nl_dir / "line1\nline2.facts").write_bytes(b"state=done\nrc=0\n")
    (nl_dir / "empty.facts").write_bytes(b"")
    many = ssh.read_many("nl/*.facts")
    assert many == {
        str(remote_root / "nl/empty.facts"): "",
        str(remote_root / "nl/line1\nline2.facts"): "state=done\nrc=0\n",
    }

    # Operation timeout raises InfraError(PROVIDER_FAILED).
    ssh_fast = SshTransport(host="simbox", workdir=str(remote_root), op_timeout=0.05)
    with pytest.raises(InfraError) as exc_to:
        ssh_fast.exec(["sleep", "2"], cwd=".", timeout=0.05)
    assert exc_to.value.code == "PROVIDER_FAILED"
    assert exc_to.value.message == "ssh exec timed out after 0.05s on 'simbox'"

    # Explicit 0 means no transport timeout; this is the long-job escape hatch.
    assert ssh_fast.exec(["sleep", "0.2"], timeout=0) == 0
    assert ssh_fast.exec(["sleep", "0.2"], timeout=None) == 0
    spawned = ssh_fast.spawn(["sleep", "0.2"])
    assert spawned.wait(timeout=2) == 0

    slow_bin = tmp_path / "slow_bin"
    _install_stub(slow_bin, "ssh", "sleep 2\n")
    monkeypatch.setenv("PATH", f"{slow_bin}:{os.environ['PATH']}")
    with pytest.raises(InfraError) as exc_op:
        ssh_fast.exists("anything")
    assert exc_op.value.code == "PROVIDER_FAILED"
    assert exc_op.value.message == "ssh exists timed out after 0.05s on 'simbox'"

    with pytest.raises(InfraError) as exc_many:
        ssh_fast.read_many("*.facts")
    assert exc_many.value.code == "PROVIDER_FAILED"
    assert exc_many.value.message == "ssh read_many timed out after 0.05s on 'simbox'"

    with pytest.raises(InfraError) as exc_lines:
        list(ssh_fast.read_lines("anything"))
    assert exc_lines.value.code == "PROVIDER_FAILED"
    assert "ssh read_lines timed out after 0.05s for " in exc_lines.value.message
    assert "'simbox'" in exc_lines.value.message


# ---------------------------------------------------------------- RsyncSync


def test_rsync_sync_two_step_push(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    record_file = tmp_path / "rsync_calls.jsonl"
    helper = tmp_path / "rsync_stub.py"
    helper.write_text(
        textwrap.dedent(
            """
            import json
            import sys

            out_path = sys.argv[1]
            argv = sys.argv[2:]
            stdin_data = sys.stdin.read() if "--files-from=-" in argv else ""
            with open(out_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"argv": argv, "stdin": stdin_data}) + "\\n")
            """
        ),
        encoding="utf-8",
    )
    _install_stub(
        bin_dir,
        "rsync",
        f'exec python3 {shlex.quote(str(helper))} {shlex.quote(str(record_file))} "$@"\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    tree = tmp_path / "proj"
    tree.mkdir()
    ssh = SshTransport(host="simbox", workdir="/work/proj", ssh_opts=["-p", "2200"])
    sync = RsyncSync(exclude=("waves/",), delete=True)
    sync.push(
        ssh,
        str(tree),
        [
            ".solouvm/gen/bin/run_job.sh",
            str(tree / ".solouvm/runs/R1/run.mk"),
        ],
    )

    calls = [json.loads(line) for line in record_file.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 2

    step1, step2 = calls
    assert "--exclude=.git/" in step1["argv"]
    assert "--exclude=.solouvm/" in step1["argv"]
    assert "--exclude=waves/" in step1["argv"]
    assert "--delete" in step1["argv"]
    assert "--no-times" in step1["argv"]
    assert step1["argv"].index("-a") < step1["argv"].index("--no-times")
    assert "-e" in step1["argv"]
    assert step1["argv"][-2:] == [f"{tree}/", "simbox:/work/proj/"]

    assert "--no-times" in step2["argv"]
    assert step2["argv"].index("-a") < step2["argv"].index("--no-times")
    assert "--files-from=-" in step2["argv"]
    assert step2["argv"][-2:] == [f"{tree}/", "simbox:/work/proj/"]
    assert step2["stdin"].splitlines() == [
        ".solouvm/gen/bin/run_job.sh",
        ".solouvm/runs/R1/run.mk",
    ]


def test_rsync_merges_transfers_deletions_and_forced_fingerprint_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs = iter(
        [
            ">fcst....|rtl/a.sv\n*deleting  |rtl/removed.sv\n*deleting  spaced.v\n",
            ">f+++++++++|.solouvm/filelist.f\n>fcst......|rtl/a.sv\n.f..t......|rtl/unchanged.sv\n",
            ">f.........|rtl/same-second.sv\n",
        ]
    )
    calls = []

    def run(argv, *, input, **kwargs):
        calls.append((argv, input))
        return subprocess.CompletedProcess(argv, 0, next(outputs), "")

    monkeypatch.setattr(subprocess, "run", run)
    sync = RsyncSync(host="box", remote_workdir="/w")
    changes = sync.push(
        LocalTransport(),
        str(tmp_path),
        [".solouvm/filelist.f"],
        changed_fingerprints=["rtl/a.sv", "rtl/same-second.sv", ".solouvm/filelist.f"],
    )
    assert changes.transferred == {"rtl/a.sv", "rtl/same-second.sv", ".solouvm/filelist.f"}
    assert changes.deleted == {"rtl/removed.sv", " spaced.v"}
    assert all("--itemize-changes" in argv for argv, _ in calls)
    assert "--files-from=-" in calls[2][0] and "--ignore-times" in calls[2][0]
    assert calls[2][1] == "rtl/same-second.sv\n"


@pytest.mark.parametrize("sync_class", [RsyncSync, GitSync])
def test_sync_deadline_reports_provider_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sync_class: type
) -> None:
    def expire(argv, *, timeout, **kwargs):
        assert 0 < timeout <= 2
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(subprocess, "run", expire)
    transport = SshTransport(host="simbox", workdir="/work/proj")
    with pytest.raises(InfraError, match="timed out") as error:
        sync_class().push(transport, str(tmp_path), [], timeout=2)
    assert error.value.code == "PROVIDER_FAILED"


def test_rsync_sync_failure_and_empty_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    _install_stub(bin_dir, "rsync", "echo 'rsync error' >&2\nexit 12\n")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    sync = RsyncSync(host="box", remote_workdir="/w")
    with pytest.raises(InfraError) as exc_info:
        sync.push(LocalTransport(), str(tmp_path), [])
    assert exc_info.value.code == "PROVIDER_FAILED"
    assert "12" in exc_info.value.message

    sync_missing = RsyncSync()
    with pytest.raises(InfraError):
        sync_missing.push(LocalTransport(), str(tmp_path), [])


# ---------------------------------------------------------------- GitSync


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_git_sync_dirty_and_clean_push(tmp_path: Path) -> None:
    remote_bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)

    repo_a = tmp_path / "repo_a"
    subprocess.run(["git", "init", str(repo_a)], check=True, capture_output=True)
    _git(repo_a, "config", "user.email", "ci@example.com")
    _git(repo_a, "config", "user.name", "CI")
    _git(repo_a, "remote", "add", "origin", str(remote_bare))

    _write(repo_a / "rtl" / "dut.sv", "module dut; endmodule\n")
    _git(repo_a, "add", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "initial")
    branch = _git(repo_a, "symbolic-ref", "--short", "HEAD").strip()
    _git(repo_a, "push", "-u", "origin", branch)

    # Clone B from bare remote
    repo_b = tmp_path / "repo_b"
    subprocess.run(["git", "clone", str(remote_bare), str(repo_b)], check=True, capture_output=True)

    # Make a new commit on A + create generated file under .solouvm/ (gitignored)
    _write(repo_a / ".gitignore", ".solouvm/\n")
    _write(repo_a / "rtl" / "dut.sv", "module dut; logic a; endmodule\n")
    _git(repo_a, "add", ".gitignore", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "add signal")

    # Dirty tree must raise GIT_DIRTY with rsync hint
    _write(repo_a / "rtl" / "dirty.sv", "// uncommitted\n")
    with pytest.raises(InfraError) as dirty_exc:
        GitSync(remote="origin", branch=branch).push(LocalTransport(root=repo_b), str(repo_a), [])
    assert dirty_exc.value.code == "GIT_DIRTY"
    assert "rsync" in (dirty_exc.value.hint or "")

    # Remove dirty file, generate artifact under .solouvm/ (gitignored)
    (repo_a / "rtl" / "dirty.sv").unlink()
    gen_mk = repo_a / ".solouvm" / "runs" / "R1" / "run.mk"
    _write(gen_mk, "# generated run.mk\n")

    GitSync(remote="origin", branch=branch).push(
        LocalTransport(root=repo_b),
        str(repo_a),
        [".solouvm/runs/R1/run.mk"],
    )
    assert _git(repo_b, "rev-parse", "HEAD") == _git(repo_a, "rev-parse", "HEAD")
    assert "logic a;" in (repo_b / "rtl" / "dut.sv").read_text(encoding="utf-8")
    assert (repo_b / ".solouvm" / "runs" / "R1" / "run.mk").read_text(encoding="utf-8") == (
        "# generated run.mk\n"
    )

    # Also test branch=None pushing current branch + commit checkout
    _write(repo_a / "rtl" / "dut.sv", "module dut; logic b; endmodule\n")
    _git(repo_a, "add", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "second signal")
    GitSync(remote="origin", branch=None).push(
        LocalTransport(root=repo_b),
        str(repo_a),
        [".solouvm/runs/R1/run.mk"],
    )
    assert _git(repo_b, "rev-parse", "HEAD") == _git(repo_a, "rev-parse", "HEAD")
    assert "logic b;" in (repo_b / "rtl" / "dut.sv").read_text(encoding="utf-8")


def test_git_sync_rejects_branch_head_mismatch(tmp_path: Path) -> None:
    remote_bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)

    repo_a = tmp_path / "repo_a"
    subprocess.run(["git", "init", str(repo_a)], check=True, capture_output=True)
    _git(repo_a, "config", "user.email", "ci@example.com")
    _git(repo_a, "config", "user.name", "CI")
    _git(repo_a, "remote", "add", "origin", str(remote_bare))

    _write(repo_a / "rtl" / "dut.sv", "module dut; endmodule\n")
    _git(repo_a, "add", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "base")
    base_commit = _git(repo_a, "rev-parse", "HEAD")
    base_branch = _git(repo_a, "symbolic-ref", "--short", "HEAD").strip()
    _git(repo_a, "push", "-u", "origin", base_branch)

    repo_b = tmp_path / "repo_b"
    subprocess.run(["git", "clone", str(remote_bare), str(repo_b)], check=True, capture_output=True)

    _git(repo_a, "checkout", "-b", "feature")
    _write(repo_a / "rtl" / "dut.sv", "module dut; logic feat; endmodule\n")
    _git(repo_a, "add", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "feature commit")
    feature_commit = _git(repo_a, "rev-parse", "HEAD")

    with pytest.raises(InfraError) as exc:
        GitSync(remote="origin", branch=base_branch).push(
            LocalTransport(root=repo_b),
            str(repo_a),
            [],
        )
    assert exc.value.code == "PROVIDER_FAILED"
    assert "does not match" in str(exc.value)
    assert base_commit[:12] in str(exc.value)
    assert feature_commit[:12] in str(exc.value)
    assert _git(repo_b, "rev-parse", "HEAD") == base_commit
    assert "feat" not in (repo_b / "rtl" / "dut.sv").read_text(encoding="utf-8")


def test_git_sync_explicit_branch_pins_local_commit_if_remote_advances(tmp_path: Path) -> None:
    remote_bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)

    repo_a = tmp_path / "repo_a"
    subprocess.run(["git", "init", "-b", "main", str(repo_a)], check=True, capture_output=True)
    _git(repo_a, "config", "user.email", "ci@example.com")
    _git(repo_a, "config", "user.name", "CI")
    _git(repo_a, "remote", "add", "origin", str(remote_bare))
    _write(repo_a / "rtl" / "dut.sv", "module dut; logic planned; endmodule\n")
    _git(repo_a, "add", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "planned")
    planned_commit = _git(repo_a, "rev-parse", "HEAD")
    _git(repo_a, "push", "-u", "origin", "main")

    repo_other = tmp_path / "repo_other"
    subprocess.run(
        ["git", "clone", "-b", "main", str(remote_bare), str(repo_other)],
        check=True,
        capture_output=True,
    )
    _git(repo_other, "config", "user.email", "ci@example.com")
    _git(repo_other, "config", "user.name", "CI")
    _write(repo_other / "rtl" / "dut.sv", "module dut; logic advanced; endmodule\n")
    _git(repo_other, "add", "rtl/dut.sv")
    _git(repo_other, "commit", "-m", "remote advance")

    repo_b = tmp_path / "repo_b"
    subprocess.run(
        ["git", "clone", "-b", "main", str(remote_bare), str(repo_b)],
        check=True,
        capture_output=True,
    )

    class AdvancingTransport(LocalTransport):
        advanced = False

        def exec(self, argv: list[str], *, cwd: str = ".", check: bool = True) -> int:
            if not self.advanced and "fetch" in argv:
                self.advanced = True
                _git(repo_other, "push", "origin", "main")
            return super().exec(argv, cwd=cwd, check=check)

    GitSync(remote="origin", branch="main").push(
        AdvancingTransport(root=repo_b),
        str(repo_a),
        [],
    )

    assert _git(repo_b, "rev-parse", "HEAD") == planned_commit
    assert "logic planned;" in (repo_b / "rtl" / "dut.sv").read_text(encoding="utf-8")
    assert "advanced" not in (repo_b / "rtl" / "dut.sv").read_text(encoding="utf-8")


def test_git_sync_remote_exec_output_is_routed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    remote_bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote_bare)], check=True, capture_output=True)

    repo_a = tmp_path / "repo_a"
    subprocess.run(["git", "init", str(repo_a)], check=True, capture_output=True)
    _git(repo_a, "config", "user.email", "ci@example.com")
    _git(repo_a, "config", "user.name", "CI")
    _git(repo_a, "remote", "add", "origin", str(remote_bare))
    _write(repo_a / "rtl" / "dut.sv", "module dut; endmodule\n")
    _git(repo_a, "add", "rtl/dut.sv")
    _git(repo_a, "commit", "-m", "initial")
    branch = _git(repo_a, "symbolic-ref", "--short", "HEAD").strip()
    _git(repo_a, "push", "-u", "origin", branch)

    repo_b = tmp_path / "repo_b"
    subprocess.run(["git", "clone", str(remote_bare), str(repo_b)], check=True, capture_output=True)

    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" fetch "*|*" checkout "*) echo SYNC_GIT_EXEC_PROGRESS >&2 ;;\n'
        "esac\n"
        f'exec {shlex.quote(real_git)} "$@"\n',
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    ui.reset()
    try:
        ui.setup()
        GitSync(remote="origin", branch=branch).push(
            LocalTransport(root=repo_b),
            str(repo_a),
            [],
        )
        shown = capsys.readouterr().out
        progress_lines = [line for line in shown.splitlines() if "SYNC_GIT_EXEC_PROGRESS" in line]
        assert progress_lines
        assert all(line.startswith("[info]  ") for line in progress_lines)
    finally:
        ui.reset()


# ---------------------------------------------------------------- Plugins (H-15)


def test_plugin_registration_via_cfg_and_isolation(tmp_path: Path) -> None:
    proj = tmp_path / "proj_plug"
    _write(
        proj / "myflow.py",
        """
        class SlurmLauncher:
            kind = "slurm"

            def __init__(self, cfg):
                self.cfg = cfg

            def make_vars(self, plan):
                return {"SUBMIT": f"srun -p {self.cfg.get('partition', 'default')}"}

            def jobs(self, requested):
                return requested

            def stop(self, transport, run_id):
                pass


        class ZeroArgSync:
            kind = "zero_sync"

            def __init__(self):
                self.pushed = []

            def push(self, transport, tree, files):
                self.pushed.append(list(files))
        """,
    )
    _write(
        proj / "solouvm.conf.py",
        """
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "top": "tb_top",
            "plugins": ["myflow.SlurmLauncher", "myflow.ZeroArgSync"],
            "provider": "hpc",
            "providers": {
                "hpc": {
                    "launcher": {"kind": "slurm", "partition": "gpu", "nodes": 2},
                    "sync": {"kind": "zero_sync", "custom_flag": True},
                }
            },
        }
        """,
    )
    cfg = load_config(proj)
    assert cfg.providers["hpc"].launcher.kind == "slurm"
    assert cfg.providers["hpc"].launcher.options == {"partition": "gpu", "nodes": 2}
    assert cfg.providers["hpc"].sync.kind == "zero_sync"
    assert cfg.providers["hpc"].sync.options == {"custom_flag": True}

    prov = get_provider(cfg)
    assert prov.launcher.make_vars(_make_plan()) == {"SUBMIT": "srun -p gpu"}
    prov.sync.push(prov.transport, str(proj), ["a.txt"])
    assert prov.sync.pushed == [["a.txt"]]  # type: ignore[attr-defined]

    # Built-in kinds still reject unknown keys strictly even when plugins are loaded
    _write(
        proj / "solouvm.local.py",
        'LOCAL = {"providers": {"bad_builtin": {"launcher": {"kind": "lsf", "partition": "x"}}}}\n',
    )
    with pytest.raises(ConfigError) as err_builtin:
        load_config(proj)
    assert err_builtin.value.code == "CFG_UNKNOWN_KEY"

    # Other projects without CFG["plugins"] do NOT inherit "slurm"
    other = tmp_path / "proj_other"
    _write(
        other / "solouvm.conf.py",
        """
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "top": "t",
            "providers": {"x": {"launcher": {"kind": "slurm"}}},
        }
        """,
    )
    with pytest.raises(ConfigError) as err_other:
        load_config(other)
    assert err_other.value.code == "CFG_INVALID"


def test_plugin_direct_registry_and_rejection(tmp_path: Path) -> None:
    reg = ProviderRegistry()
    assert "local" in known_kinds()["transport"]

    class DummySync:
        kind = "dummy_s"

        def push(self, transport, tree, files):
            pass

    reg.register_sync("dummy_s", DummySync)
    assert "dummy_s" in reg.known_kinds()["sync"]

    # Cannot overwrite built-in kind
    with pytest.raises(ConfigError) as err_over:
        reg.register_transport("ssh", DummySync)  # type: ignore[arg-type]
    assert err_over.value.code == "CFG_INVALID"

    # Invalid plugin specs / incomplete classes
    _write(
        tmp_path / "badplug.py",
        """
        NOT_A_CLASS = 123

        class IncompleteLauncher:
            kind = "inc"
            def make_vars(self, plan):
                return {}
        """,
    )
    for bad_spec in (
        "bad",
        "no_such_module.Cls",
        "badplug.MissingAttr",
        "badplug.NOT_A_CLASS",
        "badplug.IncompleteLauncher",
    ):
        with pytest.raises(ConfigError) as exc_bad:
            reg.load_plugins([bad_spec], root=tmp_path)
        assert exc_bad.value.code == "CFG_INVALID"

    # Verify top-level helpers exist & work on isolated registry behavior
    assert callable(register_transport)
    assert callable(register_launcher)
    assert callable(register_sync)
    assert callable(load_plugins)


# ---------------------------------------------------------------- Prefilter (H-16)


def test_extract_literal_cases() -> None:
    assert extract_literal(r"^Error-\[") == "Error-["
    assert extract_literal(r"^Fatal:") == "Fatal:"
    assert extract_literal(r"Offending '") == "Offending '"
    assert extract_literal(r"^xmsim: \*E,") == "xmsim: *E,"
    assert extract_literal(r"\$finish.* at time (\d+)") == " at time "
    assert extract_literal(r"sim time: (\d+)ns") == "sim time: "
    assert extract_literal(r"foobar?") == "fooba"
    assert extract_literal(r"fo+bar") == "bar"
    assert extract_literal(r"(foo)+") == "foo"
    assert extract_literal(r"a{3}") == "aaa"
    assert extract_literal(r"[a|b]ERROR") == "ERROR"
    assert extract_literal(r"UVM_ERROR|UVM_FATAL") == "UVM_"
    assert extract_literal(r"(?:ERROR|FAIL): bad") == ": bad"
    assert extract_literal(r"(foo|bar)_TAIL") == "_TAIL"

    # Cases returning None (must fall back to full log transfer)
    assert extract_literal("") is None
    assert extract_literal("ab") is None
    assert extract_literal("foo|bar") is None
    assert extract_literal("(foo)*") is None
    assert extract_literal("a{2,5}") is None
    assert extract_literal("(?i)error") is None
    assert extract_literal(r"ab\s+cd") is None


def test_extract_keywords_collection_and_fallback() -> None:
    vcs = get_backend("vcs")
    checks = Checks(
        fail_regex=("TEST FAILED",),
        pass_regex=("PASS_OK",),
        env_fail_regex=("LICENSE_DENIED",),
        waivers=(
            Waiver(id="OLD", reason="expired", regex=r"foo|bar", until="2020-01-01"),
            Waiver(regex=r"known warning msg", reason="active", until="2099-12-31"),
        ),
    )
    expects = [
        Expect(scoreboard="AXI_SCB", min=10),
        Expect(regex=r"\[VSEQ\] done", count_min=1),
    ]
    kws = extract_keywords(
        backend=vcs,
        checks=checks,
        expects=expects,
        today=date(2026, 11, 18),
    )
    assert kws is not None
    assert keywords_for is extract_keywords
    assert {"UVM_", "SOLOUVM_DONE", "TEST_DONE"}.issubset(kws)
    assert "TEST FAILED" in kws
    assert "PASS_OK" in kws
    assert "LICENSE_DENIED" in kws
    assert "Failed to obtain license" not in kws  # overridden by checks.env_fail_regex
    assert "known warning msg" in kws
    assert "compared=" in kws
    assert "[VSEQ] done" in kws
    assert "Error-[" in kws

    # Active alternation without common literal forces fallback -> None
    bad_checks = Checks(fail_regex=(r"foo|bar",))
    assert extract_keywords(backend=vcs, checks=bad_checks) is None


# ---------------------------------------------------------------- Filtered vs Unfiltered Parity


_SUMMARY_PASS = (
    "--- UVM Report Summary ---\n"
    "** Report counts by severity\n"
    "UVM_INFO :    3\nUVM_WARNING :    0\nUVM_ERROR :    0\nUVM_FATAL :    0\n"
)
_SUMMARY_ERR1 = (
    "--- UVM Report Summary ---\n"
    "** Report counts by severity\n"
    "UVM_INFO :    3\nUVM_WARNING :    0\nUVM_ERROR :    1\nUVM_FATAL :    0\n"
)
_SUMMARY_FATAL1 = (
    "--- UVM Report Summary ---\n"
    "** Report counts by severity\n"
    "UVM_INFO :    3\nUVM_WARNING :    0\nUVM_ERROR :    0\nUVM_FATAL :    1\n"
)


def _sample_facts() -> Facts:
    t0 = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
    return Facts(
        schema=1,
        generator="solouvm 0.1.0",
        kind="job",
        run_id="R1",
        job_id="case__1",
        try_=1,
        host="simbox",
        pid=100,
        timeout_impl="timeout",
        started_at=t0,
        state="done",
        rc=0,
        finished_at=t0,
        duration_s=1.5,
    )


def _sparse_lines(filtered: list[tuple[int, str]], total_lines: int) -> list[str]:
    buf = [""] * total_lines
    for lineno, text in filtered:
        buf[lineno - 1] = text
    return buf


@pytest.mark.parametrize(
    ("name", "log_text", "checks", "case"),
    [
        (
            "uvm_pass",
            "noise 1\nnoise 2\n"
            "UVM_INFO a.sv(1) @ 0ns: uvm_test_top [RNTST] start\n"
            "noise 3\n"
            "[AXI_SCB] compared=128 passed=128\n"
            "UVM_INFO a.sv(9) @ 60000ns: reporter [TEST_DONE] done\n" + _SUMMARY_PASS,
            Checks(),
            Case(
                name="uvm_pass",
                expect=[
                    Expect(scoreboard="AXI_SCB", min=100),
                    Expect(sim_time_min="50us"),
                    Expect(uvm_info_min=1, id="RNTST"),
                ],
            ),
        ),
        (
            "uvm_error_fail",
            "boot\nUVM_ERROR scb.sv(12) @ 100ns: uvm_test_top.scb [AXI_SCB] mismatch 0x10\n"
            + _SUMMARY_ERR1,
            Checks(),
            Case(name="uvm_error_fail"),
        ),
        (
            "uvm_fatal_fail",
            "boot\nUVM_FATAL env.sv(3) @ 10ns: uvm_test_top [FATAL_ID] dead\n" + _SUMMARY_FATAL1,
            Checks(),
            Case(name="uvm_fatal_fail"),
        ),
        (
            "waived_uvm_error",
            "noise\nUVM_ERROR scb.sv(5) @ 50ns: uvm_test_top [KNOWN_ERR] harmless\n"
            + _SUMMARY_ERR1,
            Checks(waivers=(Waiver(id="KNOWN_ERR", reason="known"),)),
            Case(name="waived_uvm_error"),
        ),
        (
            "sim_error",
            "running\nError-[NOA] Null object access\ndone\n",
            Checks(),
            Case(name="sim_error"),
        ),
        (
            "fail_regex_hit",
            "running\nnoise\nCUSTOM_BAD_TAG happened\n" + _SUMMARY_PASS,
            Checks(fail_regex=("CUSTOM_BAD_TAG",)),
            Case(name="fail_regex_hit"),
        ),
        (
            "pass_regex_rescue_no_summary",
            "UVM_INFO a.sv(1) @ 0ns: uvm_test_top [RNTST] running\n*** PASS OVERRIDE ***\n",
            Checks(pass_regex=("PASS OVERRIDE",)),
            Case(name="pass_regex_rescue_no_summary"),
        ),
        (
            "env_license_fail",
            "starting\nFailed to obtain license for VCS\n",
            Checks(),
            Case(name="env_license_fail"),
        ),
        (
            "non_uvm_pass",
            "plain sim\n$finish at time 50000\nSOLOUVM_DONE status=pass\n",
            Checks(),
            Case(name="non_uvm_pass", expect=[Expect(regex=r"plain sim", count_min=1)]),
        ),
    ],
)
def test_filtered_scan_parity_with_ssh_and_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    log_text: str,
    checks: Checks,
    case: Case,
) -> None:
    _ = name
    bin_dir, _, remote_root = _setup_ssh_stub(tmp_path)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

    backend = get_backend("vcs")
    kws = extract_keywords(backend=backend, checks=checks, expects=case.expect)
    assert kws is not None

    log_path = remote_root / "sim.log"
    log_path.write_text(log_text, encoding="utf-8")

    local_t = LocalTransport(root=remote_root)
    ssh_t = SshTransport(host="simbox", workdir=str(remote_root))

    facts = _sample_facts()
    today = date(2026, 11, 18)

    raw_lines = log_text.splitlines()
    unfiltered_scan = scan(raw_lines, checks=checks, backend=backend, expects=case.expect)
    v_unfiltered: Verdict = decide(
        facts=facts,
        scan=unfiltered_scan,
        build_ok=True,
        build_facts=None,
        build_key="default/k",
        checks=checks,
        case=case,
        allow_missing=False,
        today=today,
    )

    for transport in (local_t, ssh_t):
        filtered = list(transport.read_lines("sim.log", keywords=kws))
        compact_scan = scan(
            (text for _, text in filtered),
            checks=checks,
            backend=backend,
            expects=case.expect,
        )
        v_compact = decide(
            facts=facts,
            scan=compact_scan,
            build_ok=True,
            build_facts=None,
            build_key="default/k",
            checks=checks,
            case=case,
            allow_missing=False,
            today=today,
        )
        assert v_compact.status == v_unfiltered.status
        assert v_compact.category == v_unfiltered.category
        assert v_compact.signature == v_unfiltered.signature
        if v_unfiltered.first_error is None:
            assert v_compact.first_error is None
        else:
            assert v_compact.first_error is not None
            assert v_compact.first_error[1] == v_unfiltered.first_error[1]

        sparse_scan = scan(
            _sparse_lines(filtered, len(raw_lines)),
            checks=checks,
            backend=backend,
            expects=case.expect,
        )
        v_sparse = decide(
            facts=facts,
            scan=sparse_scan,
            build_ok=True,
            build_facts=None,
            build_key="default/k",
            checks=checks,
            case=case,
            allow_missing=False,
            today=today,
        )
        assert v_sparse == v_unfiltered


@pytest.mark.parametrize(
    "workdir,path",
    [
        ("/work", "."),
        ("/work", "sub/.."),
        ("/work", "/"),
        ("/", "child"),
        ("//", "child"),
        ("/work/..", "child"),
        ("/work", "/work/"),
        ("/work", "../other"),
        ("/work", "/work2/sub"),
        (".", "../other"),
    ],
)
def test_ssh_rm_tree_rejects_unsafe_path(monkeypatch, workdir, path) -> None:
    transport = SshTransport(host="stub", workdir=workdir)
    monkeypatch.setattr(transport, "_run", lambda *a, **kw: pytest.fail("ran ssh"))
    with pytest.raises(ConfigError, match="workdir"):
        transport.rm_tree(path)


@pytest.mark.parametrize("path", [".solouvm/runs/R1", r".solouvm\runs\R1"])
def test_ssh_rm_tree_guards_posix_ancestors(monkeypatch, path) -> None:
    transport = SshTransport(host="stub", workdir="/work")
    commands = []

    def capture(argv, **kwargs):
        commands.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(transport, "_run", capture)
    monkeypatch.setattr(os, "sep", "\\")
    transport.workdir = "/tmp/../work"
    transport.rm_tree(path)
    assert shlex.split(commands[0]) == [
        "test",
        "!",
        "-L",
        "/work/.solouvm/runs",
        "&&",
        "test",
        "!",
        "-L",
        "/work/.solouvm",
        "&&",
        "rm",
        "-rf",
        "--",
        "/work/.solouvm/runs/R1",
    ]


def test_ssh_last_line_disconnect(monkeypatch) -> None:
    transport = SshTransport(host="stub", workdir="/work")
    monkeypatch.setattr(
        transport, "_ssh_base", lambda: [sys.executable, "-c", "import sys; sys.exit(255)"]
    )
    assert transport.last_line_complete("sim.log") is False


def test_ssh_large_log_uses_one_watchdog(monkeypatch) -> None:
    import threading

    transport = SshTransport(host="stub", workdir="/work")
    script = "import sys; sys.stdout.write('OK\\n' * 100000)"
    monkeypatch.setattr(transport, "_ssh_base", lambda **kw: [sys.executable, "-c", script])
    started = []
    start = threading.Thread.start

    def track(thread):
        started.append(thread)
        assert len(started) <= 2
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", track)
    assert sum(1 for _ in transport.read_lines("sim.log", timeout=5)) == 100000
    assert len(started) == 2 and all(not thread.is_alive() for thread in started)


def test_ssh_read_lines_inherited_stderr(monkeypatch) -> None:
    import threading
    import time

    readers = []
    start = threading.Thread.start

    def track(thread):
        if thread.name == "ssh-stderr":
            readers.append(thread)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", track)

    transport = SshTransport(host="stub", workdir="/work")
    script = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], "
        "stdout=subprocess.DEVNULL); print('OK')"
    )
    monkeypatch.setattr(transport, "_ssh_base", lambda **kw: [sys.executable, "-c", script])
    before = time.monotonic()
    assert list(transport.read_lines("sim.log", timeout=5)) == [(1, "OK")]
    assert time.monotonic() - before < 2
    assert len(readers) == 1 and not readers[0].is_alive()


def test_ssh_windows_stderr_poll(monkeypatch) -> None:
    import io
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from solouvm.providers import transport_ssh

    peek = Mock(side_effect=[(b"", 0), (b"x", 1), BrokenPipeError()])
    monkeypatch.setitem(sys.modules, "_winapi", SimpleNamespace(PeekNamedPipe=peek))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(get_osfhandle=lambda fd: 42))
    monkeypatch.setattr(transport_ssh, "os", SimpleNamespace(name="nt", fspath=os.fspath, sep="\\"))
    stop = Mock()
    stop.is_set.return_value = False
    events = iter([stop, threading.Event(), threading.Event()])
    monkeypatch.setattr(
        transport_ssh,
        "threading",
        SimpleNamespace(Event=lambda: next(events), Thread=threading.Thread),
    )
    proc = Mock(stdout=io.BytesIO())
    proc.wait.return_value = proc.poll.return_value = 1
    proc.stderr.read.return_value = b"diagnostic"
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=proc))
    transport = SshTransport(host="stub", workdir="/work")
    with pytest.raises(InfraError, match="diagnostic"):
        list(transport.read_lines("sim.log"))
    stop.wait.assert_called_once_with(0.005)
    proc.stderr.read.assert_called_once_with(16384)
    assert peek.call_count == 3
