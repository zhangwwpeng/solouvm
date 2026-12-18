"""Tests for solouvm.config (task 10)."""

from __future__ import annotations

import getpass
import json
import shlex
import textwrap
from dataclasses import asdict
from pathlib import Path

import pytest

from solouvm.cli import main
from solouvm.config import (
    DEFAULTS,
    BuildConfig,
    Config,
    deep_merge,
    expand_env,
    find_config,
    load_config,
)
from solouvm.config.schema import SVFMT_DEFAULT_ARGS
from solouvm.errors import ConfigError
from solouvm.model import Checks, Waiver

MINIMAL = 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top"}\n'


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    write(root / "solouvm.conf.py", MINIMAL)
    return root


def conf(root: Path, body: str) -> Path:
    return write(root / "solouvm.conf.py", body)


def raises(code: str, func, *args, **kwargs) -> ConfigError:
    with pytest.raises(ConfigError) as info:
        func(*args, **kwargs)
    assert info.value.code == code, str(info.value)
    return info.value


def test_instance_check_merge_and_expansion(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHECK_TEST_ROOT", "/local/check")
    conf(
        project,
        """
        CFG = {
            "top": "tb_top",
            "default_simulator": "vcs",
            "check": {
                "where": "local",
                "uvm_src": "$CHECK_TEST_ROOT/uvm",
                "exclude": ["tb/vip/*"],
                "slang_args": ["--timescale", "1ns/1ps"],
            },
            "simulators": [
                {"name": "vcs", "builtin": "vcs", "check": {
                    "enabled": False, "reason": "protected VIP", "where": "remote",
                    "exclude": [], "slang_args": ["--timescale", "1ps/1ps"],
                }},
                {"name": "verilator", "builtin": "verilator"},
            ],
        }
        """,
    )
    config = load_config(project)
    assert config.check.enabled is False
    assert config.check.reason == "protected VIP"
    assert config.check.where == "remote"
    assert config.check.uvm_src == "$CHECK_TEST_ROOT/uvm"
    assert config.check.exclude == []
    assert config.check.slang_args == ["--timescale", "1ps/1ps"]
    config.select_simulator("verilator")
    assert config.check.enabled is True
    assert config.check.where == "local"
    assert config.check.uvm_src == "/local/check/uvm"
    assert config.check.exclude == ["tb/vip/*"]
    assert config.check.slang_args == ["--timescale", "1ns/1ps"]


@pytest.mark.parametrize("enabled", [0, 1, "false"])
@pytest.mark.parametrize("target", ["CFG", 'CFG["simulators"][0]'])
def test_check_enabled_requires_bool(project: Path, enabled: object, target: str) -> None:
    conf(project, MINIMAL + f'{target}["check"] = {{"enabled": {enabled!r}}}\n')
    error = raises("CFG_INVALID", load_config, project)
    assert "check.enabled" in error.message


def test_spyglass_defaults_and_simulator_overrides(project: Path) -> None:
    defaults = load_config(project).check.spyglass
    assert not defaults.enabled
    assert not defaults.host
    assert not defaults.home
    assert defaults.goal == "lint/lint_rtl"
    assert defaults.scope == ["rtl/**"]
    assert defaults.args == []
    assert defaults.top is None
    assert defaults.timeout_s == 300

    conf(
        project,
        MINIMAL
        + """
CFG["check"] = {"spyglass": {"host": "lint-rocky", "home": "/tools/sg", "timeout_s": 42}}
CFG["simulators"][0]["check"] = {"spyglass": {"enabled": True, "scope": ["./rtl/ip/**"]}}
""",
    )
    spyglass = load_config(project).check.spyglass
    assert spyglass.enabled
    assert spyglass.host == "lint-rocky"
    assert spyglass.timeout_s == 42
    assert spyglass.scope == ["rtl/ip/**"]
    assert spyglass.goal == defaults.goal


@pytest.mark.parametrize("settings", [{}, {"host": "lint"}, {"home": "/tools/sg"}])
def test_spyglass_requires_target_when_enabled(project: Path, settings: dict) -> None:
    settings = {**settings, "enabled": True}
    conf(project, MINIMAL + f'CFG["check"] = {{"spyglass": {settings!r}}}\n')
    with pytest.raises(ConfigError, match="requires both host and home"):
        load_config(project)


@pytest.mark.parametrize(
    "key,value,code",
    [
        ("unknown", True, "CFG_UNKNOWN_KEY"),
        ("enabled", 1, "CFG_INVALID"),
        ("host", "-F", "CFG_INVALID"),
        ("home", "relative/installation", "CFG_INVALID"),
        ("goal", "lint", "CFG_INVALID"),
        ("goal", "lint/../lint_rtl", "CFG_INVALID"),
        ("scope", [], "CFG_INVALID"),
        ("scope", ["../rtl/**"], "CFG_INVALID"),
        ("args", ["-goal", "another/goal"], "CFG_INVALID"),
        ("top", "top; exit", "CFG_INVALID"),
        ("timeout_s", 0, "CFG_INVALID"),
    ],
)
def test_spyglass_rejects_invalid_configuration(
    project: Path, key: str, value: object, code: str
) -> None:
    conf(project, MINIMAL + f'CFG["check"] = {{"spyglass": {{{key!r}: {value!r}}}}}\n')
    error = raises(code, load_config, project)
    assert f"check.spyglass.{key}" in error.message


def test_check_ignore_inheritance_and_override(project: Path) -> None:
    assert load_config(project).check.ignore == []
    entry = {"linter": "verilator", "file": "./rtl/*.sv", "reason": "Optional signals"}
    conf(
        project,
        MINIMAL
        + f'CFG["check"] = {{"ignore": [{entry!r}]}}\n'
        + 'CFG["default_simulator"] = "fake"\n'
        + 'CFG["simulators"].append({"name": "other", "builtin": "fake", "check": {"ignore": []}})',
    )
    config = load_config(project)
    assert config.check.ignore == [{**entry, "file": "rtl/*.sv"}]
    assert config.for_simulator("other").check.ignore == []


@pytest.mark.parametrize(
    ("overrides", "field", "error_code"),
    [
        ({}, "reason", "CFG_INVALID"),
        ({"reason": ""}, "reason", "CFG_INVALID"),
        ({"reason": " \t "}, "reason", "CFG_INVALID"),
        ({"reason": "test", "file": ""}, "file", "CFG_INVALID"),
        ({"reason": "test", "file": "/rtl/*.sv"}, "file", "CFG_INVALID"),
        ({"reason": "test", "file": "../rtl/*.sv"}, "file", "CFG_INVALID"),
        ({"reason": "test", "linter": "slang"}, "linter", "CFG_INVALID"),
        ({"reason": "test", "rule": ""}, "rule", "CFG_INVALID"),
        ({"reason": "test", "line": 0}, "line", "CFG_INVALID"),
        ({"reason": "test", "line": True}, "line", "CFG_INVALID"),
        ({"reason": "test", "lines": 1}, "lines", "CFG_UNKNOWN_KEY"),
    ],
)
def test_check_ignore_rejects_invalid_entries(
    project: Path, overrides: dict, field: str, error_code: str
) -> None:
    entry = {"linter": "verilator", "file": "rtl/*.sv", **overrides}
    conf(project, MINIMAL + f'CFG["check"] = {{"ignore": [{entry!r}]}}\n')
    error = raises(error_code, load_config, project)
    assert "check.ignore[0]" in error.message
    assert field in error.message


def test_instance_checks_rejects_enabled(project: Path) -> None:
    conf(project, MINIMAL + 'CFG["simulators"][0]["checks"] = {"enabled": False}\n')
    error = raises("CFG_INVALID", load_config, project)
    assert "checks" in error.message
    assert "enabled" in error.message


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('CFG["rootdirs"] = {}', "rootdirs"),
        ('CFG["filelist_dirs"] = []', "filelist_dirs"),
        ('CFG["packages"] = None', "packages"),
        ('CFG["simulators"][0]["packages"] = {}', "simulators[0].packages"),
    ],
)
@pytest.mark.parametrize("in_local", [False, True])
def test_removed_pkg_keys(project: Path, extra: str, message: str, in_local: bool) -> None:
    if in_local and extra.startswith('CFG["simulators"]'):
        extra = 'CFG["simulators"] = [{"name": "fake", "packages": {}}]'
    target = project / ("solouvm.local.py" if in_local else "solouvm.conf.py")
    write(
        target,
        ("LOCAL = {}\n" + extra.replace("CFG", "LOCAL") if in_local else MINIMAL + extra) + "\n",
    )
    error = raises("CFG_INVALID", load_config, project)
    assert message in error.message
    assert error.file == str(target)
    assert error.hint.count(" → ") >= 4
    assert 'use("rtl")' in error.hint


