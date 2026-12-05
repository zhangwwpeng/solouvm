"""Tests for Unified package configuration, git fetching, priority/DEPENDS checks, and CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from solouvm.backends import FAKE
from solouvm.cli import main
from solouvm.collect import collect_cases, collect_files, load_filelist
from solouvm.config import load_config
from solouvm.errors import ConfigError, InfraError
from solouvm.gen import write_generated_project_files
from solouvm.ops import validate_project
from solouvm.packages import (
    collect_project_files,
    list_packages,
    package_sync_files,
    sync_packages,
    update_packages,
)
from solouvm.paths import build_path
from solouvm.pipeline import clean_project
from solouvm.plan import build_plan, read_plan
from solouvm.providers import get_provider


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _init_git_repo(repo: Path, files: dict[str, str], message: str = "init") -> str:
    for rel, content in files.items():
        _write(repo / rel, content)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "--short", "HEAD").strip()


def _make_host_project(root: Path, cfg_text: str, filelist_text: str | None = None) -> Path:
    _write(root / "solouvm.conf.py", cfg_text)
    if filelist_text is None:
        filelist_text = (
            'FILES = {\n    "tb": ["verif/env_pkg.sv"],\n    "top": ["verif/tb_top.sv"],\n}\n'
        )
    _write(root / "filelist.py", filelist_text)
    _write(root / "verif/env_pkg.sv", "package env_pkg; endpackage\n")
    _write(root / "verif/tb_top.sv", "module tb_top; initial $finish; endmodule\n")
    _write(
        root / "case.py",
        'from solouvm import Case\nCASES = [Case(name="smoke", uvm_test="smoke_test")]\n',
    )
    return root


def test_simulator_package_selection_generation_and_history(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    default_repo = tmp_path / "default_vip"
    other_repo = tmp_path / "other_vip"
    _init_git_repo(
        default_repo,
        {
            "filelist.py": 'FILES = {"tb": ["default_vip.sv"]}\n',
            "default_vip.sv": "package default_vip; endpackage\n",
        },
    )
    _init_git_repo(
        other_repo,
        {
            "filelist.py": (
                "from solouvm import current_simulator\n"
                'assert current_simulator() == "other"\n'
                'FILES = {"tb": ["other_vip.sv"]}\n'
            ),
            "other_vip.sv": "package other_vip; endpackage\n",
        },
    )
    project = _make_host_project(
        tmp_path / "project",
        f"""
