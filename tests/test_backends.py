"""Tests for solouvm.backends (task 6)."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from solouvm.backends import BACKENDS, REQUIRED_FIELDS, Backend, fake_sim_source, get_backend
from solouvm.cli import main
from solouvm.collect import collect_cases, collect_files, load_filelist
from solouvm.config import load_config
from solouvm.errors import ConfigError
from solouvm.history import case_durations, job_flaky_in_history
from solouvm.paths import build_path
from solouvm.pipeline import gen, run_regression
from solouvm.plan import build_plan
from solouvm.providers import get_provider

FAKE_SIM = Path(__file__).resolve().parent.parent / "solouvm" / "backends" / "fake_sim.sh"
SUMMARY_RE = re.compile(r"^\s*UVM_(INFO|WARNING|ERROR|FATAL)\s*:\s*(\d+)\s*$")

CUSTOM = {
    "build": "qverilog -f {filelist} -top {top}",
    "run": "vsim -c {top}",
    "simv": "work",
    "seed": "-sv_seed {seed}",
    "wave": "-do wave.do",
}


# ---------- registry / get_backend ----------


def test_registry_keys():
    assert set(BACKENDS) == {"vcs", "xrun", "questa", "xezim", "verilator", "fake"}
    for name, backend in BACKENDS.items():
        assert backend.name == name


def test_vcs_error_regex():
    assert r"^Error-\[" in get_backend("vcs").error_regex


def test_builtin_without_overrides_is_builtin():
    assert get_backend("xrun") is BACKENDS["xrun"]
    assert get_backend("fake", {}) is BACKENDS["fake"]


def test_backend_is_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        BACKENDS["vcs"].simv = "x"  # type: ignore[misc]


def test_override_returns_new_object():
    b = get_backend("vcs", {"simv": "simv_debug"})
    assert b.simv == "simv_debug"
    assert b.name == "vcs"
    assert BACKENDS["vcs"].simv == "simv"
    assert b.build == get_backend("vcs").build


def test_unknown_key():
    with pytest.raises(ConfigError) as exc:
        get_backend("vcs", {"bogus": 1})
    assert exc.value.code == "CFG_INVALID"
    assert "bogus" in str(exc.value)


def test_name_is_not_overridable():
    with pytest.raises(ConfigError) as exc:
        get_backend("vcs", {"name": "other"})
    assert exc.value.code == "CFG_INVALID"


def test_unknown_backend_lists_missing():
    with pytest.raises(ConfigError) as exc:
        get_backend("custom_sim")
    assert exc.value.code == "CFG_INVALID"
    msg = str(exc.value)
    assert "custom_sim" in msg
    for key in REQUIRED_FIELDS:
        assert key in msg


def test_unknown_backend_partial_lists_only_missing():
    partial = {k: v for k, v in CUSTOM.items() if k not in ("seed", "wave")}
    with pytest.raises(ConfigError) as exc:
        get_backend("custom_sim", partial)
    msg = str(exc.value)
    assert "seed" in msg and "wave" in msg


def test_custom_backend():
    b = get_backend("custom_sim", CUSTOM)
    assert isinstance(b, Backend)
    assert b.name == "custom_sim"
    assert b.run == "vsim -c {top}"
    assert b.cov_build == "" and b.cov_run == ""
    assert b.error_regex == () and b.license_regex == ()
    assert b.time_regex is None and b.version is None
    assert "custom_sim" not in BACKENDS


def test_custom_backend_with_optional_fields():
    b = get_backend(
        "custom_sim",
        {**CUSTOM, "error_regex": [r"^\*\* Error"], "version": "vsim -version"},
    )
    assert b.error_regex == (r"^\*\* Error",)
    assert b.version == "vsim -version"


def test_regex_list_converted_to_tuple():
    b = get_backend("fake", {"error_regex": ["^X"]})
    assert b.error_regex == ("^X",)
    assert BACKENDS["fake"].error_regex == (r"^FAKE-ERROR:",)
    b = get_backend("fake", {"license_regex": ["lic", "LIC"]})
    assert b.license_regex == ("lic", "LIC")


@pytest.mark.parametrize("value", ["^X", [1], ["^X", None], 3, None])
def test_error_regex_must_be_list_of_str(value):
    with pytest.raises(ConfigError) as exc:
        get_backend("fake", {"error_regex": value})
    assert exc.value.code == "CFG_INVALID"


def test_invalid_regex_rejected():
    with pytest.raises(ConfigError) as exc:
        get_backend("fake", {"error_regex": ["(unclosed"]})
    assert exc.value.code == "CFG_INVALID"
    with pytest.raises(ConfigError):
        get_backend("fake", {"time_regex": "[bad"})


def test_regex_repetition_overflow_rejected():
    with pytest.raises(ConfigError) as exc:
        get_backend("fake", {"error_regex": ["a{4294967296}"]})
    assert exc.value.code == "CFG_INVALID"
    with pytest.raises(ConfigError):
        get_backend("fake", {"time_regex": "a{4294967296}"})


def test_command_field_type_checked():
    with pytest.raises(ConfigError) as exc:
        get_backend("vcs", {"simv": 3})
    assert exc.value.code == "CFG_INVALID"


def test_command_must_be_string():
    with pytest.raises(ConfigError):
        get_backend("vcs", {"run": ["{simv}", "+arg"]})


def test_optional_fields_accept_none():
    b = get_backend("vcs", {"time_regex": None, "version": None})
    assert b.time_regex is None and b.version is None


def test_builtin_regexes_compile():
    for backend in BACKENDS.values():
        for pattern in (*backend.error_regex, *backend.license_regex):
            re.compile(pattern)
        if backend.time_regex:
            re.compile(backend.time_regex)


def test_builtin_values():
    vcs, xrun, xezim, fake = BACKENDS["vcs"], BACKENDS["xrun"], BACKENDS["xezim"], BACKENDS["fake"]
    assert vcs.seed == "+ntb_random_seed={seed}"
    assert vcs.ntb_opts == "-ntb_opts uvm-1.2"
    assert "{ntb_opts}" in vcs.build
    assert all(backend.ntb_opts == "" for name, backend in BACKENDS.items() if name != "vcs")
    assert xrun.seed == "-svseed {seed}"
    assert "-uvm" in xrun.build
    assert xezim.build == "xezim --compile -uvm -s {top} -f {filelist}"
    assert xezim.run == "cd {build_dir} && xezim -uvm -s {top} -f filelist.f"
    assert xezim.seed == ""
    assert xezim.wave == "--fst wave.fst"
    assert xezim.cov_build == "--code-coverage"
    assert xezim.cov_run == "--code-coverage"
    assert xezim.version == "xezim -V"
    assert fake.build == "bash {root}/.solouvm/gen/bin/fake_sim.sh"
    assert fake.version.endswith("+SOLOUVM_FAKE_MODE=version")
    assert "--Mdir {build_dir}" in BACKENDS["verilator"].build
    assert re.search(xrun.time_regex, "Simulation complete via $finish(1) at time 52340 NS + 0")
    assert re.search(vcs.time_regex, "$finish called from file x.sv, line 3 at time 1200")
    assert re.search(xezim.time_regex, "$finish called at time 50000ns")
    with pytest.raises(ConfigError) as exc:
        get_backend("iverilog")
    assert exc.value.code == "CFG_INVALID"


def test_fake_sim_source():
    text = fake_sim_source()
    assert "SOLOUVM_FAKE_MODE" in text
    assert text == FAKE_SIM.read_text(encoding="utf-8")


# ---------- fake_sim.sh ----------


def run_fake(mode: str | None, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    args = ["bash", str(FAKE_SIM), "+ntb_random_seed=1"]
    if mode is not None:
        args.append(f"+SOLOUVM_FAKE_MODE={mode}")
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def summary_counts(out: str) -> dict[str, int]:
    _, sep, tail = out.partition("Report counts by severity")
    assert sep
    counts = {}
    for line in tail.splitlines():
        m = SUMMARY_RE.match(line)
        if m:
            counts[m.group(1)] = int(m.group(2))
    return counts


@pytest.mark.parametrize("mode", ["pass", None])
def test_fake_pass(mode):
    r = run_fake(mode)
    assert r.returncode == 0
    assert "Report Summary" in r.stdout
    assert "[TEST_DONE]" in r.stdout and "@ 50000ns" in r.stdout
    counts = summary_counts(r.stdout)
    assert counts["ERROR"] == 0 and counts["FATAL"] == 0 and counts["WARNING"] == 0
    assert re.search(BACKENDS["fake"].time_regex, r.stdout).group(1) == "50000"


def test_fake_uvm_error():
    r = run_fake("uvm_error")
    assert r.returncode == 0
    assert re.search(r"^UVM_ERROR \S+ @ ", r.stdout, re.M)
    counts = summary_counts(r.stdout)
    assert counts["ERROR"] == 1 and counts["FATAL"] == 0


def test_fake_uvm_fatal():
    r = run_fake("uvm_fatal")
    assert r.returncode == 0
    assert re.search(r"^UVM_FATAL \S+ @ ", r.stdout, re.M)
    counts = summary_counts(r.stdout)
    assert counts["FATAL"] == 1 and counts["ERROR"] == 0


def test_fake_no_summary():
    r = run_fake("no_summary")
    assert r.returncode == 0
    assert "UVM_INFO" in r.stdout
    assert "Report Summary" not in r.stdout


def test_fake_rc3():
    r = run_fake("rc3")
    assert r.returncode == 3
    assert "UVM_INFO" in r.stdout


def test_fake_hang():
    with pytest.raises(subprocess.TimeoutExpired):
        run_fake("hang", timeout=2)


def test_fake_segv():
    r = run_fake("segv")
    assert r.returncode == -11


def test_fake_license():
    r = run_fake("license")
    assert r.returncode == 1
    assert "Failed to obtain license" in r.stdout
    assert re.search(BACKENDS["fake"].license_regex[0], r.stdout)


def test_fake_nonuvm_pass():
    r = run_fake("nonuvm_pass")
    assert r.returncode == 0
    assert "SOLOUVM_DONE status=pass" in r.stdout
    # "SOLOUVM_DONE" 本身含子串 UVM_，所以按词首匹配
    assert not re.search(r"\bUVM_", r.stdout)


def test_fake_version():
    r = run_fake("version")
    assert r.returncode == 0
    assert r.stdout.strip() == "FAKE-SIM 1.0"


def test_fake_unknown_mode():
    r = run_fake("bogus")
    assert r.returncode == 2
    assert "FAKE-ERROR:" in r.stdout
    assert re.search(BACKENDS["fake"].error_regex[0], r.stdout, re.M)


@pytest.mark.skipif(shutil.which("verilator") is None, reason="verilator not installed")
def test_verilator_minimal_compile_and_run(tmp_path: Path) -> None:
    proj = tmp_path / "vproj"
    proj.mkdir()
    (proj / "tb_top.sv").write_text(
        "module tb_top;\n"
        "  initial begin\n"
        '    $display("SOLOUVM_DONE status=pass");\n'
        "    $finish;\n"
        "  end\n"
        "endmodule\n",
        encoding="utf-8",
    )
    (proj / "filelist.py").write_text(
        'FILES = {"rtl": ["tb_top.sv"], "tb": [], "top": []}\n',
        encoding="utf-8",
    )
    (proj / "solouvm.conf.py").write_text(
        'CFG = {"project": "vdemo", "simulators": [{"name": "verilator", "builtin": "verilator"}], "top": "tb_top"}\n',  # noqa: E501  # fixture config literal
        encoding="utf-8",
    )
    (proj / "case.py").write_text(
        'from solouvm import Case\nCASES = [Case(name="smoke", expect=[])]\n',
        encoding="utf-8",
    )

    cfg = load_config(proj)
    files = collect_files(cfg.root, load_filelist(cfg.root))
    plan = build_plan(
        cases=collect_cases(cfg),
        config=cfg,
        selection={"seeds": "1"},
        run_id="r-verilator",
    )
    results, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=get_provider(cfg),
        files=files,
        jobs=1,
    )
    assert code == 0, results
    assert payload is not None
    assert results[0].status == "pass"


@pytest.mark.parametrize("incremental", [False, True])
def test_xezim_stub_compile_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, incremental: bool
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    invocations_log = tmp_path / "xezim_calls.log"
    stub_xezim = bin_dir / "xezim"
    stub_xezim.write_text(
        f"""#!/usr/bin/env python3
