"""Tests for solouvm.check (slang layer and diagnostic formatting)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from solouvm import cli, ui
from solouvm.backends import resolve_sim_profile
from solouvm.check import slang
from solouvm.collect.files import FileEntry, FileList
from solouvm.config.schema import (
    BuildConfig,
    CheckConfig,
    Config,
    DocConfig,
    HistoryConfig,
    JobHooks,
    LimitsConfig,
    ProviderConfig,
    RegressConfig,
    RunConfig,
    TriageConfig,
    UvmConfig,
)
from solouvm.errors import ConfigError, InfraError
from solouvm.model import Checks
from solouvm.providers.base import Provider
from solouvm.providers.launcher_make import MakeLauncher
from solouvm.providers.sync_none import NoneSync
from solouvm.providers.transport_local import LocalTransport
from solouvm.providers.transport_ssh import SshTransport

from solouvm.check import (  # isort: skip
    CheckDiagnostic,
    format_check_result,
    generate_check_dotf,
    run_check,
)


def _make_config(
    root: Path,
    *,
    simulator: str = "vcs",
    check: CheckConfig | None = None,
    defines: list[str] | None = None,
    incdirs: list[str] | None = None,
    sim: dict[str, object] | None = None,
    sources: dict[str, str] | None = None,
) -> Config:
    return Config(
        root=root,
        project="demo",
        simulators={
            simulator: resolve_sim_profile(
                {"name": simulator, "builtin": simulator, "overrides": sim or {}}
            )
        },
        default_simulator=simulator,
        active_simulator=simulator,
        top="tb_top",
        uvm_test="smoke_test",
        incdirs=incdirs if incdirs is not None else [],
        defines=defines if defines is not None else [],
        builds={"default": BuildConfig()},
        regress=RegressConfig(),
        run=RunConfig(),
        checks=Checks(),
        job=JobHooks(),
        providers={"local": ProviderConfig(name="local")},
        provider="local",
        check=check if check is not None else CheckConfig(),
        case_dirs=[],
        system_doc=[],
        triage=TriageConfig(),
        doc=DocConfig(),
        history=HistoryConfig(),
        limits=LimitsConfig(),
        plugins=[],
        uvm=UvmConfig(),
        sources=sources if sources is not None else {},
    )


def _local_provider(root: Path, *, setup: str = "") -> Provider:
    return Provider(
        name="local",
        transport=LocalTransport(root=root),
        launcher=MakeLauncher(),
        sync=NoneSync(),
        setup=setup,
    )


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_stub_project(root: Path) -> FileList:
    (root / "inc").mkdir(parents=True, exist_ok=True)
    (root / "inc" / "defs.svh").write_text("localparam int W = 8;\n", encoding="utf-8")
    (root / "rtl").mkdir(parents=True, exist_ok=True)
    (root / "rtl" / "axi_pkg.sv").write_text(
        "package axi_pkg;\n  typedef logic [7:0] byte_t;\nendpackage\n",
        encoding="utf-8",
    )
    (root / "rtl" / "axi_slv.sv").write_text(
        'module axi_slv;\n  `include "defs.svh"\n  import axi_pkg::*;\nendmodule\n',
        encoding="utf-8",
    )
    (root / "tb" / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "tb" / "pkg" / "axi_env_pkg.sv").write_text(
        "package axi_env_pkg;\nendpackage\n",
        encoding="utf-8",
    )
    (root / "tb" / "tb_top.sv").write_text(
        "module tb_top;\nendmodule\n",
        encoding="utf-8",
    )
    return FileList(
        groups={
            "rtl": ["rtl/axi_pkg.sv", "rtl/axi_slv.sv"],
            "tb": ["tb/pkg/axi_env_pkg.sv"],
            "top": ["tb/tb_top.sv"],
        },
        incdirs={"rtl": ["inc"], "tb": ["tb/pkg"], "top": []},
        defines={"rtl": ["RTL_DEF"], "tb": ["TB_DEF"], "top": []},
        entries=[
            FileEntry("rtl/axi_pkg.sv", "rtl", "rtl/axi_pkg.sv"),
            FileEntry("rtl/axi_slv.sv", "rtl", "rtl/axi_slv.sv"),
            FileEntry("tb/pkg/axi_env_pkg.sv", "tb", "tb/pkg/axi_env_pkg.sv"),
            FileEntry("tb/tb_top.sv", "top", "tb/tb_top.sv"),
        ],
        libs={"rtl": [], "tb": [], "top": []},
    )


class _StubRemoteTransport:
    """Minimal Transport implementing only the Protocol methods (no exec_capture)."""

    kind = "ssh"

    def __init__(self, remote_root: Path, *, handler=None) -> None:
        self.remote_root = remote_root
        self.handler = handler
        self.exec_calls: list[tuple[list[str], str]] = []

    def _rpath(self, path: str) -> Path:
        p = Path(path)
        return p if p.is_absolute() else self.remote_root / p

    def exec(self, argv: list[str], *, cwd: str, check: bool = True) -> int:
        self.exec_calls.append((list(argv), cwd))
        rc = self.handler(argv, cwd, self.remote_root) if self.handler is not None else 0
        if check and rc != 0:
            raise InfraError(f"remote failed {rc}", code="PROVIDER_FAILED")
        return rc

    def spawn(self, argv: list[str], *, cwd: str):
        raise NotImplementedError

    def read_lines(
        self,
        path: str,
        *,
        keywords: list[str] | None = None,
        lines: tuple[int, int] | None = None,
    ) -> Iterator[tuple[int, str]]:
        _ = keywords, lines
        target = self._rpath(path)
        yield from enumerate(target.read_text(encoding="utf-8").splitlines(), 1)

    def read_many(self, pattern: str) -> dict[str, str]:
        _ = pattern
        return {}

    def put(self, path: str, data: bytes) -> None:
        target = self._rpath(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def exists(self, path: str) -> bool:
        return self._rpath(path).exists()


class _StubRemoteSync:
    kind = "rsync"

    def __init__(self, remote_root: Path) -> None:
        self.remote_root = remote_root
        self.pushed_manifests: list[list[str]] = []

    def push(self, transport, tree: str, files) -> None:
        tree_p = Path(tree)
        manifest = list(files)
        self.pushed_manifests.append(manifest)
        for rel in manifest:
            src = tree_p / rel
            if src.is_file():
                transport.put(rel, src.read_bytes())


# ------------------------------------------------------------------ check.f & exclude & UVM


def test_generate_check_dotf_exclude_uvm_and_env_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    (proj / "ip" / "encrypted").mkdir(parents=True)
    (proj / "ip" / "encrypted" / "secret.sv").write_text("module secret; endmodule\n")
    (proj / "ip" / "vendor_vip.sv").write_text("package vendor_vip; endpackage\n")
    files.groups["rtl"].extend(["ip/encrypted/secret.sv", "ip/vendor_vip.sv"])
    files.entries.extend(
        [
            FileEntry("ip/encrypted/secret.sv", "rtl", "ip/encrypted/secret.sv"),
            FileEntry("ip/vendor_vip.sv", "rtl", "ip/vendor_vip.sv"),
            FileEntry("/opt/ext/ext_ip.sv", "rtl", "/opt/ext/ext_ip.sv", outside_root=True),
            FileEntry("${IP_DIR}/var_ip.sv", "rtl", "${IP_DIR}/var_ip.sv"),
        ]
    )
    files.groups["rtl"].extend(["/opt/ext/ext_ip.sv", "${IP_DIR}/var_ip.sv"])

    uvm_dir = tmp_path / "uvm" / "src"
    uvm_dir.mkdir(parents=True)
    (uvm_dir / "uvm_pkg.sv").write_text("package uvm_pkg; endpackage\n")

    monkeypatch.setenv("UVM_HOME", str(tmp_path / "uvm"))
    monkeypatch.setenv("IP_DIR", str(tmp_path / "ip_ext"))

    cfg = _make_config(
        proj,
        defines=["SIM"],
        incdirs=["global_inc"],
        check=CheckConfig(exclude=["ip/encrypted/**", "*_vip.sv"]),
    )
    prov = _local_provider(proj)

    dotf_path, count = generate_check_dotf(
        config=cfg, files=files, provider=prov, expand_local=True
    )
    text = dotf_path.read_text(encoding="utf-8")
    lines = text.splitlines()

    assert count == 6
    assert "+define+SIM" in lines
    assert "+incdir+../../../global_inc" in lines
    assert f"+incdir+{uvm_dir.as_posix()}" in lines
    assert f"{uvm_dir.as_posix()}/uvm_pkg.sv" in lines
    assert lines.index(f"{uvm_dir.as_posix()}/uvm_pkg.sv") < lines.index("../../../rtl/axi_pkg.sv")
    assert "../../../rtl/axi_pkg.sv" in lines
    assert "../../../tb/pkg/axi_env_pkg.sv" in lines
    assert "../../../tb/tb_top.sv" in lines
    assert "/opt/ext/ext_ip.sv" in lines
    assert f"{(tmp_path / 'ip_ext').as_posix()}/var_ip.sv" in lines
    assert all("secret.sv" not in ln and "vendor_vip.sv" not in ln for ln in lines)

    # Remote mode preserves ${VAR} without expanding A's env
    dotf_remote, _ = generate_check_dotf(
        config=cfg,
        files=files,
        provider=prov,
        expand_local=False,
    )
    remote_lines = dotf_remote.read_text(encoding="utf-8").splitlines()
    assert "${IP_DIR}/var_ip.sv" in remote_lines
    assert "/opt/ext/ext_ip.sv" in remote_lines


def test_generate_check_dotf_skips_missing_default_uvm_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    monkeypatch.delenv("UVM_HOME", raising=False)
    cfg = _make_config(proj)
    dotf_path, count = generate_check_dotf(
        config=cfg, files=files, provider=_local_provider(proj), expand_local=True
    )
    assert count == 4
    assert "uvm_pkg.sv" not in dotf_path.read_text(encoding="utf-8")


# ------------------------------------------------------------------ stub slang: JSON & text


def test_slang_json_pass_and_fail(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ui.reset()
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)

    args_log = tmp_path / "slang_args.txt"
    stub_pass = _write_exec(
        tmp_path / "bin" / "slang_pass",
        f"#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > {args_log}\necho '[]'\nexit 0\n",
    )
    cfg_pass = _make_config(
        proj,
        check=CheckConfig(
            slang=str(stub_pass),
            slang_args=["-Wno-unused"],
        ),
    )
    res_pass, rc_pass = run_check(
        config=cfg_pass,
        files=files,
        provider=_local_provider(proj),
    )
    assert rc_pass == 0
    assert res_pass.ok is True
    assert res_pass.where == "local"
    assert res_pass.files_checked == 4
    assert res_pass.layers == ["slang"]
    assert args_log.read_text(encoding="utf-8").splitlines() == [
        "-f",
        "check.f",
        "--lint-only",
        "--diag-json",
        "-",
        "-Wno-unused",
    ]

    # JSON fail with both error and warning, and ../../ relative path normalization
    diag_payload = json.dumps(
        [
            {
                "severity": "error",
                "message": "use of undeclared identifier 'addr_nxt'",
                "location": {"file": "../../../rtl/axi_slv.sv", "line": 120, "column": 14},
            },
            {
                "severity": "warning",
                "message": "unused variable 'cnt'",
                "location": {"file": "../../../tb/pkg/axi_env_pkg.sv", "line": 45, "column": 3},
            },
        ]
    )
    stub_fail = _write_exec(
        tmp_path / "bin" / "slang_fail",
        f"#!/usr/bin/env bash\ncat <<'EOF'\n{diag_payload}\nEOF\nexit 1\n",
    )
    cfg_fail = _make_config(
        proj,
        check=CheckConfig(slang=str(stub_fail)),
    )
    capsys.readouterr()
    res_fail, rc_fail = run_check(
        config=cfg_fail,
        files=files,
        provider=_local_provider(proj),
    )
    assert rc_fail == 1
    assert res_fail.ok is False
    assert res_fail.error_count == 1
    assert res_fail.warning_count == 1
    assert res_fail.layers == ["slang"]
    assert res_fail.diagnostics[0] == CheckDiagnostic(
        file="rtl/axi_slv.sv",
        line=120,
        col=14,
        severity="error",
        message="use of undeclared identifier 'addr_nxt'",
    )
    assert res_fail.diagnostics[1].file == "tb/pkg/axi_env_pkg.sv"
    logs = capsys.readouterr().out
    assert "check: slang on local (4 files)" in logs
    assert "slang output" not in logs
    assert diag_payload not in logs


def test_slang_text_fallback_and_formats(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)

    stub_text = _write_exec(
        tmp_path / "bin" / "slang_text",
        "#!/usr/bin/env bash\n"
        "echo \"../../../rtl/axi_slv.sv:120:14: error: use of undeclared identifier 'addr_nxt'\"\n"
        "echo \"../../../tb/pkg/axi_env_pkg.sv:45:3: warning: unused variable 'cnt'\"\n"
        "exit 1\n",
    )
    cfg = _make_config(proj, check=CheckConfig(slang=str(stub_text)))
    res, rc = run_check(
        config=cfg,
        files=files,
        provider=_local_provider(proj),
    )
    assert rc == 1
    assert res.error_count == 1
    assert res.warning_count == 1

    text_out = format_check_result(res, fmt="text")
    assert "rtl/axi_slv.sv:120:14: error: use of undeclared identifier 'addr_nxt'" in text_out
    assert "tb/pkg/axi_env_pkg.sv:45:3: warning: unused variable 'cnt'" in text_out
    assert "slang: 1 error, 1 warning in " in text_out
    assert "(4 files)" in text_out

    gcc_out = format_check_result(res, fmt="gcc")
    assert gcc_out == (
        "rtl/axi_slv.sv:120:14: error: use of undeclared identifier 'addr_nxt'\n"
        "tb/pkg/axi_env_pkg.sv:45:3: warning: unused variable 'cnt'"
    )

    json_out = json.loads(format_check_result(res, fmt="json"))
    assert json_out["schema"] == 1
    assert json_out["ok"] is False
    assert json_out["status"] == "failed"
    assert json_out["error_count"] == 1
    assert json_out["warning_count"] == 1
    assert json_out["diagnostics"][0]["file"] == "rtl/axi_slv.sv"

    with pytest.raises(ConfigError) as bad_fmt:
        format_check_result(res, fmt="xml")
    assert bad_fmt.value.code == "CFG_INVALID"


_SETUP_EXECUTIONS = ["local", "remote_capture", "remote_combined", "remote_files"]


def _setup_provider(
    root: Path, execution: str, setup: str, monkeypatch: pytest.MonkeyPatch
) -> Provider:
    if execution == "local":
        return _local_provider(root, setup=setup)

    remote_root = root.parent / "remote"

    def execute(argv: list[str], cwd: str, target: Path) -> int:
        return subprocess.run(argv, cwd=target / cwd, check=False).returncode

    transport = _StubRemoteTransport(remote_root, handler=execute)
    if execution == "remote_capture":

        def capture(argv: list[str], *, cwd: str, check: bool) -> tuple[int, str, str]:
            proc = subprocess.run(
                argv, cwd=remote_root / cwd, capture_output=True, text=True, check=check
            )
            return proc.returncode, proc.stdout, proc.stderr

        monkeypatch.setattr(transport, "exec_capture", capture, raising=False)
    elif execution == "remote_combined":

        def combined(argv: list[str], *, cwd: str, check: bool) -> tuple[int, str]:
            proc = subprocess.run(
                argv,
                cwd=remote_root / cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                check=check,
            )
            return proc.returncode, proc.stdout

        monkeypatch.setattr(transport, "exec_output", combined, raising=False)
    return Provider(
        name="farm",
        transport=transport,
        launcher=MakeLauncher(),
        sync=_StubRemoteSync(remote_root),
        setup=setup,
    )


@pytest.mark.parametrize("execution", _SETUP_EXECUTIONS)
@pytest.mark.parametrize("setup_stream", ["stdout", "stderr"])
def test_check_setup_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    execution: str,
    setup_stream: str,
) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    invoked = tmp_path / "invoked"
    stub = _write_exec(tmp_path / "slang", f"#!/bin/bash\ntouch {invoked}\necho '[]'\n")
    output_loop = 'for line in {1..30}; do echo "setup line $line"; done'
    setup = f"{output_loop}; exit 23"
    if setup_stream == "stderr":
        setup = f"echo 'setup before error'; {output_loop} >&2; exit 23"
    cfg = _make_config(proj, check=CheckConfig(slang=str(stub), where=execution.split("_")[0]))
    provider = _setup_provider(proj, execution, setup, monkeypatch)
    monkeypatch.setattr(cli, "_load_project", lambda args: cfg)
    monkeypatch.setattr(cli, "_collect_execution_files", lambda args: (cfg, provider, files))

    assert cli.main(["--json", "check"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert captured.err == ""
    assert payload["ok"] is False
    assert "data" not in payload
    assert payload["error"]["code"] == "CHECK_SETUP_FAILED"
    assert repr(setup) in payload["error"]["message"]
    assert "exit code 23" in payload["error"]["message"]
    assert payload["error"]["message"].splitlines()[1:] == [
        f"setup line {line}" for line in range(6, 31)
    ]
    assert not invoked.exists()


@pytest.mark.parametrize("execution", _SETUP_EXECUTIONS)
@pytest.mark.parametrize("redirect", ["", "; exec 2>&1", "; exec 1>&2"])
def test_check_setup_success_isolates_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    execution: str,
    redirect: str,
) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    diagnostic = '[{"severity":"warning","message":"slang warning"}]'
    if redirect == "; exec 1>&2":
        diagnostic = "../../../tb/tb_top.sv:1:1: warning: slang warning"
    stub = _write_exec(
        tmp_path / "slang",
        f"#!/bin/bash\ntest \"$SETUP_DONE\" = yes || exit 42\necho '{diagnostic}'\n",
    )
    setup = (
        "export SETUP_DONE=yes; "
        "printf 'setup stdout\\n../../../tb.sv:1:1: error: from setup stdout\\n'; "
        "printf 'setup stderr\\n../../../tb.sv:2:1: error: from setup stderr\\n' >&2" + redirect
    )
    cfg = _make_config(proj, check=CheckConfig(slang=str(stub), where=execution.split("_")[0]))
    provider = _setup_provider(proj, execution, setup, monkeypatch)
    monkeypatch.setattr(cli, "_load_project", lambda args: cfg)
    monkeypatch.setattr(cli, "_collect_execution_files", lambda args: (cfg, provider, files))

    assert cli.main(["-v", "check", "--format", "json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["error_count"] == 0
    assert payload["status"] == "passed"
    assert payload["warning_count"] == 1
    assert payload["diagnostics"][0]["message"] == "slang warning"
    assert "slang warning" in captured.err
    assert "setup stdout" not in captured.err
    assert "setup stderr" not in captured.err
    assert "__solouvm_slang_" not in captured.err


@pytest.mark.parametrize(
    ("flags", "check_flags", "slang_rc", "show_start", "show_raw"),
    [
        ([], [], 0, True, False),
        (["-v"], [], 0, True, True),
        ([], [], 1, True, True),
        (["-v", "--quiet"], [], 1, False, False),
        (["-v", "--json"], [], 1, False, False),
        (["-v"], ["--format", "json"], 0, True, True),
        (["-v"], ["--format", "gcc"], 0, True, True),
    ],
)
def test_check_execution_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    check_flags: list[str],
    slang_rc: int,
    show_start: bool,
    show_raw: bool,
) -> None:
    files = _make_stub_project(tmp_path)
    stub = _write_exec(
        tmp_path / "slang",
        "#!/bin/bash\n"
        'test "$SETUP_DONE" = yes || exit 42\n'
        "echo '[]'\n"
        'for line in {1..30}; do echo "raw line $line" >&2; done\n'
        f"exit {slang_rc}\n",
    )
    cfg = _make_config(tmp_path, simulator="verilator", check=CheckConfig(slang=str(stub)))
    provider = _local_provider(
        tmp_path, setup="export SETUP_DONE=yes; echo 'error: setup chatter' >&2"
    )
    monkeypatch.setattr(cli, "_load_project", lambda args: cfg)
    monkeypatch.setattr(cli, "_collect_execution_files", lambda args: (cfg, provider, files))

    assert cli.main([*flags, "check", "--sim", "verilator", *check_flags]) == slang_rc
    captured = capsys.readouterr()
    logs = captured.err if check_flags else captured.out
    assert ("check: slang on local (4 files)" in logs) == show_start
    assert [line for line in logs.splitlines() if line.startswith("raw line ")] == (
        [f"raw line {line}" for line in range(6, 31)] if show_raw else []
    )
    assert "setup chatter" not in captured.out + captured.err
    if "--quiet" in flags or "--json" in flags:
        assert captured.err == ""
    if "--json" in flags:
        payload = json.loads(captured.out)
        assert payload["command"] == "check"
        assert payload["data"]["status"] == "failed"
        assert payload["data"]["error_count"] == 1
    if "json" in check_flags:
        assert json.loads(captured.out)["error_count"] == 0
    if "gcc" in check_flags:
        assert not captured.out.strip()


@pytest.mark.parametrize("where", ["auto", "local"])
@pytest.mark.parametrize("setup", ["", "exit 23"])
@pytest.mark.parametrize("sync_kind", ["none", "rsync"])
def test_local_check_ignores_ssh_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, setup: str, sync_kind: str
) -> None:
    files = _make_stub_project(tmp_path)
    stub = _write_exec(tmp_path / "slang", "#!/bin/bash\necho '[]'\n")
    config = _make_config(tmp_path, check=CheckConfig(slang=str(stub), where=where))
    remote_root = tmp_path / "remote"
    transport = _StubRemoteTransport(remote_root)
    sync = NoneSync() if sync_kind == "none" else _StubRemoteSync(remote_root)
    provider = Provider(
        name="farm", transport=transport, launcher=MakeLauncher(), sync=sync, setup=setup
    )

    def unexpected_setup(*args, **kwargs):
        pytest.fail("local check wrapped a remote setup")

    monkeypatch.setattr(slang, "_with_setup", unexpected_setup)
    result, code = run_check(config=config, files=files, provider=provider)
    assert code == 0
    assert result.where == "local"
    assert result.files_checked == 4
    assert transport.exec_calls == []


def test_local_check_keeps_setup_with_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = _make_stub_project(tmp_path)
    stub = _write_exec(
        tmp_path / "slang",
        '#!/bin/bash\ntest "$SETUP_DONE" = yes || exit 42\necho "[]"\n',
    )
    config = _make_config(tmp_path, check=CheckConfig(slang=str(stub), where="local"))
    monkeypatch.delenv("SETUP_DONE", raising=False)
    provider = Provider(
        name="local",
        transport=LocalTransport(root=tmp_path),
        launcher=MakeLauncher(),
        sync=_StubRemoteSync(tmp_path / "sync"),
        setup="export SETUP_DONE=yes",
    )
    result, code = run_check(config=config, files=files, provider=provider)
    assert code == 0
    assert result.where == "local"
    assert result.files_checked == 4


def test_local_check_keeps_setup_for_transport_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _make_stub_project(tmp_path)
    stub = _write_exec(
        tmp_path / "slang",
        '#!/bin/bash\ntest "$SETUP_DONE" = yes || exit 42\necho "[]"\n',
    )
    config = _make_config(tmp_path, check=CheckConfig(slang=str(stub), where="local"))
    transport = _StubRemoteTransport(tmp_path)
    monkeypatch.setattr(transport, "kind", "local")
    monkeypatch.delenv("SETUP_DONE", raising=False)
    provider = Provider(
        name="local",
        transport=transport,
        launcher=MakeLauncher(),
        sync=NoneSync(),
        setup="export SETUP_DONE=yes",
    )
    assert not slang.is_remote_provider(provider)
    result, code = run_check(config=config, files=files, provider=provider)
    assert code == 0
    assert result.where == "local"
    assert result.files_checked == 4
    assert transport.exec_calls == []


@pytest.mark.parametrize("fmt", ["text", "gcc", "json", "envelope"])
@pytest.mark.parametrize("other_enabled", [True, False])
def test_disabled_check_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fmt: str,
    other_enabled: bool,
) -> None:
    config_path = tmp_path / "solouvm.conf.py"
    config_data = {
        "top": "tb_top",
        "default_simulator": "vcs",
        "simulators": [
            {
                "name": "vcs",
                "builtin": "vcs",
                "check": {"enabled": False, "reason": "protected VIP"},
            },
            {"name": "xezim", "builtin": "xezim", "check": {"enabled": other_enabled}},
            {"name": "verilator", "builtin": "verilator", "check": {"enabled": other_enabled}},
        ],
    }
    config_path.write_text(f"CFG = {config_data!r}\n", encoding="utf-8")

    def unexpected_call(*args, **kwargs):
        pytest.fail("disabled check called an execution dependency")

    monkeypatch.setattr(cli, "get_provider", unexpected_call)
    monkeypatch.setattr(cli, "collect_project_files", unexpected_call)
    monkeypatch.setattr(cli, "run_check", unexpected_call)
    monkeypatch.setattr(slang, "resolve_check_where", unexpected_call)
    monkeypatch.setattr(slang, "run_slang", unexpected_call)
    monkeypatch.setattr(SshTransport, "exec", unexpected_call)
    monkeypatch.chdir(tmp_path)
    flags = ["--json", "check"] if fmt == "envelope" else ["check", "--format", fmt]
    assert cli.main([*flags, "--sim", "vcs"]) == 0
    captured = capsys.readouterr()
    message = "check: skipped (sim=vcs, reason=protected VIP)"
    if fmt == "text":
        assert message in captured.out
        next_command = "check --sim xezim" if other_enabled else "build --sim vcs"
        assert f"next: solouvm {next_command}" in captured.out
        assert captured.err == ""
    elif fmt == "gcc":
        assert captured.out == ""
        assert message in captured.err
        assert len(captured.err.splitlines()) == 1
    else:
        payload = json.loads(captured.out)
        if fmt == "envelope":
            assert payload["next"] == []
            payload = payload["data"]
        assert payload["ok"] is True
        assert payload["status"] == "skipped"
        assert payload["skipped"] is True
        assert payload["skip_reason"] == "protected VIP"
        assert payload["sim"] == "vcs"
        assert payload["files_checked"] == 0
        assert payload["diagnostics"] == []
        assert captured.err == ""
    assert not (tmp_path / ".solouvm" / "check").exists()


def test_disabled_check_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import solouvm.check as check

    def unexpected_call(*args, **kwargs):
        pytest.fail("disabled check called slang")

    monkeypatch.setattr(check, "run_slang", unexpected_call)
    config = _make_config(tmp_path, check=CheckConfig(enabled=False))
    files = _make_stub_project(tmp_path)
    result, code = run_check(config=config, files=files, provider=_local_provider(tmp_path))
    assert code == 0
    assert result.skipped is True
    assert result.to_dict()["status"] == "skipped"
    assert result.skip_reason == "disabled"


def test_disabled_check_api_rejects_invalid_format(tmp_path: Path) -> None:
    config = _make_config(tmp_path, check=CheckConfig(enabled=False))
    with pytest.raises(ConfigError) as exc_info:
        run_check(
            config=config,
            files=_make_stub_project(tmp_path),
            provider=_local_provider(tmp_path),
            fmt="invalid",
        )
    assert exc_info.value.code == "CFG_INVALID"


@pytest.mark.parametrize("exclude", [[], ["*"]], ids=["checked", "empty"])
def test_check_json_reports_active_simulator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exclude: list[str],
) -> None:
    files = _make_stub_project(tmp_path)
    stub = _write_exec(tmp_path / "slang", "#!/bin/bash\necho '[]'\n")
    config = _make_config(
        tmp_path, simulator="verilator", check=CheckConfig(slang=str(stub), exclude=exclude)
    )
    provider = _local_provider(tmp_path)
    monkeypatch.setattr(cli, "_load_project", lambda args: config)
    monkeypatch.setattr(cli, "_collect_execution_files", lambda args: (config, provider, files))

    assert cli.main(["check", "--sim", "verilator", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "passed"
    assert payload["sim"] == "verilator"
    assert payload["files_checked"] == (0 if exclude else 4)


# ------------------------------------------------------------------ where & CHECK_UNAVAILABLE


def test_where_local_missing_slang_raises_check_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    monkeypatch.setenv("PATH", "")

    for where_mode in ("local", "auto"):
        cfg = _make_config(proj, check=CheckConfig(slang="nonexistent_slang", where=where_mode))
        with pytest.raises(InfraError) as exc_info:
            run_check(
                config=cfg,
                files=files,
                provider=_local_provider(proj),
            )
        assert exc_info.value.code == "CHECK_UNAVAILABLE"
        assert exc_info.value.exit_code == 2


@pytest.mark.parametrize("outside_on_fallback", [False, True], ids=["inside", "outside"])
def test_where_remote_and_auto_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    outside_on_fallback: bool,
) -> None:
    proj = tmp_path / "proj"
    remote_root = tmp_path / "remote"
    files = _make_stub_project(proj)

    def remote_handler(argv: list[str], cwd: str, rroot: Path) -> int:
        # Handle wrapped bash -c "... > slang.stdout 2> slang.stderr"
        assert cwd == ".solouvm/check/vcs"
        assert argv[0] == "bash" and argv[1] == "-c"
        check_dir = rroot / ".solouvm" / "check" / "vcs"
        (check_dir / "slang.stdout").write_text("[]\n", encoding="utf-8")
        (check_dir / "slang.stderr").write_text("", encoding="utf-8")
        return 0

    transport = _StubRemoteTransport(remote_root, handler=remote_handler)
    sync = _StubRemoteSync(remote_root)
    remote_prov = Provider(name="farm", transport=transport, launcher=MakeLauncher(), sync=sync)

    outside_path = "/opt/remote_only/ip.sv"
    outside_entry = FileEntry(outside_path, "rtl", outside_path, outside_root=True)
    if outside_on_fallback:
        files.entries.append(outside_entry)
        files.groups["rtl"].append(outside_path)

    # 1. auto with missing slang on A -> falls back to remote
    monkeypatch.setenv("PATH", "")
    cfg_auto = _make_config(proj, check=CheckConfig(slang="slang", where="auto"))
    res, rc = run_check(
        config=cfg_auto,
        files=files,
        provider=remote_prov,
    )
    assert rc == 0
    assert res.where == "remote"
    assert res.warnings == [slang.REMOTE_FALLBACK_WARNING]
    assert ".solouvm/check/vcs/check.f" in sync.pushed_manifests[0]
    capsys.readouterr()
    monkeypatch.setattr(cli, "_load_project", lambda args: cfg_auto)
    monkeypatch.setattr(
        cli, "_collect_execution_files", lambda args: (cfg_auto, remote_prov, files)
    )
    assert cli.main(["check"]) == 0
    captured = capsys.readouterr()
    assert slang.REMOTE_FALLBACK_WARNING in captured.err
    assert slang.REMOTE_FALLBACK_WARNING not in captured.out
    assert cli.main(["check", "--format", "gcc"]) == 0
    captured = capsys.readouterr()
    assert slang.REMOTE_FALLBACK_WARNING in captured.err
    assert "outside-root" not in captured.err
    assert captured.out == ""
    assert cli.main(["--json", "check"]) == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)["data"]
    assert data["status"] == "passed"
    assert data["warnings"] == [slang.REMOTE_FALLBACK_WARNING]
    assert captured.err == ""

    with pytest.raises(InfraError) as exc_auto_local:
        run_check(config=cfg_auto, files=files, provider=_local_provider(proj))
    assert exc_auto_local.value.code == "CHECK_UNAVAILABLE"

    # 2. auto with local slang present AND outside_root -> switches to remote with notice
    stub_local = _write_exec(
        tmp_path / "bin" / "slang",
        "#!/usr/bin/env bash\necho '[]'\nexit 0\n",
    )
    if not outside_on_fallback:
        files.entries.append(outside_entry)
        files.groups["rtl"].append(outside_path)
    cfg_outside = _make_config(proj, check=CheckConfig(slang=str(stub_local), where="auto"))
    res_out, rc_out = run_check(
        config=cfg_outside,
        files=files,
        provider=remote_prov,
    )
    assert rc_out == 0
    assert res_out.where == "remote"
    assert any("outside-root" in w for w in res_out.warnings)
    assert slang.REMOTE_FALLBACK_WARNING not in res_out.warnings

    # 3. auto with outside_root missing on A and local provider -> CHECK_UNAVAILABLE
    with pytest.raises(InfraError) as exc_out:
        run_check(
            config=cfg_outside,
            files=files,
            provider=_local_provider(proj),
        )
    assert exc_out.value.code == "CHECK_UNAVAILABLE"

    # 4. remote requested with local provider -> CHECK_UNAVAILABLE
    with pytest.raises(InfraError) as exc_rem_local:
        run_check(
            config=cfg_outside,
            files=files,
            provider=_local_provider(proj),
            where="remote",
        )
    assert exc_rem_local.value.code == "CHECK_UNAVAILABLE"


def test_remote_missing_slang_raises_check_unavailable(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    remote_root = tmp_path / "remote"
    files = _make_stub_project(proj)

    def missing_handler(argv: list[str], cwd: str, rroot: Path) -> int:
        _ = argv, cwd
        check_dir = rroot / ".solouvm" / "check" / "vcs"
        (check_dir / "slang.stdout").write_text("", encoding="utf-8")
        (check_dir / "slang.stderr").write_text(
            "bash: slang: command not found\n", encoding="utf-8"
        )
        return 127

    transport = _StubRemoteTransport(remote_root, handler=missing_handler)
    sync = _StubRemoteSync(remote_root)
    prov = Provider(name="farm", transport=transport, launcher=MakeLauncher(), sync=sync)
    cfg = _make_config(proj, check=CheckConfig(slang="slang", where="remote"))
    with pytest.raises(InfraError) as exc_info:
        run_check(config=cfg, files=files, provider=prov)
    assert exc_info.value.code == "CHECK_UNAVAILABLE"


def test_check_path_helpers_handle_sibling_rtl(tmp_path: Path) -> None:
    from solouvm.check.slang import format_check_path, normalize_diag_path

    repo = tmp_path / "repo"
    rtl_dir = repo / "rtl"
    dv_dir = repo / "dv"
    rtl_dir.mkdir(parents=True)
    dv_dir.mkdir(parents=True)
    dut = rtl_dir / "dut.sv"
    dut.write_text("module dut; endmodule\n", encoding="utf-8")

    formatted = format_check_path(
        dv_dir,
        dv_dir.resolve(),
        "../rtl/dut.sv",
        expand_local=False,
    )
    assert formatted == "../../../rtl/dut.sv"
    assert normalize_diag_path("../../../rtl/dut.sv", dv_dir) == "../rtl/dut.sv"
    assert normalize_diag_path(str(dut), dv_dir) == Path(os.path.normpath(str(dut))).as_posix()


def test_slang_dependency_warnings_are_not_counted(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    stub = _write_exec(
        tmp_path / "bin" / "slang_dep",
        "#!/usr/bin/env bash\n"
        'echo "../../../.solouvm/packages/uvm-questa-1.2/src/base/uvm_resource.svh:1666:1: '
        'warning: for loop has empty body"\n'
        'echo "../../../.solouvm/packages/uvm-questa-1.2/src/seq/uvm_sequencer.svh:171:1: '
        'warning: while loop has empty body"\n'
        "echo \"../../../rtl/axi_slv.sv:12:5: warning: unused variable 'cnt'\"\n"
        "exit 0\n",
    )
    cfg = _make_config(proj, check=CheckConfig(slang=str(stub)))
    res, rc = run_check(config=cfg, files=files, provider=_local_provider(proj))

    assert rc == 0
    assert res.ok
    assert res.error_count == 0
    assert res.warning_count == 1
    assert [d.file for d in res.diagnostics] == ["rtl/axi_slv.sv"]
    assert [d.file for d in res.dependency_warnings] == [
        ".solouvm/packages/uvm-questa-1.2/src/base/uvm_resource.svh",
        ".solouvm/packages/uvm-questa-1.2/src/seq/uvm_sequencer.svh",
    ]

    text_out = format_check_result(res, fmt="text")
    assert "uvm_resource.svh" not in text_out
    assert "rtl/axi_slv.sv:12:5: warning: unused variable 'cnt'" in text_out
    assert "slang: 0 errors, 1 warning" in text_out
    assert "2 dependency warnings under .solouvm not counted" in text_out

    payload = json.loads(format_check_result(res, fmt="json"))
    assert payload["warning_count"] == 1
    assert payload["dependency_warning_count"] == 2
    assert [d["file"] for d in payload["dependency_warnings"]] == [
        ".solouvm/packages/uvm-questa-1.2/src/base/uvm_resource.svh",
        ".solouvm/packages/uvm-questa-1.2/src/seq/uvm_sequencer.svh",
    ]


def test_slang_dependency_errors_are_still_counted(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    files = _make_stub_project(proj)
    stub = _write_exec(
        tmp_path / "bin" / "slang_dep_err",
        "#!/usr/bin/env bash\n"
        'echo "../../../.solouvm/packages/uvm-questa-1.2/src/dpi/uvm_dpi.svh:5:1: '
        'error: failed to include dependency header"\n'
        "exit 1\n",
    )
    cfg = _make_config(proj, check=CheckConfig(slang=str(stub)))
    res, rc = run_check(config=cfg, files=files, provider=_local_provider(proj))

    assert rc == 1
    assert not res.ok
    assert res.error_count == 1
    assert res.warning_count == 0
    assert res.dependency_warnings == []
    assert res.diagnostics[0].file == ".solouvm/packages/uvm-questa-1.2/src/dpi/uvm_dpi.svh"
    text_out = format_check_result(res, fmt="text")
    assert "failed to include dependency header" in text_out
    assert "slang: 1 error, 0 warnings" in text_out