CFG = {{
    "top": "base_top", "default_simulator": "base",
    "pkgs": {{"default_vip": {str(default_repo)!r}, "other_vip": {str(other_repo)!r}}},
    "use": [use("default_vip")],
    "simulators": [
        {{"name": "base", "builtin": "fake", "overrides": {{"build": "echo {{top}}"}}}},
        {{
            "name": "other", "builtin": "fake", "use": [use("other_vip")],
            "top": "other_top", "overrides": {{"build": "echo {{top}}"}},
            "builds": {{"default": {{"timeout": "30m"}}}},
            "defines": ["REV={{pkg_commit:other_vip}}"],
            "run": {{"opts": ["+rev={{pkg_commit:other_vip}}"]}},
            "checks": {{"pass_regex": ["rev={{pkg_commit:other_vip}}"]}},
        }},
    ],
}}
""",
    )
    base = ["-c", str(project), "--json"]

    def invoke(*args: str) -> dict:
        assert main([*base, *args]) == 0
        return json.loads(capsys.readouterr().out)["data"]

    def generate(simulator: str) -> tuple[dict, Path]:
        generated = invoke("gen", "--sim", simulator)
        return generated, project / ".solouvm/runs" / generated["run_id"]

    absent = load_config(project, materialize=False).for_simulator("other")
    assert absent.defines == ["REV=absent"]
    assert absent.checks.pass_regex == ("rev=absent",)
    assert absent.run.opts == ["+rev=absent"]
    assert [item["name"] for item in invoke("pkg", "list")["packages"]] == ["default_vip"]
    listed = invoke("pkg", "list", "--all")["packages"]
    assert {item["name"]: item["simulators"] for item in listed} == {
        "default_vip": ["base"],
        "other_vip": ["other"],
    }

    first, directory = generate("other")
    commit = _git(other_repo, "rev-parse", "HEAD").strip()
    assert not (project / ".solouvm/packages/default_vip").exists()
    assert all("default_vip" not in path for path in first["manifest"])
    assert any("other_vip/other_vip.sv" in path for path in first["manifest"])
    assert load_config(project, materialize=False).for_simulator("other").checks.pass_regex == (
        f"rev={commit[:12]}",
    )
    plan = read_plan(directory / "plan.json")
    assert plan.packages == ["other_vip"]
    assert plan.jobs[0].opts == [f"+rev={commit[:12]}"]
    env = json.loads((directory / "env.json").read_text())
    assert env["packages"] == [
        {
            "name": "other_vip",
            "source_kind": "git",
            "source": str(other_repo),
            "ref": None,
            "subdir": None,
            "commit": commit,
            "dirty": False,
        }
    ]
    assert "other_top" in (directory / "run.mk").read_text()
    assert "--timeout 1800" in (directory / "run.mk").read_text()
    assert f"REV={commit[:12]}" in (project / ".solouvm/gen/filelist.f").read_text()
    assert generate("other")[0]["builds"] == first["builds"]
    assert invoke("pkg", "--sim", "other", "sync")["resolved_order"] == ["other_vip"]
    assert not (project / ".solouvm/packages/default_vip").exists()
    synced = invoke("pkg", "sync", "--all")
    assert synced["simulator_orders"] == {"base": ["default_vip"], "other": ["other_vip"]}
    default, default_directory = generate("base")
    assert "base_top" in (default_directory / "run.mk").read_text()
    assert default["builds"] != first["builds"]

    _git(default_repo, "commit", "--allow-empty", "-m", "metadata only")
    _git(other_repo, "commit", "--allow-empty", "-m", "metadata only")
    invoke("pkg", "update", "--all")
    assert generate("base")[0]["builds"] == default["builds"]
    second, _ = generate("other")
    assert second["builds"] != first["builds"]
    assert generate("other")[0]["builds"] == second["builds"]

    raw = json.loads((directory / "plan.json").read_text())
    raw.pop("packages")
    assert read_plan(_write(directory / "old-format.json", json.dumps(raw))).packages is None
    _write(
        project / "solouvm.local.py",
        """
LOCAL = {"simulators": [{"name": "other", "use": [use("default_vip")],
                         "defines": [], "run": {"opts": []}, "checks": {"pass_regex": []}}]}
""",
    )
    assert main([*base, "judge", "--run", first["run_id"]]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CFG_INVALID"
    assert "now selects" in error["message"]


def test_local_pkg_source_switch_clears_git_fields(tmp_path: Path) -> None:
    _make_host_project(
        tmp_path,
        """
CFG = {
    "simulators": [{"name": "fake", "builtin": "fake"}],
    "top": "tb_top",
    "pkgs": {"vip": {"git": "example/vip", "ref": "main", "subdir": "src", "kind": "vip"}},
    "use": [use("vip")],
}
""",
    )
    _write(tmp_path / "solouvm.local.py", 'LOCAL = {"pkgs": {"vip": {"path": "local_vip"}}}\n')
    _write(tmp_path / "local_vip/filelist.py", "FILES = []\n")
    pkg = load_config(tmp_path).pkgs["vip"]
    assert pkg.git is None and pkg.ref is None
    assert pkg.kind == "vip"
    assert pkg.root == (tmp_path / "local_vip").resolve()


def test_git_clone_refs_subdir_existence_only_and_failed_clone_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    upstream = tmp_path / "apb_repo"
    sha1 = _init_git_repo(
        upstream,
        {
            "vip/apb/filelist.py": (
                "PRIORITY = 30\n"
                "FILES = {\n"
                '    "tb": ["+incdir+inc", "-f vip.f", "src/apb_pkg.sv"],\n'
                '    "top": ["ut/ut_top.sv"],\n'
                "}\n"
            ),
            "vip/apb/vip.f": "src/apb_if.sv\n",
            "vip/apb/inc/apb_macros.svh": "`define APB_W 32\n",
            "vip/apb/src/apb_if.sv": "interface apb_if; endinterface\n",
            "vip/apb/src/apb_pkg.sv": "package apb_pkg; endpackage\n",
            "vip/apb/ut/ut_top.sv": "module ut_top; endmodule\n",
        },
        message="v1",
    )
    _git(upstream, "tag", "v1.0")
    _write(upstream / "vip/apb/src/apb_extra.sv", "module apb_extra; endmodule\n")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-m", "v2")

    # Standalone package repo still includes its own top group untouched
    monkeypatch.chdir(upstream / "vip/apb")
    standalone_fl = collect_files(upstream / "vip/apb", load_filelist(upstream / "vip/apb"))
    assert "ut/ut_top.sv" in standalone_fl.groups["top"]
    monkeypatch.chdir(tmp_path)

    # Pin host to raw commit SHA sha1 + subdir vip/apb
    proj = _make_host_project(
        tmp_path / "proj",
        f"""
