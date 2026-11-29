"""Tests for solouvm.config (task 10)."""

from __future__ import annotations

import json
import shlex
import textwrap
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


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ('CFG["rootdirs"] = []', "rootdirs"),
        ('CFG["rootdirs"] = {"bad-name": "rtl"}', "rootdirs name"),
        ('CFG["rootdirs"] = {"rtl": {"priority": 1}}', "rootdirs.rtl.path"),
        ('CFG["rootdirs"] = {"rtl": {"path": "rtl", "priority": True}}', "rootdirs.rtl.priority"),
        ('CFG["rootdirs"] = {"rtl": "$RTL"}', "literal directory path"),
        ('CFG["rootdirs"] = {"rtl": "../rtl"}', "outside project root"),
        ('CFG["rootdirs"] = {"rtl": "rtl"}; CFG["filelist_dirs"] = ["rtl"]', "mutually exclusive"),
        ('CFG["rootdirs"] = {"rtl": "rtl"}; CFG["packages"] = {"rtl": {"path": "pkg"}}', "conflicts"),
    ],
)
def test_rootdirs_invalid_config(project: Path, extra: str, message: str) -> None:
    conf(project, MINIMAL + extra + "\n")
    error = raises("CFG_INVALID", load_config, project)
    assert message in error.message


def test_rootdirs_absolute_and_symlink_paths(project: Path, tmp_path: Path) -> None:
    assert load_config(project).rootdirs == {}
    inside = project / "rtl"
    conf(project, MINIMAL + f'CFG["rootdirs"] = {{"rtl": {str(inside)!r}}}\n')
    assert load_config(project).rootdirs["rtl"].path == str(inside)
    outside = tmp_path / "external"
    outside.mkdir()
    inside.symlink_to(outside, target_is_directory=True)
    error = raises("CFG_INVALID", load_config, project)
    assert "outside project root" in error.message
    assert "inside the project" in error.hint


def test_rootdirs_local_merges_shorthand_and_mapping_by_name(project: Path) -> None:
    conf(
        project,
        MINIMAL + 'CFG["rootdirs"] = {"rtl": "rtl", "dv": {"path": "dv", "priority": 20}}\n',
    )
    write(
        project / "solouvm.local.py",
        'LOCAL = {"rootdirs": {"dv": "local/dv", "rtl": {"priority": 5}, "extras": "extras"}}\n',
    )
    config = load_config(project)
    assert list(config.rootdirs) == ["rtl", "dv", "extras"]
    assert [(item.path, item.priority) for item in config.rootdirs.values()] == [
        ("rtl", 5), ("local/dv", 20), ("extras", None),
    ]
    assert config.sources["rootdirs.rtl.path"] == "conf"
    assert config.sources["rootdirs.rtl.priority"] == "local"
    assert config.sources["rootdirs.dv.path"] == "local"
    assert config.sources["rootdirs.dv.priority"] == "conf"


# ---------------------------------------------------------------- 查找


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
    assert DEFAULTS["builds"] == {"default": {}}
    assert DEFAULTS["simulators"] == []
    assert DEFAULTS["default_simulator"] is None
    assert DEFAULTS["top"] is None
    assert DEFAULTS["filelist_dirs"] == []


def test_configs_do_not_share_lists(project: Path) -> None:
    a = load_config(project)
    a.incdirs.append("x")
    a.regress.retry_on.append("timeout")
    b = load_config(project)
    assert b.incdirs == []
    assert b.regress.retry_on == ["error"]
    assert DEFAULTS["incdirs"] == []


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
            "system_doc": ["doc/verif/system.md"],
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
    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regres": {}}\n')
    err = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert "regres" in err.message
    assert "regress" in err.message.replace("'regres'", "")
    assert err.file == str(project / "solouvm.conf.py")


