"""Offline tests for the optional SpyGlass layer of solouvm check."""

from __future__ import annotations

import fcntl
import io
import json
import os
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from solouvm.check import slang, spyglass
from solouvm.cli import main
from solouvm.config import load_config
from solouvm.errors import InfraError

_REPORT = """\
ID       Rule                    Alias                   Severity    File                                    Line    Wt    Message
##### BuiltIn -> RuleGroup=DetectTop #####
[1]      DetectTopDesignUnits    DetectTopDesignUnits    Info        rtl/axi4_master_fixture.sv              12      2     Module axi4_master_fixture is a top level design unit
[108]    ErrorAnalyzeBBox        ErrorAnalyzeBBox        Error       rtl/axi4_slave_fixture.sv               12      10    UnsynthesizedDU: ...
#### Non-BuiltIn -> Goal=lint/lint_rtl
[56]     SYNTH_5273                                      SynthesisError  rtl/axi4_slave_fixture.sv           90      1000  axi4_slave_fixture - ...
[57]     W415a                   NetFanout               Warning     rtl/axi4_slave_fixture.sv               91      5     W415a warning
[58]     W415aa                                          WARNING     ./rtl/axi4_slave_fixture.sv             91      5     Similar rule
[59]     OtherInfo               OtherInfo               INFO        rtl/axi4_master_fixture.sv              42      2     Extra information
[60]     BadReport                                       Error       /tmp/sgp/work2/lint/generated.rpt       3       8     Internal report detail
"""  # noqa: E501


def _write(root: Path, name: str, text: str = "") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tool(root: Path, name: str, script: str) -> Path:
    path = _write(root, name, f"#!/bin/sh\n{script}\n")
    path.chmod(0o755)
    return path


def _project(root: Path, **check: object) -> Path:
    slang_bin = _tool(root, "slang-stub", "printf '[]\\n'")
    source = "rtl/axi4_slave_fixture.sv"
    _write(root, source, "module check_top; endmodule\n")
    _write(root, "rtl/axi4_master_fixture.sv", "module master; endmodule\n")
    _write(root, "filelist.py", f"FILES = {{'rtl': [{source!r}]}}\n")
    config = {
        "simulators": [{"name": "fake", "builtin": "fake"}],
        "top": "check_top",
        "check": {"slang": str(slang_bin), "where": "local", "uvm_src": "", **check},
    }
    return _write(root, "solouvm.conf.py", f"CFG = {config!r}\n")


@dataclass
class _Remote:
    mkdir_status: int = 0
    upload_fails: bool = False
    tool_status: int = 1
    report: str = _REPORT
    stderr: str = ""
    hosts: list[str] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    archive_entries: list[dict[str, str]] = field(default_factory=list)
    dirs: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    def connect(self, *, host: str, workdir: str) -> _Remote:
        assert workdir == "/tmp"
        self.hosts.append(host)
        return self

    def exec_capture(
        self, argv: list[str], *, cwd: str = ".", check: bool, timeout: int
    ) -> tuple[int, str, str]:
        assert not check
        if argv[:2] == ["mktemp", "-d"]:
            assert cwd == "." and timeout == 30
            if self.mkdir_status:
                return self.mkdir_status, "", self.stderr
            directory = argv[2].removesuffix("XXXXXX") + "A1b2C3"
            assert directory.startswith("/tmp/solouvm-spyglass-")
            self.dirs.append(directory)
            return 0, f"{directory}\n", ""
        assert argv[:2] == ["bash", "-lc"]
        assert cwd == self.dirs[-1] == argv[4]
        assert "flock -n" in argv[2] and "rm -rf" in argv[2]
        assert timeout == int(argv[7].removesuffix("s")) + 30
        self.commands.append(argv)
        return self.tool_status, self.report, self.stderr

    def put(self, path: str, data: bytes) -> None:
        assert path == f"{self.dirs[-1]}/inputs.tar.gz"
        if self.upload_fails:
            raise InfraError("SSH upload failed")
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            self.archive_entries.append(
                {
                    member.name: archive.extractfile(member).read().decode()
                    for member in archive
                    if member.isfile()
                }
            )

    def exec(self, argv: list[str], *, check: bool, timeout: int) -> int:
        assert argv[:3] == ["rm", "-rf", "--"]
        assert not check and timeout == 30
        self.removed.append(argv[3])
        return 0


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Remote:
    fake = _Remote()
    monkeypatch.setattr(spyglass, "SshTransport", fake.connect)
    monkeypatch.setattr(spyglass, "_LOCK_PATH", tmp_path / "spyglass.lock")
    return fake