CFG = {{
    "simulators": [{{"name": "fake", "builtin": "fake"}}],
    "top": "tb_top",
    "use": [use("apb_agent"), use("project")],
    "pkgs": {{
        "project": {{"path": "."}},
        "apb_agent": {{
            "git": {str(upstream)!r},
            "ref": {sha1!r},
            "subdir": "vip/apb",
        }},
    }},
}}
""",
    )
    cfg = load_config(proj, materialize=False).for_simulator("fake")
    flist = collect_project_files(cfg)
    assert flist.groups["tb"] == [
        ".solouvm/packages/apb_agent/vip/apb/src/apb_if.sv",
        ".solouvm/packages/apb_agent/vip/apb/src/apb_pkg.sv",
        "verif/env_pkg.sv",
    ]
    assert flist.incdirs["tb"] == [".solouvm/packages/apb_agent/vip/apb/inc"]
    assert ".solouvm/packages/apb_agent/vip/apb/ut/ut_top.sv" in flist.groups["top"]
    assert not (proj / ".solouvm/packages/apb_agent/vip/apb/src/apb_extra.sv").exists()
    assert flist.entries[0].source == "src/apb_if.sv"

    # Existence-only reuse: delete upstream AND alter git config -> existing directory is reused!
    shutil.rmtree(upstream)
    _write(
        proj / "solouvm.conf.py",
        """
CFG = {
    "simulators": [{"name": "fake", "builtin": "fake"}],
    "top": "tb_top",
    "use": [use("apb_agent"), use("project")],
    "pkgs": {
        "project": {"path": "."},
        "apb_agent": {
            "git": "/nonexistent/deleted_repo.git",
            "ref": "v9.9",
            "subdir": "vip/apb",
        },
    },
}
""",
    )
    cfg2 = load_config(proj)
    flist2 = collect_project_files(cfg2)
    assert flist2.groups["tb"] == flist.groups["tb"]

    # Failed clone leaves no partial target directory behind
    fail_proj = _make_host_project(
        tmp_path / "fail_proj",
        """
CFG = {
    "simulators": [{"name": "fake", "builtin": "fake"}],
    "top": "tb_top",
    "use": [use("broken")],
    "pkgs": {
        "broken": {"git": "/nonexistent/missing_repo.git"},
    },
}
""",
    )
    with pytest.raises(InfraError) as exc_info:
        collect_project_files(load_config(fail_proj, materialize=False).for_simulator("fake"))
    assert exc_info.value.code == "PROVIDER_FAILED"
    assert not (fail_proj / ".solouvm/packages/broken").exists()


def test_git_dependencies_override_priority(tmp_path: Path) -> None:
    base = tmp_path / "base"
    vip = tmp_path / "vip"
    _init_git_repo(
        base,
        {
            "filelist.py": 'PRIORITY = 20\nFILES = ["base.sv"]\n',
            "base.sv": "module base; endmodule\n",
        },
    )
    _init_git_repo(
        vip,
        {
            "filelist.py": 'PRIORITY = 10\nDEPENDS = ["base"]\nFILES = ["vip.sv"]\n',
            "vip.sv": "module vip; endmodule\n",
        },
    )
    root = _make_host_project(
        tmp_path / "proj",
        f"""