def test_unknown_nested_key_suggests(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regress": {"jobz": 3}}\n')
    err = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert "regress.jobz" in err.message
    assert "regress.jobs" in err.message


def test_unknown_key_in_named_build(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "builds": {"g": {"defnes": []}}}\n')
    err = raises("CFG_UNKNOWN_KEY", load_config, project)
    assert "builds.g.defnes" in err.message
    assert "defines" in err.message


def test_unknown_sim_key(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake", '
                  '"overrides": {"buld": "x"}}], "top": "t"}\n')
    err = raises("CFG_INVALID", load_config, project)
    assert "(fake).overrides.buld" in err.message
    assert "build" in err.message


def test_wrong_type_names_key_path(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regress": {"jobs": "16"}}\n')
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
    conf(project, f'CFG = {{"simulators": [{{"name": "fake", "builtin": "fake"}}], "top": "t", {body}}}\n')
    raises("CFG_INVALID", load_config, project)


def test_custom_simulator_needs_full_sim(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "mysim"}], "top": "t"}\n')
    raises("CFG_INVALID", load_config, project)


def test_sim_commands_may_be_lists(project: Path) -> None:
    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake", '
                  '"overrides": {"run": ["{simv}", "-l"]}}], "top": "t"}\n')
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
        ([{"name": "alias", "builtin": "fake", "overrides": {"provider": "local"}}], None, "(alias).overrides.provider"),
        ([{"name": "custom"}], None, "build, run, simv, seed, wave, compile_only"),
        ([{"name": "alias", "builtin": "fake", "overrides": {"error_regex": ["("]}}], None, "error_regex"),
        ([{"name": "alias", "builtin": "fake", "overrides": {"build": "echo {unknown}"}}], None, "{unknown}"),
        ([{"name": "alias", "builtin": "fake", "setup": 42}], None, "(alias).setup"),
        ([], None, "simulators"),
        ([{"name": "first", "builtin": "fake"}, {"name": "second", "builtin": "fake"}], None, "default_simulator"),
        ([{"name": "first", "builtin": "fake"}], "missing", "default_simulator 'missing'"),
        ([{"name": "alias", "builtin": "fake", "provider": "missing"}], None, "(alias).provider"),
    ],
)
def test_simulator_entry_validation(project: Path, entries, default, error: str) -> None:
    cfg = {"simulators": entries, "top": "t", "default_simulator": default}
    conf(project, f"CFG = {cfg!r}\n")
    assert error in raises("CFG_INVALID", load_config, project).message


def test_simulator_local_merge_and_default(project: Path) -> None:
    conf(project, 'CFG = {"top": "t", "default_simulator": "vcs", "simulators": '
                  '[{"name": "vcs", "builtin": "xrun", "overrides": {"simv": "site.out", "wave": ""}}]}\n')
    (project / "solouvm.local.py").write_text(
        'LOCAL = {"default_simulator": "second", "simulators": '
        '[{"name": "vcs", "overrides": {"wave": "-wave"}, "provider": "local"}, '
        '{"name": "second", "builtin": "fake"}]}\n', encoding="utf-8",
    )
    config = load_config(project)
    assert config.default_simulator == "second"
    assert config.simulators["vcs"].backend.family == "xrun"
    assert config.simulators["vcs"].backend.simv == "site.out"
    assert config.simulators["vcs"].backend.wave == "-wave"
    assert config.simulators["vcs"].provider == "local"