def test_parse_moresimple_report() -> None:
    diagnostics = spyglass.parse_report(
        _REPORT + "[61] FatalRule Fatal rtl/path with spaces.sv 41 2 Fatal diagnostic\n"
    )
    assert [(diag.to_dict()["rule"], diag.severity, diag.line) for diag in diagnostics] == [
        ("DetectTopDesignUnits", "info", 12),
        ("ErrorAnalyzeBBox", "error", 12),
        ("SYNTH_5273", "error", 90),
        ("W415a", "warning", 91),
        ("W415aa", "warning", 91),
        ("OtherInfo", "info", 42),
        ("FatalRule", "error", 41),
    ]
    assert diagnostics[2].file == "rtl/axi4_slave_fixture.sv"
    assert diagnostics[2].col == 0
    assert diagnostics[2].message == "axi4_slave_fixture - ..."
    assert diagnostics[-1].file == "rtl/path with spaces.sv"


@pytest.mark.parametrize("scope", [None, ["**"]], ids=["default-scope", "broad-scope"])
def test_spyglass_cli_report_and_upload(
    tmp_path: Path, remote: _Remote, capsys: pytest.CaptureFixture[str], scope: list[str] | None
) -> None:
    settings = {
        "enabled": True,
        "host": "lint-rocky",
        "home": "/tools/Spy Glass",
        "top": "check$top",
        "args": ["-test-arg", "value with spaces"],
        "timeout_s": 21,
    }
    if scope is not None:
        settings["scope"] = scope
    ignores = [
        {"linter": "spyglass", "file": "rtl/**", "rule": "SYNTH_5273", "reason": "test"},
        {"linter": "spyglass", "file": "rtl/**", "rule": "W415a", "reason": "test"},
        {"linter": "spyglass", "file": "rtl/*.sv", "rule": "W415a", "reason": "overlap"},
    ]
    config = _project(tmp_path, spyglass=settings, ignore=ignores, exclude=["rtl/skip/**"])
    _write(tmp_path, "rtl/include/defines.svh")
    _write(tmp_path, "rtl/skip/excluded.sv")
    _write(tmp_path, "rtl/.solouvm/cache.sv")
    _write(tmp_path, ".solouvm/build/generated.sv")
    outside_rtl = _write(tmp_path, "verif/tb/not_rtl.sv")
    (tmp_path / "rtl" / "linked.sv").symlink_to(outside_rtl)

    argv = ["-c", str(config), "check"]
    assert main([*argv, "--json"]) == 2
    data = json.loads(capsys.readouterr().out)["data"]
    report = data["linters"]["spyglass"]
    assert data["layers"] == ["slang", "spyglass"]
    assert (data["error_count"], data["warning_count"]) == (1, 1)
    assert (report["errors"], report["warnings"], report["infos"], report["ignored"]) == (
        1,
        1,
        2,
        2,
    )
    assert report["status"] == "failed"
    assert [diag["rule"] for diag in report["diagnostics"]] == [
        "DetectTopDesignUnits",
        "ErrorAnalyzeBBox",
        "W415aa",
        "OtherInfo",
    ]
    assert data["diagnostics"] == report["diagnostics"]
    assert remote.hosts == ["lint-rocky"]
    assert remote.commands[0][5:] == [
        "work/lint/lint/lint_rtl/spyglass_reports/moresimple.rpt",
        "/tools/Spy Glass",
        "21s",
        "/tools/Spy Glass/bin/spyglass",
        "-project",
        "lint.prj",
        "-goal",
        "lint/lint_rtl",
        "-batch",
        "-test-arg",
        "value with spaces",
    ]
    directory = remote.dirs[0]
    archive = remote.archive_entries[0]
    assert archive["lint.prj"].splitlines() == [
        "read_file -type sourcelist ./files.f",
        "set_option enableSV yes",
        "set_option language_mode mixed",
        f"set_option projectwdir {directory}/work",
        "set_option top {check$top}",
    ]
    assert archive["files.f"].splitlines() == [
        "rtl/axi4_master_fixture.sv",
        "rtl/axi4_slave_fixture.sv",
    ]
    assert set(archive) == {
        "lint.prj",
        "files.f",
        "rtl/axi4_master_fixture.sv",
        "rtl/axi4_slave_fixture.sv",
        "rtl/include/defines.svh",
    }

    assert main(argv) == 2
    text = capsys.readouterr()
    assert "[spyglass] error: [ErrorAnalyzeBBox] UnsynthesizedDU: ..." in text.out
    assert "spyglass: 1 error, 1 warning" in text.out
    assert "spyglass: 2 ignored by check.ignore" in text.err
    assert "top level design unit" not in text.out
    assert "Extra information" not in text.out
    assert "Internal report detail" not in text.out
    assert main([*argv, "--format", "json"]) == 2
    assert json.loads(capsys.readouterr().out)["linters"]["spyglass"] == report
    assert len(set(remote.dirs)) == 3
    assert remote.removed == remote.dirs