def test_pkg_sources_merge_by_name(project: Path) -> None:
    conf(
        project,
        MINIMAL
        + """
CFG["pkgs"] = {"vip": "example/vip", "rtl": {"path": "rtl", "kind": "rtl"}}
CFG["use"] = [use("vip"), use("rtl")]
""",
    )
    write(
        project / "solouvm.local.py",
        """
        LOCAL = {"pkgs": {"vip": {"ref": "stable"}, "rtl": {"dir": "new/rtl"}}}
    """,
    )
    config = load_config(project, materialize=False)
    assert [selection.name for selection in config.pkg_use] == ["vip", "rtl"]
    assert config.pkgs["vip"].ref == "stable"
    assert config.pkgs["rtl"].root == (project / "new/rtl").resolve()
    assert config.pkgs["rtl"].kind == "rtl"


def test_find_config_walks_up(project: Path) -> None:
    sub = project / "a" / "b"
    sub.mkdir(parents=True)
    assert find_config(sub) == project / "solouvm.conf.py"


def test_find_config_dir_and_file(project: Path) -> None:
    assert find_config(project) == project / "solouvm.conf.py"
    assert find_config(project / "solouvm.conf.py") == project / "solouvm.conf.py"


def test_find_config_missing_path(tmp_path: Path) -> None:
    err = raises("CFG_NOT_FOUND", find_config, tmp_path / "nope")
    assert "nope" in str(err)


def test_find_config_not_found_anywhere(tmp_path: Path) -> None:
    raises("CFG_NOT_FOUND", find_config, tmp_path, search_parents=False)


def test_load_config_accepts_dir_and_file(project: Path) -> None:
    assert load_config(project).root == project
    assert load_config(project / "solouvm.conf.py").root == project
    raises("CFG_NOT_FOUND", load_config, project / "missing.py")


# ---------------------------------------------------------------- 最小配置与默认值


def test_minimal_config_loads(project: Path) -> None:
    cfg = load_config(project / "solouvm.conf.py")
    assert isinstance(cfg, Config)
    assert cfg.active_simulator == cfg.default_simulator == "fake"
    assert cfg.top == "tb_top"
    assert cfg.project == "proj"
    assert cfg.uvm_test is None
    assert cfg.builds == {"default": BuildConfig()}
    assert cfg.builds["default"].timeout == "2h"
    assert cfg.regress.jobs == 4
    assert cfg.regress.seeds == "random:1"
    assert cfg.regress.retry_on == ["error"]
    assert cfg.run.timeout == "20m"
    assert cfg.checks == Checks()
    assert cfg.provider == "local"
    assert set(cfg.providers) == {"local"}
    assert cfg.providers["local"].transport.kind == "local"
    assert cfg.providers["local"].launcher.kind == "make"
    assert cfg.providers["local"].sync.kind == "none"
    assert cfg.check.uvm_src == "${UVM_HOME}/src"  # where=auto：不展开
    assert cfg.limits.max_jobs == 2000
    assert cfg.history.keep == 50
    assert cfg.doc.lang == "zh"
    assert cfg.triage.pass_policy == "changed"
    assert cfg.uvm.templates is None
    assert cfg.fmt.exclude == []
    assert cfg.sources["fmt.exclude"] == "default"


def test_defaults_match_doc_table() -> None:
    assert DEFAULTS["regress"]["jobs"] == 4
    assert DEFAULTS["run"]["timeout"] == "20m"
    assert DEFAULTS["checks"]["max_uvm_error"] == 0
    assert DEFAULTS["provider"] == "local"
    assert DEFAULTS["limits"]["max_jobs"] == 2000
    assert DEFAULTS["history"]["keep"] == 50
    assert DEFAULTS["doc"]["lang"] == "zh"
    assert DEFAULTS["triage"]["pass_policy"] == "changed"
    assert DEFAULTS["triage"]["packet_limit"] == 20000
    assert DEFAULTS["check"]["slang"] == "slang"
    assert DEFAULTS["fmt"]["exclude"] == []
    assert DEFAULTS["builds"] == {"default": {}}
    assert DEFAULTS["simulators"] == []
    assert DEFAULTS["default_simulator"] is None
    assert DEFAULTS["top"] is None
    assert {"packages", "rootdirs", "filelist_dirs"}.isdisjoint(DEFAULTS)