def test_simulator_settings_merge_from_baseline(project: Path) -> None:
    conf(project, """
        from solouvm import Waiver

        CFG = {
            "top": "base_top", "default_simulator": "plain",
            "defines": ["COMMON"], "incdirs": ["common"],
            "packages": {"vip": {"git": "example/vip", "ref": "stable"}, "util": "example/util"},
            "builds": {"default": {"compile_opts": ["-base"]}},
            "run": {"opts": ["+base"], "env": {"SHARED": "base", "KEEP": "yes"}},
            "checks": {"max_uvm_warning": 2, "waivers": [Waiver(id="BASE", reason="base")]},
            "simulators": [
                {"name": "plain", "builtin": "fake"},
                {
                    "name": "custom", "builtin": "fake", "packages": ["vip", "util"],
                    "top": "other_top", "defines": ["COMMON", "OTHER"],
                    "incdirs": ["common", "other"],
                    "builds": {"default": {"timeout": "30m"}, "extra": {"timeout": 80}},
                    "run": {"opts": ["+other"], "env": {"SHARED": "other"}},
                    "checks": {"max_uvm_warning": None, "waivers": [Waiver(id="SIM", reason="sim")]},
                },
            ],
        }
    """)
    write(project / "solouvm.local.py", """
        LOCAL = {"simulators": [{"name": "custom", "packages": {"vip": {"path": "./vip"}}}]}
    """)
    plain = load_config(project)
    custom = plain.for_simulator("custom")
    assert custom.active_simulator == "custom"
    assert list(custom.packages) == ["vip", "util"]
    assert custom.packages["vip"].path == "./vip"
    assert custom.packages["vip"].git is None
    assert custom.packages["vip"].ref is None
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
        ({"packages": []}, ".packages"),
        ({"packages": {}}, ".packages"),
        ({"packages": ["unknown"]}, "unknown global package 'unknown'"),
        ({"packages": {"vip": {"ref": "different"}}}, "git url/ref/subdir conflicts"),
        ({"top": ""}, ".top"),
        ({"builds": {"default": {"timeout": []}}}, ".builds.default.timeout"),
        ({"checks": {"max_uvm_warning": "2"}}, ".checks.max_uvm_warning"),
        ({"defines": ["REV={pkg_commit:unknown}"]}, "unknown package 'unknown' in pkg_commit"),
    ],
)
def test_simulator_settings_reject_invalid_overrides(project: Path, overrides: dict, message: str) -> None:
    cfg = {
        "top": "tb_top", "default_simulator": "plain",
        "packages": {"vip": {"git": "example/vip", "ref": "stable"}},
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
    providers = {
        name: {"transport": {"kind": "ssh", "host": f"{name}-host", "workdir": "/tmp/work"}}
        for name in ("project", "entry", "local_override", "command")
    }
    config = {
        "top": "tb", "provider": "project", "providers": providers,
        "simulators": [{"name": "legacy_tool", "builtin": "fake", "provider": "entry"}],
    }
    conf(project, f"CFG = {config!r}\n")
    write(project / "filelist.py", 'FILES = {"top": ["tb.sv"]}\n')
    write(project / "tb.sv", "module tb; endmodule\n")
    write(project / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke", seeds=[1])]\n')
    for provider in ("entry", "local_override", "command"):
        if provider == "local_override":
            write(project / "solouvm.local.py", 'LOCAL = {"simulators": '
                  '[{"name": "legacy_tool", "provider": "local_override"}]}\n')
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
    conf(project, 'from proj_settings_t10 import TOP\nCFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": TOP}\n')
    assert load_config(project).top == "imported_top"


# ---------------------------------------------------------------- 合并与来源


def test_local_overrides_cfg(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "regress": {"jobs": 16}, "defines": ["A"]}\n',
    )
    write(project / "solouvm.local.py", 'LOCAL = {"regress": {"jobs": 32}, "defines": ["B"]}\n')
    cfg = load_config(project)
    assert cfg.regress.jobs == 32
    assert cfg.defines == ["B"]
    assert cfg.regress.retry == 0
    assert cfg.sources["regress.jobs"] == "local"
    assert cfg.sources["defines"] == "local"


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
        """,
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
               "system_doc": ["${NOPE:-doc}/system.md"],
               "triage": {"debug_dir": "${NOPE:-docs}/debug"},
               "doc": {"out": "${SIMHOST}/cases"}}
        """,
    )
    cfg = load_config(project)
    transport = cfg.providers["farm"].transport
    assert transport.host == "box1"
    assert transport.workdir == "/work"
    assert transport.ssh_opts == ["-p", "22"]
    assert cfg.system_doc == ["doc/system.md"]
    assert cfg.triage.debug_dir == "docs/debug"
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


def test_filelist_dirs_normalizes_relative_and_rejects_absolute(project: Path) -> None:
    conf(
        project,
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "filelist_dirs": ["./", "../rtl/", "extra/fl"]}\n',
    )
    cfg = load_config(project)
    assert cfg.filelist_dirs == [".", "../rtl", "extra/fl"]

    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "filelist_dirs": ["/abs/rtl"]}\n')
    err = raises("CFG_INVALID", load_config, project)
    assert "filelist_dirs" in err.message
    assert "relative" in err.message

    conf(project, 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "t", "filelist_dirs": [""]}\n')
    raises("CFG_INVALID", load_config, project)