CFG = {{
    "simulators": [{{"name": "fake", "builtin": "fake"}}],
    "top": "tb_top",
    "pkgs": {{"vip": {str(vip)!r}, "base": {str(base)!r}, "project": {{"path": "."}}}},
    "use": [use("vip"), use("base"), use("project")],
}}
""",
    )
    config = load_config(root, materialize=False).for_simulator("fake")
    assert sync_packages(config)["resolved_order"] == ["base", "vip", "project"]
    assert [Path(path).name for path in collect_project_files(config).groups["rtl"]] == [
        "base.sv",
        "vip.sv",
    ]
    _write(root / "solouvm.local.py", 'LOCAL = {"use": [use("vip"), use("project")]}\n')
    with pytest.raises(
        ConfigError, match=r"pkg 'vip' DEPENDS: pkg 'base' is not in the effective use list"
    ) as error:
        load_config(root)
    assert error.value.code == "CFG_INVALID"


def test_e2e_regress_validate_manifest_clean_and_pkg_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    upstream = tmp_path / "apb_vip"
    c1 = _init_git_repo(
        upstream,
        {
            "filelist.py": ('PRIORITY = 10\nFILES = {"tb": ["+incdir+inc", "src/apb_pkg.sv"]}\n'),
            "inc/apb_hdr.svh": "// header v1\n",
            "src/apb_pkg.sv": "package apb_pkg; endpackage\n",
        },
        message="v1",
    )
    _write(upstream / "inc/apb_hdr.svh", "// header v2\n")
    _git(upstream, "add", ".")
    c2 = _git(upstream, "commit", "-m", "v2")
    _ = c2
    c2_short = _git(upstream, "rev-parse", "--short", "HEAD").strip()
    assert c2_short != c1

    # Local path package
    helper_dir = tmp_path / "local_helper"
    _write(helper_dir / "filelist.py", 'PRIORITY = 20\nFILES = {"tb": ["helper_pkg.sv"]}\n')
    _write(helper_dir / "helper_pkg.sv", "package helper_pkg; endpackage\n")

    proj = _make_host_project(
        tmp_path / "proj",
        f"""
CFG = {{
    "simulators": [{{"name": "fake", "builtin": "fake"}}],
    "top": "tb_top",
    "use": [use("apb_vip"), use("local_helper"), use("project")],
    "pkgs": {{
        "project": {{"path": "."}},
        "apb_vip": {{"git": {str(upstream)!r}, "ref": "main"}},
        "local_helper": {{"path": {str(helper_dir)!r}, "b_path": {str(helper_dir)!r}}},
    }},
}}
""",
    )
    _write(
        proj / "case.py",
        """
from solouvm import Case, Expect