def test_config_gates_validation(project: Path) -> None:
    assert load_config(project).gates == DEFAULTS["gates"] == {}
    defaults = {
        "compare_mode": "status",
        "baseline": None,
        "on_missing_baseline": "error",
        "max_new_design_fail": 0,
        "max_unbaselined_design_fail": 0,
        "max_incomplete": None,
        "max_env_fail": None,
        "max_new_incomplete": None,
        "max_new_env_fail": None,
        "max_missing_baseline_jobs": None,
        "max_xfail": None,
        "max_unverified_build_reuse": None,
    }
    conf(
        project,
        MINIMAL + "CFG['gates'] = {'pr': {'baseline': 'R1', 'max_xfail': 3}, 'nightly': {}}\n",
    )
    write(project / "solouvm.local.py", "LOCAL = {'gates': {'pr': {'max_env_fail': 2}}}\n")
    cfg = load_config(project)
    assert asdict(cfg.gates["nightly"]) == defaults
    assert asdict(cfg.gates["pr"]) == {**defaults, "max_env_fail": 2}
    assert cfg.sources["gates.pr.baseline"] == "default"
    assert cfg.sources["gates.pr.max_env_fail"] == "local"
    assert cfg.checks == Checks()
    for gates, path in (
        ({"PR": {}}, "gates.PR"),
        ({"a" * 33: {}}, "gates." + "a" * 33),
        ({"pr": {"max_env_fail": -1}}, "gates.pr.max_env_fail"),
        ({"pr": {"max_xfail": True}}, "gates.pr.max_xfail"),
        ({"pr": {"max_unverified_build_reuse": -1}}, "gates.pr.max_unverified_build_reuse"),
        ({"pr": {"unknown": 0}}, "gates.pr.unknown"),
        ({"pr": {"compare_mode": "raw"}}, "gates.pr.compare_mode"),
        ({"pr": {"on_missing_baseline": "skip"}}, "gates.pr.on_missing_baseline"),
    ):
        conf(project, MINIMAL + f"CFG['gates'] = {gates!r}\n")
        assert path in raises("CFG_INVALID", load_config, project).message


def test_configs_do_not_share_lists(project: Path) -> None:
    a = load_config(project)
    a.incdirs.append("x")
    a.regress.retry_on.append("timeout")
    a.fmt.exclude.append("gen/**")
    a.fmt.svfmt.args.clear()
    a.fmt.ruff.args.append("--preview")
    b = load_config(project)
    assert b.incdirs == []
    assert b.regress.retry_on == ["error"]
    assert b.fmt.exclude == []
    assert b.fmt.svfmt.args == list(SVFMT_DEFAULT_ARGS)
    assert b.fmt.ruff.args == []
    assert DEFAULTS["incdirs"] == []
    assert DEFAULTS["fmt"]["exclude"] == []


def test_fmt_exclude_layers_and_validation(project: Path) -> None:
    conf(
        project,
        MINIMAL + 'CFG["fmt"] = {"exclude": ["verif/svt_tb/**", "**/generated_*.sv"]}\n',
    )
    cfg = load_config(project)
    assert cfg.fmt.exclude == ["verif/svt_tb/**", "**/generated_*.sv"]
    assert cfg.sources["fmt.exclude"] == "conf"

    write(project / "solouvm.local.py", 'LOCAL = {"fmt": {"exclude": ["rtl/*.v"]}}\n')
    cfg = load_config(project)
    assert cfg.fmt.exclude == ["rtl/*.v"]
    assert cfg.sources["fmt.exclude"] == "local"
    assert load_config(project, cli={"fmt": {"exclude": []}}).fmt.exclude == []

    for bad, message in (
        ('CFG["fmt"] = {"exclude": "rtl/*.v"}', "fmt.exclude"),
        ('CFG["fmt"] = {"exclude": [1]}', "fmt.exclude"),
        ('CFG["fmt"] = []', "fmt"),
    ):
        conf(project, MINIMAL + bad + "\n")
        assert message in raises("CFG_INVALID", load_config, project).message

    conf(project, MINIMAL + 'CFG["fmt"] = {"exclud": []}\n')
    error = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert error.message.startswith("unknown key 'fmt.exclud'")
    assert "did you mean 'fmt.exclude'?" in error.message