import os, sys
from pathlib import Path

args = sys.argv[1:]
if "-V" in args:
    print("xezim version 0.11.7")
    sys.exit(0)
with open({str(invocations_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"cwd={{os.getcwd()}} args={{' '.join(args)}}\\n")

flag = "-F" if "-F" in args else "-f"
if flag in args:
    f_path = Path(args[args.index(flag) + 1])
    assert f_path.is_file(), f"missing filelist: {{f_path}}"
    entries = [line.strip() for line in f_path.read_text(encoding="utf-8").splitlines()
               if line.strip() and not line.startswith("+")]
    for entry in entries:
        assert (f_path.parent / entry).is_file(), f"missing target: {{f_path.parent / entry}}"

if "--compile" in args:
    assert "--cache" not in args
    assert not {incremental!r} or os.environ["XEZIM_NO_CACHE"] == "1"
    sys.exit(0)
if "--code-coverage" in args:
    db = Path(os.environ["XEZIM_COV_DB"])
    assert db == Path(os.environ["SOLOUVM_OUTDIR"]) / "xezim_cov.json"
    db.write_text("{{}}")
if "--cache-dir" in args:
    assert flag == "-F"
    cache = Path(args[args.index("--cache-dir") + 1])
    artifact = cache / "design.xezbc"
    with open({str(invocations_log)!r}, "a", encoding="utf-8") as fh:
        fh.write(f"private={{cache}} hit={{artifact.exists()}}\\n")
    artifact.write_text("complete")
    if os.environ.get("XEZIM_STUB_FAIL"):
        artifact.write_text("incomplete")
        sys.exit(1)

print("UVM_INFO tb_top.sv(10) @ 0ns: reporter [RNTST] Running test smoke_test...")
print("UVM_INFO @ 50000ns: reporter [TEST_DONE] 'run' phase done")
print("--- UVM Report Summary ---")
print("** Report counts by severity")
print("UVM_INFO :    2")
print("UVM_WARNING :    0")
print("UVM_ERROR :    0")
print("UVM_FATAL :    0")
""",
        encoding="utf-8",
    )
    stub_xezim.chmod(stub_xezim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    proj = tmp_path / "xproj"
    proj.mkdir()
    (proj / "tb_top.sv").write_text("module tb_top; endmodule\n", encoding="utf-8")
    (proj / "filelist.py").write_text(
        'FILES = {"rtl": ["tb_top.sv"], "tb": [], "top": []}\n',
        encoding="utf-8",
    )
    (proj / "solouvm.conf.py").write_text(
        'CFG = {"project": "xdemo", "simulators": [{"name": "xezim", "builtin": "xezim"}], "top": "tb_top", '  # noqa: E501  # fixture config literal
        f'"uvm_test": "smoke_test", "builds": {{"default": {{"incremental": {incremental}, '
        '"coverage": True}}}\n',
        encoding="utf-8",
    )
    (proj / "case.py").write_text(
        (
            "from solouvm import Case\n"
            'CASES = [Case(name="smoke", uvm_test="smoke_test", expect=[])]\n'
        ),
        encoding="utf-8",
    )

    def run(run_id: str, seeds: str = "1", *, status: str = "pass"):
        cfg = load_config(proj)
        files = collect_files(cfg.root, load_filelist(cfg.root))
        plan = build_plan(
            cases=collect_cases(cfg),
            config=cfg,
            selection={"seeds": seeds},
            run_id=run_id,
        )
        results, payload, code = run_regression(
            config=cfg,
            plan=plan,
            provider=get_provider(cfg),
            files=files,
            jobs=2,
        )
        assert payload is not None
        assert code == (0 if status == "pass" else 1), results
        assert all(result.status == status for result in results)
        return plan

    plan = run("r-xezim")
    assert (proj / plan.jobs[0].dir / "try1/xezim_cov.json").is_file()
    run_mk = (proj / ".solouvm" / "runs" / "r-xezim" / "run.mk").read_text(encoding="utf-8")
    assert "xezim --compile -uvm -s tb_top -f filelist.f" in run_mk
    assert "-svseed" not in run_mk
    if incremental:
        cache = proj / build_path("default", "xezim", plan.builds["default"]) / "xezim.cache"
        artifact = cache / "data" / "design.xezbc"
        assert (cache / ".ok").is_file()
        assert artifact.stat().st_mode & 0o222 == 0
        assert run("r-xezim-parallel", "1,2").builds == plan.builds
        private_calls = re.findall(r"^private=(.+) hit=True$", invocations_log.read_text(), re.M)
        assert len(set(private_calls)) == 2
        assert all(Path(path) != cache for path in private_calls)

        monkeypatch.setenv("XEZIM_STUB_FAIL", "1")
        run("r-xezim-failed", status="fail")
        monkeypatch.delenv("XEZIM_STUB_FAIL")
        assert artifact.read_text() == "complete"

        (cache / ".dirty").touch()
        run("r-xezim-dirty")
        assert not (cache / ".dirty").exists()
        artifact.chmod(0o644)
        artifact.write_text("truncated")
        run("r-xezim-corrupt")
        assert artifact.read_text() == "complete"
        assert artifact.stat().st_mode & 0o222 == 0
        assert invocations_log.read_text().count("hit=False") == 3

        config_file = proj / "solouvm.conf.py"
        original = config_file.read_text()
        variants = {
            "top": original.replace("tb_top", "other_top"),
            "opts": original.replace(
                '"incremental": True', '"incremental": True, "compile_opts": ["--verbose"]'
            ),
            "coverage": original.replace('"coverage": True', '"coverage": False'),
            "version": original,
        }
        keys = {plan.builds["default"]}
        for variant, config_text in variants.items():
            config_file.write_text(config_text)
            cfg = load_config(proj)
            changed = build_plan(cases=collect_cases(cfg), config=cfg, run_id=f"r-xezim-{variant}")
            gen(
                config=cfg,
                plan=changed,
                files=collect_files(cfg.root, load_filelist(cfg.root)),
                sim_version=f"xezim version 0.11.{8 if variant == 'version' else 7}",
            )
            assert changed.builds["default"] not in keys
            keys.add(changed.builds["default"])
        return

    assert re.search(
        r"cd \.\./\.\./\.\./\.\./build/default/xezim/[^/]+ && xezim -uvm -s tb_top -f filelist\.f",
        run_mk,
    )
    calls = invocations_log.read_text(encoding="utf-8").splitlines()
    assert any("--compile -uvm -s tb_top -f filelist.f" in line for line in calls)
    assert any(
        re.search(
            r"cwd=.*\.solouvm/build/default/xezim/[^/]+ args=-uvm -s tb_top -f filelist\.f", line
        )
        and "-svseed" not in line
        and "+UVM_TESTNAME=smoke_test" in line
        for line in calls
    )


def test_multi_simulator_isolates_builds_records_and_runtime(tmp_path, monkeypatch, capsys):
    root = tmp_path
    (root / "tb.sv").write_text("module tb; endmodule\n", encoding="utf-8")
    (root / "solouvm.conf.py").write_text(
        """
CFG = {
    "top": "tb",
    "default_simulator": "first",
    "simulators": [
        {"name": "first", "builtin": "fake", "setup": "export PROFILE_MARK=first"},
        {"name": "second", "builtin": "fake", "setup": "export PROFILE_MARK=second",
         "overrides": {"run": "bash {root}/.solouvm/gen/bin/fake_sim.sh +SOLOUVM_FAKE_MODE=uvm_error"}},
    ],
}
""",  # noqa: E501  # fixture config literal
        encoding="utf-8",
    )
    (root / "filelist.py").write_text(
        "from solouvm import current_simulator\n"
        'def files():\n    assert current_simulator() in {"first", "second"}\n'
        '    return {"top": ["tb.sv"]}\n',
        encoding="utf-8",
    )
    (root / "case.py").write_text(
        "from solouvm import Case, current_simulator\n"
        'def cases():\n    assert current_simulator() in {"first", "second"}\n'
        '    return [Case(name="smoke", seeds=[1])]\n',
        encoding="utf-8",
    )
    (root / "pre_run_hook.py").write_text(
        "from pathlib import Path\nfrom solouvm import current_simulator\n"
        "def hook():\n"
        '    with Path(__file__).with_name("hook.log").open("a") as stream:\n'
        '        stream.write(current_simulator() + "\\n")\n',
        encoding="utf-8",
    )
    for run_id, simulator, command, status in (
        ("initial-a", "first", "build", 0),
        ("initial-b", "second", "build", 0),
        ("run-a", "first", "regress", 0),
        ("run-b", "second", "regress", 1),
    ):
        monkeypatch.setenv("SOLOUVM_RUN_ID", run_id)
        assert main(["-c", str(root), command, "--sim", simulator]) == status
    for first, second, simulator in (
        ("initial-a", "run-a", "first"),
        ("initial-b", "run-b", "second"),
    ):
        plans = [
            json.loads((root / ".solouvm" / "runs" / rid / "plan.json").read_text())
            for rid in (first, second)
        ]
        assert all(plan["simulator"] == simulator for plan in plans)
        assert plans[0]["builds"] == plans[1]["builds"]
        directory = (
            root / ".solouvm" / "build" / "default" / simulator / plans[0]["builds"]["default"]
        )
        assert (directory / ".ok").is_file()
        assert (directory / "build.log").read_text().count("FAKE-SIM 1.0: simulation started") == 1
        for name in ("env", "results"):
            data = json.loads((root / ".solouvm" / "runs" / second / f"{name}.json").read_text())
            assert (data["simulator"]["name"] if name == "env" else data["simulator"]) == simulator
    assert (root / "hook.log").read_text().splitlines() == ["first", "second"]
    assert set(case_durations(root, simulator="first")) == {"smoke"}
    assert not job_flaky_in_history(root, "smoke__1", "pass", simulator="first")
    assert main(["-c", str(root), "report", "--run", "run-a", "--compare", "run-b"]) == 2
    assert "across simulators" in capsys.readouterr().err

    assert main(["-c", str(root), "judge", "--run", "run-a", "--sim", "second"]) == 2
    diagnostic = capsys.readouterr().err
    assert "run-a" in diagnostic and "first" in diagnostic and "second" in diagnostic

    monkeypatch.setenv("SOLOUVM_RUN_ID", "rerun-on-b")
    assert (
        main(["-c", str(root), "rerun", "--run", "run-a", "--status", "pass", "--sim", "second"])
        == 1
    )
    rerun = json.loads((root / ".solouvm" / "runs" / "rerun-on-b" / "plan.json").read_text())
    assert rerun["simulator"] == "second" and rerun["parent_run"] == "run-a"

    directory = root / ".solouvm" / "runs" / "run-a"
    plan = json.loads((directory / "plan.json").read_text())
    del plan["simulator"], plan["sim_builtin"]
    plan["schema"] = 1
    (directory / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    capsys.readouterr()
    assert main(["-c", str(root), "status", "--json"]) == 0
    history = json.loads(capsys.readouterr().out)["data"]["runs"]
    record = next(entry for entry in history if entry["run_id"] == "run-a")
    assert record["legacy"] and record["simulator"] == "first"
    assert case_durations(root, simulator="first") == {}
    assert main(["-c", str(root), "judge", "--run", "run-a"]) == 2
    assert "legacy record" in capsys.readouterr().err


def test_check_uses_selected_simulator_directory_and_only_provider_setup(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.delenv("SITE_MARK", raising=False)
    monkeypatch.delenv("SIM_MARK", raising=False)
    (tmp_path / "tb.sv").write_text("module tb; endmodule\n", encoding="utf-8")
    (tmp_path / "filelist.py").write_text('FILES = {"top": ["tb.sv"]}\n', encoding="utf-8")
    slang = tmp_path / "slang"
    slang.write_text(
        "#!/bin/sh\n"
        'printf "%s,%s\\n" "$SITE_MARK" "${SIM_MARK-unset}" > slang-env\n'
        'printf "[]\\n"\n',
        encoding="utf-8",
    )
    slang.chmod(0o755)
    config = {
        "top": "tb",
        "default_simulator": "first",
        "providers": {"local": {"setup": "export SITE_MARK=site"}},
        "check": {"slang": str(slang), "where": "local", "uvm_src": ""},
        "simulators": [
            {"name": name, "builtin": "fake", "setup": f"export SIM_MARK={name}"}
            for name in ("first", "second")
        ],
    }
    (tmp_path / "solouvm.conf.py").write_text(f"CFG = {config!r}\n", encoding="utf-8")
    for name in ("second", "first"):
        assert main(["-c", str(tmp_path), "--json", "check", "--sim", name]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["files_checked"] == 1
        check_dir = tmp_path / ".solouvm" / "check" / name
        assert (check_dir / "check.f").is_file()
        assert (check_dir / "slang-env").read_text(encoding="utf-8") == "site,unset\n"


def test_generated_run_works_with_no_python_on_b_path(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "tb.sv").write_text("module tb; endmodule\n", encoding="utf-8")
    (root / "solouvm.conf.py").write_text(
        'CFG = {"top": "tb", "simulators": [{"name": "fake", "builtin": "fake"}]}\n',
        encoding="utf-8",
    )
    (root / "filelist.py").write_text('FILES = {"top": ["tb.sv"]}\n', encoding="utf-8")
    (root / "case.py").write_text(
        'from solouvm import Case\nCASES = [Case(name="smoke", seeds=[1])]\n',
        encoding="utf-8",
    )
    assert main(["-c", str(root), "gen"]) == 0
    run_id = (root / ".solouvm" / "runs" / "latest").resolve().name
    makefile = f".solouvm/runs/{run_id}/run.mk"
    tools = tmp_path / "b-tools"
    tools.mkdir()
    for name in (
        "bash",
        "make",
        "awk",
        "date",
        "dirname",
        "hostname",
        "mkdir",
        "mktemp",
        "mv",
        "rm",
        "sleep",
        "tail",
        "touch",
        "env",
        "wc",
        "tr",
        "grep",
    ):
        executable = shutil.which(name)
        assert executable is not None, name
        (tools / name).symlink_to(executable)
    env = {**os.environ, "PATH": str(tools), "SOLOUVM_TIMEOUT_IMPL": "builtin"}
    assert shutil.which("python", path=env["PATH"]) is None
    assert shutil.which("python3", path=env["PATH"]) is None
    for filename in [root / makefile, *(root / ".solouvm" / "gen" / "bin").glob("*.sh")]:
        assert "python" not in filename.read_text().lower()
    process = subprocess.run(
        ["make", "-f", makefile, "regress"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    assert (root / ".solouvm" / "runs" / run_id / "smoke__1" / "try1" / "job.facts").is_file()


def test_xezim_pure_reuse_succeeds_without_cache_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm.gen.libraries import build_output

    xezim = get_backend("xezim")
    assert build_output(xezim, incremental=False) == ("none", "")
    assert build_output(xezim, incremental=True) == ("none", "")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    compile_log = tmp_path / "xezim_compile.log"
    stub_xezim = bin_dir / "xezim"
    stub_xezim.write_text(
        f"""#!/usr/bin/env python3
import sys

args = sys.argv[1:]
if "-V" in args:
    print("xezim version 0.11.7")
    sys.exit(0)
if "--compile" in args:
    with open({str(compile_log)!r}, "a", encoding="utf-8") as fh:
        fh.write("compile\\n")
    sys.exit(0)
print("UVM_INFO tb_top.sv(10) @ 0ns: reporter [RNTST] Running test smoke_test...")
print("--- UVM Report Summary ---")
print("** Report counts by severity")
print("UVM_INFO :    1")
print("UVM_WARNING :    0")
print("UVM_ERROR :    0")
print("UVM_FATAL :    0")
""",
        encoding="utf-8",
    )
    stub_xezim.chmod(stub_xezim.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    proj = tmp_path / "xproj"
    proj.mkdir()
    (proj / "tb_top.sv").write_text("module tb_top; endmodule\n", encoding="utf-8")
    (proj / "filelist.py").write_text(
        'FILES = {"rtl": ["tb_top.sv"], "tb": [], "top": []}\n', encoding="utf-8"
    )
    (proj / "solouvm.conf.py").write_text(
        'CFG = {"project": "xdemo", "simulators": [{"name": "xezim", "builtin": "xezim"}], '
        '"top": "tb_top", "uvm_test": "smoke_test", '
        '"builds": {"default": {"reuse": True, "incremental": False}}}\n',
        encoding="utf-8",
    )
    (proj / "case.py").write_text(
        "from solouvm import Case\n"
        'CASES = [Case(name="smoke", uvm_test="smoke_test", expect=[])]\n',
        encoding="utf-8",
    )

    def run(run_id: str):
        cfg = load_config(proj)
        files = collect_files(cfg.root, load_filelist(cfg.root))
        plan = build_plan(
            cases=collect_cases(cfg), config=cfg, selection={"seeds": "1"}, run_id=run_id
        )
        results, payload, code = run_regression(
            config=cfg, plan=plan, provider=get_provider(cfg), files=files, jobs=1
        )
        assert payload is not None
        assert code == 0, results
        assert all(result.status == "pass" for result in results)
        return plan

    first = run("r-xezim-reuse-1")
    second = run("r-xezim-reuse-2")
    assert second.builds == first.builds
    assert compile_log.read_text(encoding="utf-8").splitlines() == ["compile"]
    cache_path = proj / build_path("default", "xezim", first.builds["default"]) / "xezim.cache"
    assert not cache_path.exists()