CASES = [
    Case(
        name="smoke",
        uvm_test="smoke_test",
        owner="wp",
        stage="ready",
        intent="verify apb package integration",
        method="fake sim pass",
        spec_refs=["APB-1"],
        expect=[Expect(sim_time_min="1ns")],
    )
]
""",
    )

    # pkg list before sync (read-only, allowed in triage, does NOT clone)
    assert main(["-c", str(proj), "--role", "triage", "--json", "pkg", "list"]) == 0
    before = json.loads(capsys.readouterr().out)["data"]["packages"]
    assert before[0]["name"] == "apb_vip"
    assert before[0]["exists"] is False
    assert not (proj / ".solouvm/packages/apb_vip").exists()

    # pkg sync denied under --role triage
    assert main(["-c", str(proj), "--role", "triage", "--json", "pkg", "sync"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "ROLE_DENIED"

    for command in (["files"], ["validate"], ["regress", "--dry-run"]):
        assert main(["-c", str(proj), "--json", *command]) == 2
        capsys.readouterr()
        assert not (proj / ".solouvm/packages/apb_vip").exists()
    assert main(["-c", str(proj), "--json", "pkg", "sync"]) == 0
    capsys.readouterr()
    assert main(["-c", str(proj), "--json", "files"]) == 0
    files_data = json.loads(capsys.readouterr().out)["data"]
    listed_path = files_data["entries"][0]["path"]
    build_dir = proj / build_path("default", "fake", "key")
    checkout_file = proj / ".solouvm/packages/apb_vip/src/apb_pkg.sv"
    resolved_path = (build_dir / listed_path).resolve()
    assert resolved_path == checkout_file.resolve()
    assert resolved_path.is_file()
    assert listed_path == "../../../../packages/apb_vip/src/apb_pkg.sv"
    assert files_data["entries"][0]["pkg"] == "apb_vip"
    assert files_data["entries"][1]["outside_root"] is True

    # pkg sync now skips existing apb_vip
    assert main(["-c", str(proj), "--json", "pkg", "sync"]) == 0
    sync_data = json.loads(capsys.readouterr().out)["data"]
    assert sync_data["packages"][0]["status"] == "cached"
    assert sync_data["resolved_order"] == ["apb_vip", "local_helper", "project"]

    # pkg list shows ready + commit
    assert main(["-c", str(proj), "--json", "pkg", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)["data"]["packages"]
    assert listed[0]["exists"] is True
    assert listed[0]["filelist_ok"] is True
    assert listed[0]["commit"] == c2_short

    # Add a third commit upstream and run pkg update
    _write(upstream / "inc/apb_hdr.svh", "// header v3\n")
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-m", "v3")
    c3_short = _git(upstream, "rev-parse", "--short", "HEAD").strip()
    assert main(["-c", str(proj), "--json", "pkg", "update", "apb_vip"]) == 0
    upd = json.loads(capsys.readouterr().out)["data"]
    assert upd["packages"][0]["status"] == "updated"
    assert upd["packages"][0]["commit"] == c3_short
    assert "v3" in (proj / ".solouvm/packages/apb_vip/inc/apb_hdr.svh").read_text(encoding="utf-8")

    # Failed pkg update preserves existing working directory atomically
    _write(
        proj / "solouvm.local.py",
        'LOCAL = {"pkgs": {"apb_vip": {"git": "/nonexistent/upstream.git"}}}\n',
    )
    with pytest.raises(InfraError):
        update_packages(load_config(proj), names=["apb_vip"])
    assert (proj / ".solouvm/packages/apb_vip/filelist.py").is_file()
    (proj / "solouvm.local.py").unlink()

    # Validate + regress end-to-end
    cfg = load_config(proj)
    assert validate_project(proj).ok
    assert main(["-c", str(proj), "--json", "regress"]) == 0
    raw_reg = capsys.readouterr().out
    env_start = raw_reg.rfind("\n{")
    reg_payload = json.loads(raw_reg[env_start + 1 :] if env_start >= 0 else raw_reg)
    assert reg_payload["ok"] is True

    # Human CLI output for pkg list & sync
    assert main(["-c", str(proj), "pkg", "list"]) == 0
    list_text = capsys.readouterr().out
    assert "apb_vip" in list_text and "local_helper" in list_text
    assert main(["-c", str(proj), "pkg", "sync"]) == 0
    sync_text = capsys.readouterr().out
    assert "cached" in sync_text and "apb_vip" in sync_text

    # Remote sync manifest includes cloned package files & headers but excludes .git
    sync_list = package_sync_files(proj, cfg)
    assert ".solouvm/packages/apb_vip/inc/apb_hdr.svh" in sync_list
    assert ".solouvm/packages/apb_vip/src/apb_pkg.sv" in sync_list
    assert all("/.git/" not in p and not p.endswith("/.git") for p in sync_list)

    plan = build_plan(
        cases=collect_cases(cfg),
        config=cfg,
        selection={},
        run_id="r_pkg_test",
    )
    gen_manifest = write_generated_project_files(
        config=cfg,
        plan=plan,
        files=collect_project_files(cfg),
        backend=FAKE,
        b_root=str(proj.resolve()),
    )
    assert ".solouvm/packages/apb_vip/inc/apb_hdr.svh" in gen_manifest

    # Duplicate SV module/package across package and host caught by validate_project
    dup_host = _write(proj / "verif/dup_apb.sv", "package apb_pkg; endpackage\n")
    _write(
        proj / "filelist.py",
        'FILES = {"tb": ["verif/env_pkg.sv", "verif/dup_apb.sv"], "top": ["verif/tb_top.sv"]}\n',
    )
    dup_rep = validate_project(proj)
    assert any("apb_pkg" in issue.message for issue in dup_rep.warnings)
    dup_host.unlink()
    _write(
        proj / "filelist.py",
        'FILES = {"tb": ["verif/env_pkg.sv"], "top": ["verif/tb_top.sv"]}\n',
    )

    # Prune clean keeps .solouvm/packages; clean --all removes it
    provider = get_provider(cfg)
    clean_project(config=cfg, provider=provider)
    assert (proj / ".solouvm/packages/apb_vip").is_dir()
    clean_project(config=cfg, provider=provider, all_files=True)
    assert not (proj / ".solouvm/packages").exists()

    # After clean --all, sync_packages restores missing git package
    resync = sync_packages(cfg)
    assert resync["packages"][0]["status"] == "cloned"
    assert list_packages(cfg)[0]["exists"] is True