def test_fmt_tool_config_layers_and_sources(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = load_config(project)
    assert asdict(config.fmt) == {
        "exclude": [],
        "svfmt": {"command": None, "args": list(SVFMT_DEFAULT_ARGS)},
        "ruff": {"command": None, "args": []},
    }
    conf(
        project,
        MINIMAL
        + 'CFG["fmt"] = {"svfmt": {"command": "tools/svfmt", "args": ["--column_limit", "80"]},'
        ' "ruff": {"args": ["--line-length", "120"]}}\n',
    )
    write(project / "solouvm.local.py", 'LOCAL = {"fmt": {"svfmt": {"args": []}}}\n')
    config = load_config(project)
    assert config.fmt.svfmt.command == "tools/svfmt"
    assert config.fmt.svfmt.args == []
    assert config.fmt.ruff.args == ["--line-length", "120"]
    assert config.sources["fmt.svfmt.command"] == "conf"
    assert config.sources["fmt.svfmt.args"] == "local"
    assert config.sources["fmt.ruff.command"] == "default"
    assert config.sources["fmt.ruff.args"] == "conf"
    restored = load_config(project, cli={"fmt": {"svfmt": {"args": None, "command": None}}})
    assert restored.fmt.svfmt.command is None
    assert restored.fmt.svfmt.args == list(SVFMT_DEFAULT_ARGS)

    assert main(["-c", str(project), "config", "fmt.svfmt.args", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["entries"] == [
        {"key": "fmt.svfmt.args", "value": [], "source": "local"}
    ]


@pytest.mark.parametrize("tool", ["svfmt", "ruff"])
@pytest.mark.parametrize(
    ("values", "code", "key"),
    [
        ({"command": ""}, "CFG_INVALID", "command"),
        ({"command": " "}, "CFG_INVALID", "command"),
        ({"command": 1}, "CFG_INVALID", "command"),
        ({"args": "--preview"}, "CFG_INVALID", "args"),
        ({"args": ["--line-length", 80]}, "CFG_INVALID", "args"),
        ({"extra": []}, "CFG_UNKNOWN_KEY", "extra"),
    ],
)
def test_fmt_tool_config_rejects_invalid_values(
    project: Path, tool: str, values: dict[str, object], code: str, key: str
) -> None:
    conf(project, MINIMAL + f'CFG["fmt"] = {{{tool!r}: {values!r}}}\n')
    assert f"fmt.{tool}.{key}" in raises(code, load_config, project).message


def test_full_example_loads(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UVM_HOME", "/tools/uvm")
    conf(
        project,
        """
        from solouvm import Waiver

        CFG = {
            "project": "axi_vip",
            "simulators": [{"name": "vcs", "builtin": "vcs"}],
            "top": "tb_top",
            "uvm_test": None,
            "incdirs": ["ip/common/include"],
            "defines": ["SIM"],
            "builds": {
                "default": {},
                "gate": {"defines": ["GATE_SIM"], "compile_opts": ["+delay_mode_zero"]},
                "cov": {"coverage": True},
            },
            "regress": {"seeds": "random:1", "jobs": 16, "retry": 1,
                        "wave_on_fail": "per_signature", "max_fail": None, "budget": None},
            "run": {"timeout": "30m", "hang": "10m", "opts": ["+UVM_VERBOSITY=UVM_LOW"],
                    "env": {"AXI_VIP_DATA": "${PROJ_DATA}/axi"}},
            "checks": {"max_uvm_error": 0, "max_uvm_fatal": 0, "max_uvm_warning": None,
                       "fail_regex": ["TEST FAILED"], "pass_regex": [],
                       "env_fail_regex": ["Failed to obtain license"],
                       "waivers": [Waiver(id="AXI/OUTSTANDING", reason="known")]},
            "job": {"pre": "ulimit -c 0", "post": ""},
            "providers": {"farm": {
                "launcher": {"kind": "lsf", "queue": "normal", "resources": "rusage[mem=8000]"},
                "setup": "module load vcs/2025.06"}},
            "check": {"slang": "slang", "uvm_src": "${UVM_HOME}/src", "exclude": ["ip/enc/**"],
                      "where": "local"},
            "case_dirs": ["cases"],
            "system_doc": ["docs/verif/system.md"],
            "triage": {"pass_policy": "changed", "packet_limit": 20000, "debug_dir": "docs/debug"},
            "doc": {"lang": "zh", "out": "docs/cases"},
            "history": {"keep": 50},
            "limits": {"max_jobs": 2000},
            "plugins": [],
        }
        """,
    )
    cfg = load_config(project)
    assert cfg.project == "axi_vip"
    assert cfg.builds["gate"].defines == ["GATE_SIM"]
    assert cfg.builds["gate"].timeout == "2h"
    assert cfg.builds["cov"].coverage is True
    assert set(cfg.builds) == {"default", "gate", "cov"}
    assert cfg.regress.wave_on_fail == "per_signature"
    assert cfg.checks.fail_regex == ("TEST FAILED",)
    assert cfg.checks.waivers[0].id == "AXI/OUTSTANDING"
    assert isinstance(cfg.checks.waivers[0], Waiver)
    assert cfg.providers["farm"].launcher.queue == "normal"
    assert cfg.providers["farm"].transport.kind == "local"
    assert cfg.providers["farm"].setup == "module load vcs/2025.06"
    assert "local" in cfg.providers
    assert cfg.check.uvm_src == "/tools/uvm/src"  # where=local：在 A 上展开
    assert cfg.job.pre == "ulimit -c 0"


# ---------------------------------------------------------------- 错误


def test_unknown_top_key_suggests(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regres": {}}\n',
    )
    err = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert "regres" in err.message
    assert "regress" in err.message.replace("'regres'", "")
    assert err.file == str(project / "solouvm.conf.py")


def test_unknown_nested_key_suggests(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regress": {"jobz": 3}}\n',  # noqa: E501  # fixture config literal
    )
    err = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert "regress.jobz" in err.message
    assert "regress.jobs" in err.message


def test_unknown_key_in_named_build(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "builds": {"g": {"defnes": []}}}\n',  # noqa: E501  # fixture config literal
    )
    err = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert "builds.g.defnes" in err.message
    assert "defines" in err.message


def test_unknown_sim_key(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake", '
        '"overrides": {"buld": "x"}}], "top": "t"}\n',
    )
    err = raises("CFG_INVALID", load_config, project)
    assert "(fake).overrides.buld" in err.message
    assert "build" in err.message


def test_wrong_type_names_key_path(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regress": {"jobs": "16"}}\n',  # noqa: E501  # fixture config literal
    )
    err = raises("CFG_INVALID", load_config, project)
    assert "regress.jobs" in err.message
    assert "int" in err.message
    assert "'16'" in err.message


@pytest.mark.parametrize(
    "body",
    [
        '"regress": {"jobs": True}',
        '"regress": {"jobs": 0}',
        '"regress": {"seeds": 3}',
        '"regress": {"seeds": "5-1"}',
        '"regress": {"retry_on": ["nope"]}',
        '"regress": {"wave_on_fail": True}',
        '"run": {"timeout": "soon"}',
        '"run": {"env": {"A": 1}}',
        '"defines": "SIM"',
        '"checks": {"fail_regex": ["("]}',
        '"checks": {"fail_regex": ["a{4294967296}"]}',
        '"checks": {"waivers": [{"regex": "a{4294967296}"}]}',
        '"checks": {"waivers": ["x"]}',
        '"check": {"where": "moon"}',
        '"triage": {"pass_policy": "some"}',
        '"regress": 4',
        '"provider": "farm"',
        '"providers": {"farm": {"transport": {"kind": "telnet"}}}',
        '"simulators": [{"name": "fake", "builtin": "fake", "overrides": {"build": 3}}]',
        '"builds": {"bad name": {}}',
    ],
)
def test_invalid_values(project: Path, body: str) -> None:
    conf(
        project,
        f'CFG = {{"simulators": [{{"name": "fake", "builtin": "fake"}}], "top": "t", {body}}}\n',
    )
    raises("CFG_INVALID", load_config, project)


def test_custom_simulator_needs_full_sim(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "mysim"}], "top": "t"}\n')
    raises("CFG_INVALID", load_config, project)


def test_sim_commands_may_be_lists(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake", '
        '"overrides": {"run": ["{simv}", "-l"]}}], "top": "t"}\n',
    )
    cfg = load_config(project)
    assert shlex.split(cfg.profile.backend.run) == ["{simv}", "-l"]


@pytest.mark.parametrize("missing", ["top", "simulators"])
def test_missing_required(project: Path, missing: str) -> None:
    values = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t"}
    del values[missing]
    conf(project, f"CFG = {values!r}\n")
    err = raises("CFG_INVALID", load_config, project)
    assert missing in err.message


@pytest.mark.parametrize(
    ("entries", "default", "error"),
    [
        ([{}], None, "simulators[0].name"),
        ([{"name": "Bad"}], None, "simulators[0].name"),
        ([{"name": "fake", "builtin": "fake"}] * 2, None, "simulators[0].name"),
        ([{"name": "vcs"}], None, "(vcs).builtin"),
        ([{"name": "alias", "builtin": "missing"}], None, "(alias).builtin"),
        (
            [{"name": "alias", "builtin": "fake", "overrides": {"provider": "local"}}],
            None,
            "(alias).overrides.provider",
        ),
        ([{"name": "custom"}], None, "build, run, simv, seed, wave"),
        (
            [{"name": "alias", "builtin": "fake", "overrides": {"error_regex": ["("]}}],
            None,
            "error_regex",
        ),
        (
            [{"name": "alias", "builtin": "fake", "overrides": {"build": "echo {unknown}"}}],
            None,
            "{unknown}",
        ),
        ([{"name": "alias", "builtin": "fake", "setup": 42}], None, "(alias).setup"),
        ([], None, "simulators"),
        (
            [{"name": "first", "builtin": "fake"}, {"name": "second", "builtin": "fake"}],
            None,
            "default_simulator",
        ),
        ([{"name": "first", "builtin": "fake"}], "missing", "default_simulator 'missing'"),
        ([{"name": "alias", "builtin": "fake", "provider": "missing"}], None, "(alias).provider"),
    ],
)
def test_simulator_entry_validation(project: Path, entries, default, error: str) -> None:
    cfg = {"simulators": entries, "top": "t", "default_simulator": default}
    conf(project, f"CFG = {cfg!r}\n")
    assert error in raises("CFG_INVALID", load_config, project).message


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"ntb_opts": ""}, None),
        ({"ntb_opts": "-ntb_opts uvm-1.1d"}, None),
        ({"ntb_opts": ["-ntb_opts", "uvm-1.1d"]}, "sim.ntb_opts must be a string"),
        ({"ntb_opts": 1}, "sim.ntb_opts must be a string"),
        ({"ntb_opt": ""}, "overrides.ntb_opt: unknown key"),
    ],
)
def test_vcs_ntb_opts_override(project: Path, overrides: dict, error: str | None) -> None:
    conf(
        project,
        'CFG = {"top": "t", "simulators": '
        f'[{{"name": "vcs", "builtin": "vcs", "overrides": {overrides!r}}}]}}\n',
    )
    if error is not None:
        assert error in raises("CFG_INVALID", load_config, project).message
    else:
        assert load_config(project).profile.backend.ntb_opts == overrides["ntb_opts"]