def test_default_and_explicitly_disabled_spyglass_are_identical(
    tmp_path: Path,
    remote: _Remote,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(slang, "time", SimpleNamespace(monotonic=lambda: 0.0))
    config = _project(tmp_path)
    argv = ["-c", str(config), "check"]
    assert main([*argv, "--json"]) == 0
    default_json = capsys.readouterr()
    assert main(argv) == 0
    default_text = capsys.readouterr()

    _project(tmp_path, spyglass={"enabled": False})
    assert main([*argv, "--json"]) == 0
    assert capsys.readouterr() == default_json
    assert main(argv) == 0
    assert capsys.readouterr() == default_text
    data = json.loads(default_json.out)["data"]
    assert data["layers"] == ["slang"]
    assert "linters" not in data
    assert remote.hosts == []
    assert not spyglass._LOCK_PATH.exists()


@pytest.mark.parametrize(
    "scenario,detail",
    [
        ("ssh", "Connection refused"),
        ("license", "SpyGlass license checkout failed"),
        ("timeout", "SpyGlass timed out"),
        ("busy", "另一个 SpyGlass 检查在跑"),
        ("upload", "SSH upload failed"),
    ],
)
def test_remote_failure_preserves_other_linter_results(
    tmp_path: Path,
    remote: _Remote,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    detail: str,
) -> None:
    config = _project(
        tmp_path,
        linters=["svlint"],
        spyglass={"enabled": True, "host": "lint", "home": "/tools/sg"},
    )
    _tool(
        tmp_path,
        "bin/svlint",
        "printf 'Warning\\trtl/axi4_slave_fixture.sv:2:1\\tLocal lint warning\\n'",
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    remote.report = ""
    if scenario == "ssh":
        remote.mkdir_status = 255
        remote.stderr = "ssh: connect to host lint port 22: Connection refused"
    elif scenario == "license":
        remote.tool_status = 74
        remote.stderr = "Error: Failed to get a license for SpyGlass\nSpyGlass report missing"
    elif scenario == "timeout":
        remote.tool_status = 124
    elif scenario == "busy":
        remote.tool_status = 75
    elif scenario == "upload":
        remote.upload_fails = True

    assert main(["-c", str(config), "check", "--json"]) == 2
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["layers"] == ["slang", "svlint", "spyglass"]
    assert (data["error_count"], data["warning_count"]) == (1, 1)
    assert data["linters"]["svlint"]["diagnostics"][0]["message"] == "Local lint warning"
    result = data["linters"]["spyglass"]
    assert result["errors"] == len(result["diagnostics"]) == 1
    assert result["diagnostics"][0]["file"] == ""
    assert detail in result["diagnostics"][0]["message"]
    assert remote.removed == remote.dirs


def test_local_lock_conflict_prevents_ssh(
    tmp_path: Path, remote: _Remote, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(tmp_path, spyglass={"enabled": True, "host": "lint", "home": "/tools/sg"})
    with spyglass._LOCK_PATH.open("a") as locked:
        fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert main(["-c", str(config), "check", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["spyglass"]
    assert result["errors"] == 1
    assert result["diagnostics"][0]["message"] == "另一个 SpyGlass 检查在跑"
    assert remote.hosts == []


def test_remote_script_reads_goal_report_and_cleans_on_lint_failure(tmp_path: Path) -> None:
    home = tmp_path / "spyglass stub"
    config = load_config(
        _project(
            tmp_path,
            spyglass={"home": str(home), "scope": ["rtl/axi4_slave_fixture.sv"]},
        )
    )
    directory = tmp_path / "scratch"
    directory.mkdir()
    sources, headers = spyglass._rtl_inputs(config)
    assert sources == ["rtl/axi4_slave_fixture.sv"]
    archive = spyglass._input_archive(config, directory.as_posix(), sources, headers)
    (directory / "inputs.tar.gz").write_bytes(archive)
    _tool(tmp_path, "bin/flock", 'shift 4\nexec "$@"')
    _tool(tmp_path, "bin/timeout", 'shift 2\nexec "$@"')
    _tool(
        home,
        "bin/spyglass",
        """
set -e
test "$SPYGLASS_HOME/bin/spyglass" = "$0"
test "$*" = "-project lint.prj -goal lint/lint_rtl -batch"
test "$(cat files.f)" = "rtl/axi4_slave_fixture.sv"
test -f rtl/axi4_slave_fixture.sv
test ! -e rtl/axi4_master_fixture.sv
report=work/lint/lint/lint_rtl/spyglass_reports/moresimple.rpt
mkdir -p "${report%/*}"
printf '[56] SYNTH_5273 SynthesisError rtl/axi4_slave_fixture.sv 90 1000 fixture\\n' > "$report"
exit 1
""",
    )
    command = [
        "bash",
        "-c",
        spyglass._RUN_REMOTE,
        "solouvm-spyglass",
        str(directory),
        "work/lint/lint/lint_rtl/spyglass_reports/moresimple.rpt",
        str(home),
        "30s",
        str(home / "bin/spyglass"),
        "-project",
        "lint.prj",
        "-goal",
        "lint/lint_rtl",
        "-batch",
    ]
    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 1, completed.stderr
    assert [diag.to_dict()["rule"] for diag in spyglass.parse_report(completed.stdout)] == [
        "SYNTH_5273"
    ]
    assert not directory.exists()