def test_simulator_local_merge_and_default(project: Path) -> None:
    conf(
        project,
        'CFG = {"top": "t", "default_simulator": "vcs", "simulators": '
        '[{"name": "vcs", "builtin": "xrun", "overrides": {"simv": "site.out", "wave": ""}}]}\n',
    )
    (project / "solouvm.local.py").write_text(
        'LOCAL = {"default_simulator": "second", "simulators": '
        '[{"name": "vcs", "overrides": {"wave": "-wave"}, "provider": "local"}, '
        '{"name": "second", "builtin": "fake"}]}\n',
        encoding="utf-8",
    )
    config = load_config(project)
    assert config.default_simulator == "second"
    assert config.simulators["vcs"].backend.family == "xrun"
    assert config.simulators["vcs"].backend.simv == "site.out"
    assert config.simulators["vcs"].backend.wave == "-wave"
    assert config.simulators["vcs"].provider == "local"


def test_simulator_settings_merge_from_baseline(project: Path) -> None:
    conf(
        project,
        """
        from solouvm import Waiver

        CFG = {
            "top": "base_top", "default_simulator": "plain",
            "defines": ["COMMON"], "incdirs": ["common"],
            "pkgs": {"vip": {"git": "example/vip", "ref": "stable"}, "util": "example/util",
                     "local_vip": {"path": "vip"}},
            "use": [use("vip"), use("util")],
            "builds": {"default": {"compile_opts": ["-base"]}},
            "run": {"opts": ["+base"], "env": {"SHARED": "base", "KEEP": "yes"}},
            "checks": {"max_uvm_warning": 2, "waivers": [Waiver(id="BASE", reason="base")]},
            "simulators": [
                {"name": "plain", "builtin": "fake"},
                {
                    "name": "custom", "builtin": "fake", "use": [use("vip"), use("util")],
                    "top": "other_top", "defines": ["COMMON", "OTHER"],
                    "incdirs": ["common", "other"],
                    "builds": {"default": {"timeout": "30m"}, "extra": {"timeout": 80}},
                    "run": {"opts": ["+other"], "env": {"SHARED": "other"}},
                    "checks": {"max_uvm_warning": None, "waivers": [Waiver(id="SIM", reason="sim")]},
                },
            ],
        }
    """,  # noqa: E501  # fixture config literal
    )
    write(
        project / "solouvm.local.py",
        """
        LOCAL = {"simulators": [{"name": "custom", "use": [use("local_vip"), use("util")]}]}
    """,
    )
    plain = load_config(project, materialize=False).for_simulator("plain")
    custom = plain.for_simulator("custom")
    assert custom.active_simulator == "custom"
    assert list(custom.packages) == ["local_vip", "util"]
    assert custom.pkgs["local_vip"].root == (project / "vip").resolve()
    assert custom.top == "other_top"
    assert custom.defines == ["COMMON", "OTHER"]
    assert custom.incdirs == ["common", "other"]
    assert custom.builds["default"].compile_opts == ["-base"]
    assert custom.builds["default"].timeout == "30m"
    assert custom.builds["extra"].timeout == 80
    assert custom.run.opts == ["+other"]
    assert custom.run.env == {"SHARED": "other", "KEEP": "yes"}
    assert custom.checks.max_uvm_warning is None
    case_checks = Checks.from_dict({"waivers": [Waiver(id="CASE", reason="case")]}, custom.checks)
    assert [waiver.id for waiver in case_checks.waivers] == ["BASE", "SIM", "CASE"]
    custom.defines.append("ONE_VIEW")
    assert plain.for_simulator("custom").defines == ["COMMON", "OTHER"]
    assert custom.for_simulator("plain") == plain
    assert plain.packages["vip"].ref == "stable"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"use": ["vip"]}, "expected use(...)"),
        ({"use": {}}, "expected a list"),
        ({"top": ""}, ".top"),
        ({"builds": {"default": {"timeout": []}}}, ".builds.default.timeout"),
        ({"checks": {"max_uvm_warning": "2"}}, ".checks.max_uvm_warning"),
        ({"defines": ["REV={pkg_commit:unknown}"]}, "unknown package 'unknown' in pkg_commit"),
    ],
)
def test_simulator_settings_reject_invalid_overrides(
    project: Path, overrides: dict, message: str
) -> None:
    cfg = {
        "top": "tb_top",
        "default_simulator": "plain",
        "simulators": [
            {"name": "plain", "builtin": "fake"},
            {"name": "custom", "builtin": "fake", **overrides},
        ],
    }
    conf(project, f"CFG = {cfg!r}\n")
    error = raises("CFG_INVALID", load_config, project)
    assert "simulators[1] (custom)" in error.message
    assert message in error.message


@pytest.mark.parametrize("in_local", [False, True])
def test_legacy_simulator_keys_require_migration(project: Path, in_local: bool) -> None:
    legacy = '{"simulator": "fake", "sim": {}}'
    conf(project, MINIMAL if in_local else f"CFG = {legacy}\n")
    if in_local:
        (project / "solouvm.local.py").write_text(f"LOCAL = {legacy}\n", encoding="utf-8")
    exc = raises("CFG_INVALID", load_config, project)
    assert "legacy configuration keys: sim, simulator" in exc.message
    assert "overrides" in exc.hint


def test_top_level_config_cannot_read_simulator(project: Path) -> None:
    conf(project, "from solouvm import current_simulator\ncurrent_simulator()\n" + MINIMAL)
    exc = raises("CFG_INVALID", load_config, project)
    assert "move the read into files()/cases()/hooks" in exc.message


def test_provider_precedence_is_recorded(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def probe_b(transport, argv, *, cwd=".", check=False):
        if argv == ["uname", "-sm"]:
            return 0, "Linux x86_64\n"
        assert argv[-1] == transport.workdir
        return 0, f"{transport.workdir}\n"

    def probe_b_capture(transport, argv, *, cwd=".", check=False):
        rc, out = probe_b(transport, argv, cwd=cwd, check=check)
        return rc, out, ""

    monkeypatch.setattr("solouvm.providers.transport_ssh.SshTransport.exec_output", probe_b)
    monkeypatch.setattr(
        "solouvm.providers.transport_ssh.SshTransport.exec_capture", probe_b_capture
    )
    monkeypatch.setattr("solouvm.providers.transport_ssh.SshTransport.exists", lambda *_: False)
    providers = {
        name: {"transport": {"kind": "ssh", "host": f"{name}-host", "workdir": "/tmp/work"}}
        for name in ("project", "entry", "local_override", "command")
    }
    config = {
        "top": "tb",
        "provider": "project",
        "providers": providers,
        "simulators": [{"name": "legacy_tool", "builtin": "fake", "provider": "entry"}],
    }
    conf(project, f"CFG = {config!r}\n")
    write(project / "filelist.py", 'FILES = {"top": ["tb.sv"]}\n')
    write(project / "tb.sv", "module tb; endmodule\n")
    write(
        project / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke", seeds=[1])]\n'
    )
    for provider in ("entry", "local_override", "command"):
        if provider == "local_override":
            write(
                project / "solouvm.local.py",
                'LOCAL = {"simulators": [{"name": "legacy_tool", "provider": "local_override"}]}\n',
            )
        monkeypatch.setenv("SOLOUVM_RUN_ID", provider)
        argv = ["-c", str(project), "gen"]
        if provider == "command":
            argv.extend(["--provider", provider])
        assert main(argv) == 0
        records = project / ".solouvm" / "runs" / provider
        env = json.loads((records / "env.json").read_text())
        assert env["provider"]["name"] == provider
        assert env["b_host"] == f"{provider}-host"
        launch = project / ".solouvm" / "gen" / "bin" / "launch.sh"
        assert f"# transport-host: {provider}-host" in launch.read_text()


def test_config_raises(project: Path) -> None:
    conf(project, 'x = 1\nraise RuntimeError("boom")\n')
    err = raises("CFG_LOAD_FAILED", load_config, project)
    assert "boom" in err.message
    assert err.line == 2


def test_config_syntax_error(project: Path) -> None:
    conf(project, "CFG = {\n")
    raises("CFG_LOAD_FAILED", load_config, project)


def test_config_without_cfg(project: Path) -> None:
    conf(project, "X = 1\n")
    err = raises("CFG_LOAD_FAILED", load_config, project)
    assert "must define CFG" in err.message


def test_cfg_not_a_dict(project: Path) -> None:
    conf(project, "CFG = [1]\n")
    raises("CFG_INVALID", load_config, project)


def test_shadowing_solouvm_py(project: Path) -> None:
    write(project / "solouvm.py", "")
    err = raises("CFG_INVALID", load_config, project)
    assert "shadow" in err.message


def test_config_can_import_project_module(project: Path) -> None:
    write(project / "proj_settings_t10.py", 'TOP = "imported_top"\n')
    conf(
        project,
        'from proj_settings_t10 import TOP\nCFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": TOP}\n',  # noqa: E501  # fixture config literal
    )
    assert load_config(project).top == "imported_top"


# ---------------------------------------------------------------- 合并与来源


def test_local_overrides_cfg(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regress": {"jobs": 16}, "defines": ["A"]}\n',  # noqa: E501  # fixture config literal
    )
    write(project / "solouvm.local.py", 'LOCAL = {"regress": {"jobs": 32}, "defines": ["B"]}\n')
    cfg = load_config(project)
    assert cfg.regress.jobs == 32
    assert cfg.defines == ["B"]
    assert cfg.regress.retry == 0
    assert cfg.sources["regress.jobs"] == "local"
    assert cfg.sources["defines"] == "local"


def test_user_local_precedence(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOLOUVM_USER", raising=False)
    monkeypatch.setattr(getpass, "getuser", lambda: "dev.one-2_team")
    conf(project, MINIMAL + 'CFG["regress"] = {"jobs": 4}\n')
    write(project / "solouvm.local.dev.one-2_team.py", 'LOCAL = {"regress": {"jobs": 16}}\n')

    cfg = load_config(project)
    assert cfg.regress.jobs == 16
    assert cfg.sources["regress.jobs"] == "local.dev.one-2_team"

    write(project / "solouvm.local.py", 'LOCAL = {"regress": {"jobs": 32}}\n')
    cfg = load_config(project)
    assert cfg.regress.jobs == 32
    assert cfg.sources["regress.jobs"] == "local"

    cfg = load_config(project, cli={"regress": {"jobs": 8}})
    assert cfg.regress.jobs == 8
    assert cfg.sources["regress.jobs"] == "cli"


@pytest.mark.parametrize(
    ("override", "expected_top", "source"),
    [
        ("alice", "alice_top", "local.alice"),
        ("", "tb_top", "conf"),
        ("../evil", "tb_top", "conf"),
        ("a..lice", "tb_top", "conf"),
        (r"team\alice", "tb_top", "conf"),
        ("alice\n", "tb_top", "conf"),
        ("missing", "tb_top", "conf"),
        ("directory", "tb_top", "conf"),
    ],
)
def test_user_local_override(
    project: Path, monkeypatch: pytest.MonkeyPatch, override: str, expected_top: str, source: str
) -> None:
    def unexpected_getuser() -> str:
        pytest.fail("SOLOUVM_USER should bypass getpass.getuser()")

    monkeypatch.setattr(getpass, "getuser", unexpected_getuser)
    monkeypatch.setenv("SOLOUVM_USER", override)
    write(project / "solouvm.local.alice.py", 'LOCAL = {"top": "alice_top"}\n')
    (project / "solouvm.local.directory.py").mkdir()
    if override not in {"alice", "", "missing", "directory"}:
        write(project / f"solouvm.local.{override}.py", 'LOCAL = {"top": "invalid_top"}\n')

    cfg = load_config(project)
    assert cfg.top == expected_top
    assert cfg.sources["top"] == source


@pytest.mark.parametrize("lookup_error", [OSError, KeyError])
def test_user_local_skips_unavailable_username(
    project: Path, monkeypatch: pytest.MonkeyPatch, lookup_error: type[Exception]
) -> None:
    def unavailable_user() -> str:
        raise lookup_error("no username")

    monkeypatch.delenv("SOLOUVM_USER", raising=False)
    monkeypatch.setattr(getpass, "getuser", unavailable_user)
    assert load_config(project).sources["top"] == "conf"


def test_user_local_merges_named_entries(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLOUVM_USER", "alice")
    conf(
        project,
        MINIMAL
        + """
CFG["providers"] = {"farm": {"transport": {"kind": "ssh", "host": "base", "workdir": "/work"}}}
CFG["simulators"] = [{"name": "fake", "builtin": "fake", "top": "sim_top"}]
CFG["default_simulator"] = "fake"
CFG["pkgs"] = {"rtl": {"path": "rtl", "kind": "rtl"}}
CFG["use"] = [use("rtl")]
""",
    )
    write(
        project / "solouvm.local.alice.py",
        """
        LOCAL = {
            "providers": {"farm": {"transport": {"host": "alice"}, "setup": "site_setup"}},
            "simulators": [{"name": "fake", "provider": "farm"},
                           {"name": "extra", "builtin": "fake"}],
            "pkgs": {"rtl": {"path": "alice/rtl"}, "tb": {"path": "tb", "kind": "tb"}},
        }
    """,
    )
    write(
        project / "solouvm.local.py",
        """
        LOCAL = {
            "providers": {"farm": {"transport": {"host": "private"}}},
            "simulators": [{"name": "fake", "setup": "private_setup"}],
            "pkgs": {"tb": {"path": "private/tb"}},
        }
    """,
    )

    cfg = load_config(project, materialize=False)
    farm = cfg.providers["farm"]
    assert (farm.transport.kind, farm.transport.host, farm.transport.workdir) == (
        "ssh",
        "private",
        "/work",
    )
    assert farm.setup == "site_setup"
    assert list(cfg.simulators) == ["fake", "extra"]
    assert cfg.simulators["fake"].provider == "farm"
    assert cfg.simulators["fake"].setup == "private_setup"
    assert cfg.for_simulator("fake").top == "sim_top"
    assert cfg.pkgs["rtl"].root == (project / "alice/rtl").resolve()
    assert cfg.pkgs["rtl"].kind == "rtl"
    assert cfg.pkgs["tb"].root == (project / "private/tb").resolve()
    assert cfg.pkgs["tb"].kind == "tb"


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        ("LOCAL = {\n", "CFG_LOAD_FAILED", "SyntaxError"),
        ("VALUE = {}\n", "CFG_LOAD_FAILED", "must define LOCAL"),
        ('LOCAL = {"unknown_option": 1}\n', "CFG_UNKNOWN_KEY", "unknown_option"),
    ],
)
def test_user_local_errors_point_at_user_file(
    project: Path, monkeypatch: pytest.MonkeyPatch, body: str, code: str, message: str
) -> None:
    monkeypatch.setenv("SOLOUVM_USER", "alice")
    path = write(project / "solouvm.local.alice.py", body)
    error = raises(code, load_config, project)
    assert error.file == str(path)
    assert message in error.message


def test_config_command_shows_user_local_source(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SOLOUVM_USER", "alice")
    write(project / "solouvm.local.alice.py", 'LOCAL = {"regress": {"jobs": 16}}\n')
    assert main(["-c", str(project), "config", "regress.jobs"]) == 0
    assert capsys.readouterr().out.strip() == "regress.jobs  [local.alice]  16"


def test_local_errors_point_at_local_file(project: Path) -> None:
    write(project / "solouvm.local.py", 'LOCAL = {"regress": {"jobs": "x"}}\n')
    err = raises("CFG_INVALID", load_config, project)
    assert err.file == str(project / "solouvm.local.py")


def test_local_without_local_var(project: Path) -> None:
    write(project / "solouvm.local.py", "X = 1\n")
    err = raises("CFG_LOAD_FAILED", load_config, project)
    assert "must define LOCAL" in err.message


def test_local_merges_provider_fields(project: Path) -> None:
    conf(
        project,
        """
        CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "providers": {"farm": {
            "transport": {"kind": "ssh", "host": "a", "workdir": "/w"},
            "launcher": {"kind": "lsf", "queue": "normal"},
            "setup": "module load vcs"}}}
        """,  # noqa: E501  # fixture config literal
    )
    write(
        project / "solouvm.local.py",
        """
        LOCAL = {"provider": "farm",
                 "providers": {"farm": {"transport": {"host": "simbox"},
                                        "sync": {"kind": "rsync"}}}}
        """,
    )
    cfg = load_config(project)
    farm = cfg.providers["farm"]
    assert cfg.provider == "farm"
    assert farm.transport.host == "simbox"
    assert farm.transport.kind == "ssh"
    assert farm.transport.workdir == "/w"
    assert farm.launcher.queue == "normal"
    assert farm.sync.kind == "rsync"
    assert farm.setup == "module load vcs"


def test_cli_overrides_local(project: Path) -> None:
    write(project / "solouvm.local.py", 'LOCAL = {"regress": {"jobs": 32}}\n')
    cfg = load_config(project, cli={"regress": {"jobs": 8}})
    assert cfg.regress.jobs == 8
    assert cfg.sources["regress.jobs"] == "cli"
    assert cfg.sources["top"] == "conf"
    assert cfg.sources["run.timeout"] == "default"


def test_cli_values_are_validated(project: Path) -> None:
    err = raises("CFG_UNKNOWN_KEY", load_config, project, cli={"provder": "x"})
    assert "provider" in err.message
    assert err.file is None


def test_deep_merge_semantics() -> None:
    base = {"a": {"x": 1, "y": [1, 2]}, "l": ["A"], "s": 1}
    over = {"a": {"y": [3]}, "l": ["B"], "n": {"k": 1}}
    out = deep_merge(base, over)
    assert out == {"a": {"x": 1, "y": [3]}, "l": ["B"], "s": 1, "n": {"k": 1}}
    assert base == {"a": {"x": 1, "y": [1, 2]}, "l": ["A"], "s": 1}
    out["a"]["x"] = 9
    out["n"]["k"] = 9
    assert base["a"]["x"] == 1
    assert over["n"]["k"] == 1


def test_deep_merge_does_not_share_lists() -> None:
    base = {"l": [1]}
    out = deep_merge(base, {})
    out["l"].append(2)
    assert base["l"] == [1]


# ---------------------------------------------------------------- 环境变量


def test_expand_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/me")
    monkeypatch.delenv("NOPE", raising=False)
    monkeypatch.setenv("EMPTY", "")
    assert expand_env("${HOME}/x") == "/home/me/x"
    assert expand_env("$HOME/x") == "/home/me/x"
    assert expand_env("${NOPE:-fallback}") == "fallback"
    assert expand_env("${EMPTY:-fallback}") == "fallback"
    assert expand_env("${HOME:-fallback}") == "/home/me"
    assert expand_env("${EMPTY}") == ""
    assert expand_env("no vars") == "no vars"
    err = raises("CFG_INVALID", expand_env, "${NOPE}")
    assert "NOPE" in err.message


@pytest.mark.parametrize(
    ("body", "field", "name"),
    [
        (
            'CFG["builds"] = {"default": {"compile_opts": ["{job_dir}"]}}',
            "builds.default.compile_opts[0]",
            "job_dir",
        ),
        (
            'CFG["simulators"][0]["builds"] = {"debug": {"run_opts": ["-f", "{fiel}"]}}',
            "builds.debug.run_opts[1]",
            "fiel",
        ),
        ('CFG["run"] = {"opts": ["{roto}"]}', "run.opts[0]", "roto"),
    ],
)
def test_load_rejects_bad_option_placeholders(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    field: str,
    name: str,
) -> None:
    config_file = conf(project, f"{MINIMAL}{body}\n")
    error = raises("CFG_INVALID", load_config, project, materialize=False)
    assert error.file == str(config_file)
    assert "(fake)" in error.message
    assert field in error.message
    assert error.hint == f"use '{{{{{name}}}}}' for a literal brace"
    assert main(["--json", "-c", str(project), "validate"]) == 2
    (issue,) = json.loads(capsys.readouterr().out)["data"]["issues"]
    assert issue["code"] == "CFG_INVALID"
    assert issue["hint"] == error.hint


def test_option_placeholders_coexist_with_package_commit(project: Path) -> None:
    conf(
        project,
        MINIMAL
        + """
CFG["pkgs"] = {"vip": {"git": "example/vip"}}
CFG["use"] = [use("vip")]
CFG["run"] = {"opts": ["+REV={pkg_commit:vip},+P={root}", "{{pkg_commit:literal}}"]}
""",
    )
    cfg = load_config(project, materialize=False).for_simulator("fake")
    assert cfg.run.opts == ["+REV=absent,+P={root}", "{{pkg_commit:literal}}"]


@pytest.mark.parametrize(
    ("body", "name"),
    [
        ('CFG["run"] = {"opts": ["{abs:seed}"]}', "seed"),
        ('CFG["run"] = {"opts": ["{abs:unknown}"]}', "unknown"),
        ('CFG["builds"] = {"default": {"compile_opts": ["{abs:job_dir}"]}}', "job_dir"),
        ('CFG["simulators"][0]["overrides"] = {"build": "vcs {abs:job_dir}"}', "job_dir"),
        ('CFG["simulators"][0]["overrides"] = {"run": "sim {abs:top}"}', "top"),
    ],
)
def test_load_rejects_bad_absolute_placeholders(project: Path, body: str, name: str) -> None:
    conf(project, f"{MINIMAL}{body}\n")
    error = raises("CFG_INVALID", load_config, project, materialize=False)
    assert f"{{abs:{name}}}" in error.message
    assert "{abs:root}" in error.hint
    assert f"{{abs:{name}}}" not in error.hint


def test_b_side_fields_not_expanded(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROJ_DATA", "/a/data")
    conf(
        project,
        """
        CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t",
               "incdirs": ["${PROJ_DATA}/inc"], "defines": ["D=${PROJ_DATA}"],
               "builds": {"default": {"compile_opts": ["-f ${PROJ_DATA}/x.f"]}},
               "run": {"env": {"P": "${PROJ_DATA}/x"}, "opts": ["+d=${PROJ_DATA}"]},
               "job": {"pre": "cd ${PROJ_DATA}"},
               "providers": {"farm": {"setup": "source ${PROJ_DATA}/env.sh"}}}
        """,
    )
    cfg = load_config(project)
    assert cfg.run.env == {"P": "${PROJ_DATA}/x"}
    assert cfg.run.opts == ["+d=${PROJ_DATA}"]
    assert cfg.incdirs == ["${PROJ_DATA}/inc"]
    assert cfg.defines == ["D=${PROJ_DATA}"]
    assert cfg.builds["default"].compile_opts == ["-f ${PROJ_DATA}/x.f"]
    assert cfg.job.pre == "cd ${PROJ_DATA}"
    assert cfg.providers["farm"].setup == "source ${PROJ_DATA}/env.sh"


def test_a_side_fields_expanded(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIMHOST", "box1")
    monkeypatch.delenv("NOPE", raising=False)
    conf(
        project,
        """
        CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t",
               "providers": {"farm": {"transport": {"kind": "ssh", "host": "${SIMHOST}",
                                                    "workdir": "${NOPE:-/work}",
                                                    "ssh_opts": ["-p", "${SIMPORT:-22}"]}}},
               "system_doc": ["${NOPE:-docs}/system.md"],
               "triage": {"debug_dir": "${NOPE:-exports}/debug"},
               "doc": {"out": "${SIMHOST}/cases"}}
        """,
    )
    cfg = load_config(project)
    transport = cfg.providers["farm"].transport
    assert transport.host == "box1"
    assert transport.workdir == "/work"
    assert transport.ssh_opts == ["-p", "22"]
    assert cfg.system_doc == ["docs/system.md"]
    assert cfg.triage.debug_dir == "exports/debug"
    assert cfg.doc.out == "box1/cases"


def test_a_side_unset_var_errors(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOPE", raising=False)
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", '
        '"providers": {"farm": {"transport": {"kind": "ssh", "host": "${NOPE}"}}}}\n',
    )
    err = raises("CFG_INVALID", load_config, project)
    assert "NOPE" in err.message
    assert "providers.farm.transport.host" in err.message


def test_hooks_pre_build_trust_no_output_defaults_and_validation(project: Path) -> None:
    assert DEFAULTS["hooks"] == {"pre_build": {"trust_no_output": False}}
    cfg = load_config(project)
    assert cfg.hooks.pre_build.trust_no_output is False
    assert cfg.sources["hooks.pre_build.trust_no_output"] == "default"

    conf(project, MINIMAL + 'CFG["hooks"] = {"pre_build": {"trust_no_output": True}}\n')
    cfg = load_config(project)
    assert cfg.hooks.pre_build.trust_no_output is True
    assert cfg.sources["hooks.pre_build.trust_no_output"] == "conf"

    write(
        project / "solouvm.local.py",
        'LOCAL = {"hooks": {"pre_build": {"trust_no_output": False}}}\n',
    )
    cfg = load_config(project)
    assert cfg.hooks.pre_build.trust_no_output is False
    assert cfg.sources["hooks.pre_build.trust_no_output"] == "local"
    (project / "solouvm.local.py").unlink()

    for bad in (0, 1, "true", None):
        conf(project, MINIMAL + f'CFG["hooks"] = {{"pre_build": {{"trust_no_output": {bad!r}}}}}\n')
        err = raises("CFG_INVALID", load_config, project)
        assert "hooks.pre_build.trust_no_output" in err.message

    conf(project, MINIMAL + 'CFG["hooks"] = {"post_build": {}}\n')
    raises("CFG_UNKNOWN_KEY", load_config, project)

    conf(project, MINIMAL + 'CFG["hooks"] = {"pre_build": {"extra": True}}\n')
    raises("CFG_UNKNOWN_KEY", load_config, project)
