"""Tests for solouvm.history (Y-01..Y-06, J-17, J-19)."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from solouvm.backends import get_backend
from solouvm.cli import main
from solouvm.config import load_config
from solouvm.cov import _check_run_coverage
from solouvm.errors import ConfigError, InfraError, RunActiveError
from solouvm.history import (
    ENV_SCHEMA,
    RUNS_REL,
    capture_env,
    case_historical_medians,
    case_history,
    detect_sim_version,
    list_history,
    prune_history,
    record_run_stats,
    resolve_run_id,
    run_dir,
    runs_dir,
    update_latest_link,
    write_env,
)
from solouvm.pipeline import clean_project, read_job_log
from solouvm.plan import read_plan
from solouvm.providers import LocalTransport, Provider, get_provider
from solouvm.providers.launcher_make import MakeLauncher
from solouvm.providers.sync_none import NoneSync
from solouvm.providers.transport_ssh import SshTransport


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_project(tmp_path: Path, name: str = "proj") -> Path:
    root = tmp_path / name
    _write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top"}\n',
    )
    _write(root / "case.py", "from solouvm import Case\nCASES = [Case(name='smoke')]\n")
    return root


def _write_plan_file(
    root: Path,
    run_id: str,
    created_at: datetime,
    *,
    builds: dict[str, str] | None = None,
    jobs: list[dict[str, object]] | None = None,
    legacy: bool = False,
) -> Path:
    rdir = run_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": 1 if legacy else 2,
        "run_id": run_id,
        **({} if legacy else {"simulator": "fake", "sim_builtin": "fake"}),
        "created_at": created_at.isoformat(timespec="seconds"),
        "parent_run": None,
        "provider": "local",
        "selection": {"case": [], "tag": [], "exclude_tag": [], "build": None, "stage": ["wip"]},
        "builds": builds if builds is not None else {"default": "111111111111"},
        "jobs": jobs if jobs is not None else [],
    }
    (rdir / "plan.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return rdir


def _write_results_file(
    root: Path,
    run_id: str,
    judged_at: datetime,
    jobs: list[dict[str, object]],
    *,
    partial: bool = False,
    simulator: str | None = None,
) -> None:
    rdir = run_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    passed = sum(1 for j in jobs if j["status"] in ("pass", "xfail", "skip"))
    dur = round(
        sum(
            float(att.get("duration_s") or 0.0)
            for j in jobs
            for att in j.get("attempts", [])
            if not att.get("wave")
        ),
        3,
    )
    payload = {
        "schema": 1,
        "run_id": run_id,
        **({"simulator": simulator} if simulator is not None else {}),
        "judged_at": judged_at.isoformat(timespec="seconds"),
        "partial": partial,
        "summary": {
            "total": len(jobs),
            "passed": passed,
            "by_status": {},
            "by_category": {},
            "duration_s": dur,
        },
        "jobs": jobs,
        "signatures": [],
        "waivers": {"used": [], "unused": [], "expired": []},
        "hints": [],
    }
    (rdir / "results.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_runs_dir_and_resolve_latest_and_fallback(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    assert runs_dir(root) == root / RUNS_REL
    assert run_dir(root, "R1") == root / RUNS_REL / "R1"

    with pytest.raises(ConfigError) as exc_missing:
        resolve_run_id(root, None)
    assert exc_missing.value.code == "RUN_NOT_FOUND"

    t0 = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
    _write_plan_file(root, "R1", t0)
    _write_plan_file(root, "R2", t0 + timedelta(minutes=5))

    # Without latest symlink: resolves newest run containing plan.json
    assert resolve_run_id(root, None) == "R2"
    assert resolve_run_id(root, "latest") == "R2"

    # With symlink pointing to R1: honors symlink and returns actual run_id
    update_latest_link(root, "R1")
    assert (runs_dir(root) / "latest").is_symlink()
    assert os.readlink(runs_dir(root) / "latest") == "R1"
    assert resolve_run_id(root, None) == "R1"
    assert resolve_run_id(root, "latest") == "R1"

    # Atomic update to R2
    update_latest_link(root, "R2")
    assert resolve_run_id(root, "latest") == "R2"
    assert resolve_run_id(root, "R1") == "R1"

    # Invalid / missing explicit run IDs
    for bad in ("NO_SUCH_RUN", "../R1", ".", ".."):
        with pytest.raises(ConfigError) as exc_bad:
            resolve_run_id(root, bad)
        assert exc_bad.value.code == "RUN_NOT_FOUND"


def test_capture_and_write_env_non_git_and_git_dirty(tmp_path: Path) -> None:
    root = _make_project(tmp_path, "nongit")
    cfg = load_config(root)
    backend = get_backend("fake")
    provider = get_provider(cfg)

    env = capture_env(
        root,
        run_id="R1",
        config=cfg,
        backend=backend,
        provider=provider,
        sim_version="FAKE-SIM 1.0",
    )
    assert list(env) == [
        "schema",
        "run_id",
        "solouvm",
        "python",
        "a_host",
        "b_host",
        "provider",
        "git",
        "packages",
        "simulator",
        "project",
        "project_root",
    ]
    assert env["schema"] == ENV_SCHEMA
    assert env["run_id"] == "R1"
    assert env["project"] == cfg.project
    assert env["project_root"] == str(root.resolve())
    assert env["provider"] == {
        "name": "local",
        "transport": "local",
        "launcher": "make",
        "sync": "none",
    }
    assert env["git"] == {"commit": None, "branch": None, "dirty": False, "diff": None}
    assert env["simulator"] == {
        "name": "fake",
        "builtin": "fake",
        "setup": "",
        "version": "FAKE-SIM 1.0",
        "coverage": {"simv": "fake_sim.sh", "build": "", "run": ""},
    }
    assert env["b_host"] == env["a_host"]

    write_env(run_dir(root, "R1"), env)
    assert (run_dir(root, "R1") / "env.json").is_file()
    assert not (run_dir(root, "R1") / "git.diff").exists()

    # Now test a real git repository: clean then dirty
    repo = _make_project(tmp_path, "gitproj")
    _write(repo / "rtl.sv", "module dut; endmodule\n")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI")
    _git(repo, "add", "solouvm.conf.py", "case.py", "rtl.sv")
    _git(repo, "commit", "-m", "init")

    cfg_git = load_config(repo)
    clean_env = capture_env(
        repo,
        run_id="R_CLEAN",
        config=cfg_git,
        backend=backend,
        provider=get_provider(cfg_git),
    )
    assert clean_env["git"]["dirty"] is False  # type: ignore[index]
    assert clean_env["git"]["diff"] is None  # type: ignore[index]
    assert isinstance(clean_env["git"]["commit"], str)  # type: ignore[index]
    assert len(clean_env["git"]["commit"]) == 40  # type: ignore[index,arg-type]

    # Modify tracked file -> dirty & git.diff saved
    _write(repo / "rtl.sv", "module dut; logic x; endmodule\n")
    ssh_prov = Provider(
        name="farm",
        transport=SshTransport(host="simbox01", workdir="/remote/proj", root=repo),
        launcher=MakeLauncher(),
        sync=NoneSync(),
    )
    dirty_env = capture_env(
        repo,
        run_id="R_DIRTY",
        config=cfg_git,
        backend=get_backend("vcs"),
        provider=ssh_prov,
    )
    assert dirty_env["b_host"] == "simbox01"
    assert dirty_env["git"]["dirty"] is True  # type: ignore[index]
    assert dirty_env["git"]["diff"] == "git.diff"  # type: ignore[index]

    rdir = run_dir(repo, "R_DIRTY")
    write_env(rdir, dirty_env)
    written_env = json.loads((rdir / "env.json").read_text(encoding="utf-8"))
    assert written_env["git"]["diff"] == "git.diff"
    diff_text = (rdir / "git.diff").read_text(encoding="utf-8")
    assert "logic x;" in diff_text


def test_questa_coverage_ignores_probe_time_but_checks_version(tmp_path, monkeypatch) -> None:
    root = _make_project(tmp_path)
    config = load_config(root)
    backend = get_backend("questa")
    provider = get_provider(config)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    plan = read_plan(directory / "plan.json")
    original = "QuestaSim-64 qrun 2024.1 Utility\nStart time: 12:00:00\nqrun -version"
    env = capture_env(
        root, run_id="R1", config=config, provider=provider, backend=backend, sim_version=original
    )
    write_env(directory, env)
    current = original.replace("12:00:00", "12:00:01")
    monkeypatch.setattr("solouvm.cov.detect_sim_version", lambda *args: current)
    _check_run_coverage(config, plan, provider, backend)
    current = current.replace("2024.1", "2024.2")
    with pytest.raises(ConfigError, match="coverage version mismatch"):
        _check_run_coverage(config, plan, provider, backend)


def test_detect_sim_version_success_and_failure(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    fake_backend = get_backend("fake")
    bin_dir = root / ".solouvm" / "gen" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    from solouvm.backends import fake_sim_source

    fake_script = bin_dir / "fake_sim.sh"
    fake_script.write_text(fake_sim_source(), encoding="utf-8")
    fake_script.chmod(0o755)

    prov = Provider(
        name="local",
        transport=LocalTransport(root=root),
        launcher=MakeLauncher(),
        sync=NoneSync(),
    )
    assert detect_sim_version(fake_backend, prov, root) == "FAKE-SIM 1.0"

    # Missing command or non-zero exit returns None without raising
    bad_backend = get_backend("vcs", {"version": "definitely_missing_sim_binary --version"})
    assert detect_sim_version(bad_backend, prov, root) is None
    no_ver_backend = get_backend("vcs", {"version": None})
    assert detect_sim_version(no_ver_backend, prov, root) is None
    fail_backend = get_backend("vcs", {"version": "false"})
    assert detect_sim_version(fail_backend, prov, root) is None
    assert detect_sim_version(fail_backend, prov, root, timeout=2) is None
    with pytest.raises(InfraError, match="timed out"):
        detect_sim_version(get_backend("vcs", {"version": "sleep 10"}), prov, root, timeout=0.02)


def test_detect_sim_version_propagates_ssh_disconnect(tmp_path, monkeypatch) -> None:
    transport = SshTransport("fixture", "/workspace")
    provider = Provider("remote", transport, MakeLauncher(), NoneSync())
    monkeypatch.setattr(
        transport,
        "_run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 255, "", "Connection closed"),
    )
    with pytest.raises(InfraError, match="Connection closed"):
        detect_sim_version(get_backend("questa"), provider, tmp_path, timeout=30)


@pytest.mark.parametrize("mode", ["local", "ssh", "missing_root", "relative_only"])
def test_coverage_version_probe_uses_canonical_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    root = _make_project(tmp_path, "project with space")
    config = load_config(root)
    version_path = "{root}/tool" if mode == "relative_only" else "{abs:root}/tool"
    version = f'printf \'%s\\n\' "{{root}}" "{version_path}"'
    backend = get_backend("fake", {"version": version})
    b_root = str(root.resolve()) if mode == "local" else "/canonical B/project"
    expected_path = "./tool" if mode == "relative_only" else f"{b_root}/tool"
    if mode == "local":
        provider = get_provider(config)
    else:
        transport = SshTransport(host="test-host", workdir="/requested", root=root)
        provider = Provider(
            name="farm",
            transport=transport,
            launcher=MakeLauncher(),
            sync=NoneSync(),
        )

        def probe(argv, *, cwd, check):
            assert mode != "relative_only"
            assert argv[-1] == "/requested" and cwd == "/" and check is False
            return (1, "", "unavailable") if mode == "missing_root" else (0, f"{b_root}\n", "")

        def execute(argv, *, cwd, check):
            assert mode != "missing_root"
            assert argv == ["printf", "%s\\n", ".", expected_path]
            assert cwd == "." and check is False
            return 0, f".\n{expected_path}\n"

        monkeypatch.setattr(transport, "exec_capture", probe)
        monkeypatch.setattr(transport, "exec_output", execute)

    run_id = "coverage-version"
    run_path = _write_plan_file(root, run_id, datetime(2026, 12, 5, tzinfo=timezone.utc))
    plan = read_plan(run_path / "plan.json")
    env = capture_env(
        root,
        run_id=run_id,
        config=config,
        provider=provider,
        backend=backend,
        sim_version="previous version",
    )
    write_env(run_path, env)
    if mode == "missing_root":
        with pytest.raises(ConfigError, match="could not determine the B project root") as error:
            _check_run_coverage(config, plan, provider, backend)
        assert error.value.code == "CFG_INVALID"
        assert "solouvm gen" in error.value.hint
    else:
        with pytest.raises(ConfigError, match="coverage version mismatch") as error:
            _check_run_coverage(config, plan, provider, backend)
        assert repr(f".\n{expected_path}") in error.value.message


def test_list_history_and_case_history_flaky(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    t0 = datetime(2026, 11, 18, 8, 0, tzinfo=timezone.utc)

    for idx, (rid, dt, st) in enumerate(
        [
            ("R1", t0, "fail"),
            ("R2", t0 + timedelta(hours=1), "pass"),
            ("R3", t0 + timedelta(hours=2), "pass"),
        ]
    ):
        _write_plan_file(root, rid, dt)
        _write(
            run_dir(root, rid) / "env.json",
            json.dumps(
                {
                    "schema": 1,
                    "run_id": rid,
                    "git": {
                        "commit": f"abc{idx}",
                        "branch": "main",
                        "dirty": idx == 1,
                        "diff": None,
                    },
                }
            ),
        )
        _write_results_file(
            root,
            rid,
            dt + timedelta(minutes=5),
            [
                {
                    "job_id": "burst__1",
                    "case": "burst",
                    "seed": 1,
                    "status": st,
                    "judged_status": st,
                    "raw_status": st,
                    "reason": "clean" if st == "pass" else "UVM_ERROR=1 > 0",
                    "flaky": False,
                    "attempts": [{"try": 1, "duration_s": 2.5 + idx, "wave": False}],
                }
            ],
            partial=(rid == "R3"),
        )

    # Also add an active (running) unjudged run R4
    _write_plan_file(
        root,
        "R4",
        t0 + timedelta(hours=3),
        jobs=[{"job_id": "burst__1"}],
    )
    _write(
        run_dir(root, "R4") / "burst__1" / "try1" / "job.facts",
        (
            "schema=1\ngenerator=solouvm 0.1.0\nkind=job\nrun_id=R4\n"
            "job_id=burst__1\ntry=1\nhost=box\npid=99\ntimeout_impl=builtin\n"
            "started_at=2026-11-18T11:00:00+00:00\nstate=running\n"
        ),
    )

    hist = list_history(root)
    assert [h["run_id"] for h in hist] == ["R4", "R3", "R2", "R1"]
    assert hist[0]["status"] == "running"
    assert hist[0]["total"] == 1
    assert hist[0]["passed"] is None
    assert hist[1]["status"] == "partial"
    assert hist[1]["partial"] is True
    assert hist[2]["status"] == "pass"
    assert hist[2]["dirty"] is True
    assert hist[3]["status"] == "fail"
    assert len(list_history(root, limit=2)) == 2

    ch = case_history(root, "burst")
    assert [c["run_id"] for c in ch] == ["R3", "R2", "R1"]
    assert all(c["flaky"] is True for c in ch)
    # Even with limit=1, historical flaky status is preserved
    ch_lim = case_history(root, "burst", limit=1)
    assert len(ch_lim) == 1
    assert ch_lim[0]["flaky"] is True


def test_case_historical_medians_cache_and_fallback(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    t0 = datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc)

    # Run 1 via stats cache
    _write_plan_file(root, "R1", t0)
    record_run_stats(root, "R1", {"burst": {"sim_end_ns": [1000.0], "log_lines": [100]}})

    # Run 2 via raw results.json + sim.log fallback (no cache entry for R2)
    _write_plan_file(root, "R2", t0 + timedelta(hours=1))
    log2_rel = ".solouvm/runs/R2/burst__2/try1/sim.log"
    _write(
        root / log2_rel,
        "line 1\n"
        "UVM_INFO a.sv(1) @ 3000ns: reporter [TEST_DONE] done\n"
        + "\n".join(f"noise {i}" for i in range(198))
        + "\n",
    )
    _write_results_file(
        root,
        "R2",
        t0 + timedelta(hours=1),
        [
            {
                "job_id": "burst__2",
                "case": "burst",
                "seed": 2,
                "status": "pass",
                "attempts": [{"try": 1, "status": "pass", "duration_s": 1.0, "log": log2_rel}],
            }
        ],
    )

    # Run 3 (to be excluded)
    _write_plan_file(root, "R3", t0 + timedelta(hours=2))
    record_run_stats(root, "R3", {"burst": {"sim_end_ns": [999999.0], "log_lines": [999999]}})

    med_end, med_lines = case_historical_medians(
        root, "burst", exclude_run_id="R3", simulator="fake"
    )
    assert med_end == 2000.0  # median([1000.0, 3000.0])
    assert med_lines == 150.0  # median([100, 200])

    assert case_historical_medians(root, "unknown_case") == (None, None)


@pytest.mark.parametrize("level", [".solouvm", ".solouvm/build", ".solouvm/build/default"])
def test_prune_skips_linked_build_ancestors(tmp_path: Path, level: str) -> None:
    root = tmp_path / "project"
    link = root / level
    link.parent.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    link.symlink_to(external, target_is_directory=True)
    marker = _write(root / ".solouvm/build/default/fake/key/important.txt", "keep")
    assert prune_history(root, keep=0)["removed_builds"] == []
    assert marker.read_text() == "keep"


def test_prune_protects_build_when_run_becomes_active(tmp_path: Path) -> None:
    directory = _write_plan_file(tmp_path, "R1", datetime.now(timezone.utc))
    marker = _write(tmp_path / ".solouvm/build/default/fake/111111111111/.ok", "")
    states = iter([False, True])
    result = prune_history(tmp_path, keep=0, remote_run_active=lambda run: next(states))
    assert result["kept_runs"] == ["R1"]
    assert result["removed_builds"] == []
    assert directory.exists() and marker.exists()


def test_clean_rejects_linked_run_history(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    external = tmp_path / "external"
    directory = _write_plan_file(external, "R1", datetime.now(timezone.utc))
    runs_dir(root).parent.mkdir(parents=True, exist_ok=True)
    runs_dir(root).symlink_to(runs_dir(external), target_is_directory=True)
    config = load_config(root)
    assert not prune_history(root, keep=0)["removed_runs"]
    with pytest.raises(ConfigError, match="symlinked history"):
        clean_project(config=config, provider=get_provider(config), run_id="R1")
    assert directory.exists()


@pytest.mark.parametrize("explicit", [True, False])
def test_clean_does_not_delete_remote_namesake_of_local_run(tmp_path: Path, explicit: bool) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    config = load_config(root)
    config.history.keep = 0
    remote = tmp_path / "remote"
    marker = _write(remote / ".solouvm/runs/R1/sentinel", "keep")
    build = ".solouvm/build/default/fake/111111111111/.ok"
    _write(root / build, "")
    _write(remote / build, "")
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    clean_project(config=config, provider=provider, run_id="R1" if explicit else None)
    assert not directory.exists()
    assert marker.exists()
    if not explicit:
        assert not (root / build).exists()
    assert (remote / build).exists()


def test_clean_unknown_provider_keeps_history(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    path = directory / "plan.json"
    payload = json.loads(path.read_text())
    payload["provider"] = "retired"
    _write(path, json.dumps(payload))
    config = load_config(root)
    with pytest.raises(ConfigError, match="retired"):
        clean_project(config=config, provider=get_provider(config), run_id="R1")
    for preview in (True, False):
        with pytest.raises(ConfigError, match="retired"):
            clean_project(
                config=config, provider=get_provider(config), all_files=True, dry_run=preview
            )
    assert directory.exists()
    clean_project(config=config, provider=get_provider(config), all_files=True, local_only=True)
    assert not directory.exists()


def test_clean_orphan_build_is_local_only(tmp_path: Path) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    directory = ".solouvm/build/default/fake/111111111111"
    local_marker = _write(root / directory / ".ok", "")
    remote_marker = _write(remote / directory / ".ok", "")
    config = load_config(root)
    preview = clean_project(config=config, provider=provider, dry_run=True)
    assert preview["would_remove"] == [directory]
    assert local_marker.is_file() and remote_marker.is_file()
    clean_project(config=config, provider=provider)
    assert not local_marker.exists()
    assert remote_marker.is_file()


@pytest.mark.parametrize("mode", ["prune", "run", "all"])
def test_remote_cleanup_disconnect_is_retryable(tmp_path: Path, mode: str) -> None:
    class RemoteTransport(LocalTransport):
        offline = True

        def rm_tree(self, path: str) -> None:
            if self.offline:
                raise InfraError("SSH disconnected")
            super().rm_tree(path)

    root = _make_project(tmp_path)
    config = load_config(root)
    config.history.keep = 0
    remote = tmp_path / "remote"
    transport = RemoteTransport(remote)
    provider = Provider("remote", transport, MakeLauncher(), NoneSync())
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    plan = directory / "plan.json"
    _write(plan, json.dumps({**json.loads(plan.read_text()), "provider": "remote"}))
    update_latest_link(root, "R1")
    marker = _write(remote / ".solouvm/runs/R1/marker", "data")
    args = {"run_id": "R1" if mode == "run" else None, "all_files": mode == "all"}
    preview = clean_project(config=config, provider=provider, dry_run=True, **args)
    assert preview["removed"] == []
    assert preview["would_remove"] == [".solouvm" if mode == "all" else ".solouvm/runs/R1"]
    with pytest.raises(InfraError, match="disconnected"):
        clean_project(config=config, provider=provider, **args)
    assert plan.is_file() and marker.is_file()
    assert (runs_dir(root) / "latest").resolve() == directory.resolve()
    transport.offline = False
    clean_project(config=config, provider=provider, **args)
    assert not marker.exists() and not directory.exists()


def test_clean_all_checks_remote_after_switch_to_local(tmp_path: Path, monkeypatch) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    local = get_provider(config)
    remote = tmp_path / "remote"
    owner = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    monkeypatch.setattr("solouvm.pipeline.get_provider", lambda config, name: owner)
    plan = _write_plan_file(root, "R1", datetime.now(timezone.utc)) / "plan.json"
    _write(plan, json.dumps({**json.loads(plan.read_text()), "provider": "remote"}))
    facts = _write(
        remote / ".solouvm/runs/R1/burst__1/try1/job.facts",
        "schema=1\ngenerator=solouvm 0.1.0\nkind=job\nrun_id=R1\n"
        "job_id=burst__1\ntry=1\nhost=box\npid=99\ntimeout_impl=builtin\n"
        "started_at=2026-11-18T11:00:00+00:00\nstate=running\n",
    )
    for preview in (True, False):
        with pytest.raises(RunActiveError):
            clean_project(config=config, provider=local, all_files=True, dry_run=preview)
        assert plan.is_file()
    clean_project(config=config, provider=local, all_files=True, local_only=True)
    assert facts.exists() and not plan.exists()


def test_clean_all_checks_remote_without_local_history(tmp_path: Path) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    facts = _write(
        remote / ".solouvm/runs/R1/burst__1/try1/job.facts",
        "schema=1\ngenerator=solouvm 0.1.0\nkind=job\nrun_id=R1\n"
        "job_id=burst__1\ntry=1\nhost=box\npid=99\ntimeout_impl=builtin\n"
        "started_at=2026-11-18T11:00:00+00:00\nstate=running\n",
    )
    clean_project(config=config, provider=provider, all_files=True, local_only=True)
    assert not directory.exists()
    for preview in (True, False):
        with pytest.raises(RunActiveError):
            clean_project(config=config, provider=provider, all_files=True, dry_run=preview)
        assert facts.is_file()
    _write(remote / ".solouvm/runs/R1/launch.done", "")
    clean_project(config=config, provider=provider, all_files=True)
    assert not facts.exists()


@pytest.mark.parametrize("all_files,local_only", [(False, False), (False, True), (True, True)])
def test_clean_protects_local_launch_before_first_job(
    tmp_path: Path, all_files: bool, local_only: bool
) -> None:
    root = _make_project(tmp_path)
    config = load_config(root)
    config.history.keep = 0
    provider = get_provider(config)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    marker = _write(root / ".solouvm/build/default/fake/111111111111/.ok", "")
    options = {"all_files": all_files, "local_only": local_only}
    with subprocess.Popen(["sleep", "60"], start_new_session=True) as process:
        try:
            host = socket.gethostname().split(".")[0]
            _write(directory / "launch.pid", f"{host} {process.pid}\n")
            for preview in (True, False):
                if all_files:
                    with pytest.raises(RunActiveError):
                        clean_project(config=config, provider=provider, dry_run=preview, **options)
                else:
                    result = clean_project(
                        config=config, provider=provider, dry_run=preview, **options
                    )
                    assert result["kept_runs"] == ["R1"]
                    assert result.get("would_remove", result["removed"]) == []
                assert directory.exists() and marker.exists() and process.poll() is None
        finally:
            process.terminate()
    clean_project(config=config, provider=provider, **options)
    assert not directory.exists() and not marker.exists()


@pytest.mark.parametrize("record", ["", "box", "box 0", "box invalid"])
def test_clean_all_preserves_unfinished_launch(tmp_path: Path, record: str) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    pid = _write(remote / ".solouvm/runs/R1/launch.pid", record)
    for preview in (True, False):
        with pytest.raises(InfraError, match=r"launch\.pid"):
            clean_project(config=config, provider=provider, all_files=True, dry_run=preview)
        assert pid.is_file()
    _write(pid.parent / "launch.done", "")
    clean_project(config=config, provider=provider, all_files=True)
    assert not pid.exists()


@pytest.mark.parametrize("mode", ["all", "run", "prune"])
def test_clean_aborts_on_remote_pid_probe_failure(tmp_path: Path, mode: str) -> None:
    class RemoteTransport(LocalTransport):
        def exec(self, argv, **kwargs):
            if argv[:2] == ["sh", "-c"] and "kill -0" in argv[2]:
                return 255
            return super().exec(argv, **kwargs)

    root = _make_project(tmp_path)
    config = load_config(root)
    config.history.keep = 0
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    plan = _write_plan_file(root, "R1", datetime.now(timezone.utc)) / "plan.json"
    _write(plan, json.dumps({**json.loads(plan.read_text()), "provider": "remote"}))
    pid = _write(remote / ".solouvm/runs/R1/launch.pid", "box 12345")
    marker = _write(remote / ".solouvm/build/default/fake/111111111111/.ok", "")
    for preview in (True, False):
        with pytest.raises(InfraError, match="255"):
            clean_project(
                config=config,
                provider=provider,
                all_files=mode == "all",
                run_id="R1" if mode == "run" else None,
                dry_run=preview,
            )
        assert plan.is_file() and pid.is_file() and marker.is_file()


@pytest.mark.parametrize("explicit", [True, False])
@pytest.mark.parametrize("retained_owner", ["local", "remote", "other"])
def test_same_cache_path_on_distinct_hosts(
    tmp_path: Path, monkeypatch, explicit: bool, retained_owner: str
) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    config.history.keep = 1
    owners = {"local": get_provider(config)}
    for name in ("remote", "other"):
        owners[name] = Provider(name, RemoteTransport(tmp_path / name), MakeLauncher(), NoneSync())
    monkeypatch.setattr("solouvm.pipeline.get_provider", lambda config, name: owners[name])
    now = datetime.now(timezone.utc)
    for index, name in enumerate(("remote", retained_owner)):
        plan = _write_plan_file(root, f"R{index}", now + timedelta(days=index)) / "plan.json"
        payload = json.loads(plan.read_text())
        payload.update(provider=name, build_reuse={"default": "a" * 32})
        _write(plan, json.dumps(payload))
    build = ".solouvm/build/default/fake/111111111111"
    local = _write(root / build / ".ok", "")
    remote = _write(tmp_path / "remote" / build / ".ok", "")
    other = _write(tmp_path / "other" / build / ".ok", "")
    for preview in (True, False):
        result = clean_project(
            config=config,
            provider=owners["remote"],
            run_id="R0" if explicit else None,
            dry_run=preview,
        )
        if preview:
            assert (build in result["would_remove"]) == (retained_owner != "remote")
            assert remote.exists()
        assert local.exists() and other.exists()
    assert remote.exists() == (retained_owner == "remote")
    assert not run_dir(root, "R0").exists() and run_dir(root, "R1").exists()


@pytest.mark.parametrize(
    "second_opts", [("-p2223",), ("-o", "Port=2223"), ("-oPort 2223",), ("-Cp2223",)]
)
def test_prune_separates_ssh_ports(tmp_path: Path, monkeypatch, second_opts) -> None:
    root = _make_project(tmp_path)
    config = load_config(root)
    config.history.keep = 0
    owners = {}
    now = datetime.now(timezone.utc)
    builds = [f".solouvm/build/default/fake/{index:012d}" for index in range(2)]
    for index, options in enumerate((("-Cp2222",), second_opts)):
        name = f"remote{index}"
        transport = SshTransport("localhost", "/work", ssh_opts=options)
        local = LocalTransport(tmp_path / name)
        for method in ("exec", "exists", "read_many", "rm_tree", "exec_output"):
            monkeypatch.setattr(transport, method, getattr(local, method))
        owners[name] = Provider(name, transport, MakeLauncher(), NoneSync())
        directory = _write_plan_file(
            root, f"R{index}", now - timedelta(days=index), builds={"default": f"{index:012d}"}
        )
        plan = directory / "plan.json"
        _write(plan, json.dumps({**json.loads(plan.read_text()), "provider": name}))
        _write(tmp_path / name / f".solouvm/runs/R{index}/launch.done", "")
        _write(tmp_path / name / builds[index] / ".ok", "")
    unrelated = _write(tmp_path / "remote0" / builds[1] / ".ok", "keep")
    monkeypatch.setattr("solouvm.pipeline.get_provider", lambda config, name: owners[name])
    preview = clean_project(config=config, provider=owners["remote0"], dry_run=True)
    assert set(builds).issubset(preview["would_remove"])
    assert all((tmp_path / f"remote{index}" / path).exists() for index, path in enumerate(builds))
    clean_project(config=config, provider=owners["remote0"])
    assert unrelated.read_text() == "keep"
    assert not any(
        (tmp_path / f"remote{index}" / path).exists() for index, path in enumerate(builds)
    )


@pytest.mark.parametrize("local_copy", [True, False])
@pytest.mark.parametrize("reference", ["none", "plan", "published"])
def test_prune_remote_builds(tmp_path: Path, reference: str, local_copy: bool) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    retained = reference == "plan"
    config.history.keep = int(retained)
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    now = datetime.now(timezone.utc)
    for index in range(1 + int(retained)):
        plan = _write_plan_file(root, f"R{index}", now + timedelta(days=index)) / "plan.json"
        payload = json.loads(plan.read_text())
        payload.update(provider="remote", lib_builds={"default": {"alpha": "abcdef"}})
        _write(plan, json.dumps(payload))
    main = ".solouvm/build/default/fake/111111111111"
    library = ".solouvm/build/libs/alpha/default/fake/abcdef"
    marker = _write(remote / main / ".ok", "")
    _write(remote / main / ".libs-ready", f"{library}\tsignature\n")
    filelist = _write(remote / library / "filelist.f", "")
    if local_copy:
        _write(root / library / "filelist.f", "")
    orphan = _write(remote / ".solouvm/build/default/fake/unowned/.ok", "")
    if reference == "published":
        _write(orphan.parent / ".libs-ready", f"{library}\tsignature\n")
    preview = clean_project(config=config, provider=provider, dry_run=True)
    expected = [".solouvm/runs/R0"]
    if not retained:
        expected.append(main)
    if reference == "none":
        expected.append(library)
    assert sorted(preview["would_remove"]) == sorted(expected)
    assert marker.exists() and filelist.exists()
    result = clean_project(config=config, provider=provider)
    assert sorted(result["removed_builds"]) == [
        path.removeprefix(".solouvm/build/") for path in expected[1:]
    ]
    assert marker.exists() == retained
    assert filelist.exists() == (reference != "none")
    assert (root / library).exists() == (local_copy and reference != "none")
    assert orphan.exists()
    assert not run_dir(root, "R0").exists()


@pytest.mark.parametrize("location", ["missing", "local", "remote", "both"])
def test_clean_run_reports_only_existing_builds(tmp_path: Path, location: str) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    plan = _write_plan_file(root, "R1", datetime.now(timezone.utc)) / "plan.json"
    payload = json.loads(plan.read_text())
    payload.update(provider="remote", build_reuse={"default": "a" * 32})
    _write(plan, json.dumps(payload))
    build = ".solouvm/build/default/fake/111111111111"
    _write(remote / ".solouvm/runs/R1/marker", "")
    if location in ("local", "both"):
        _write(root / build / ".ok", "")
    if location in ("remote", "both"):
        _write(remote / build / ".ok", "")
    expected = [".solouvm/runs/R1"]
    if location != "missing":
        expected.insert(0, build)
    preview = clean_project(config=config, provider=provider, run_id="R1", dry_run=True)
    assert preview["would_remove"] == expected
    result = clean_project(config=config, provider=provider, run_id="R1")
    assert result["removed"] == expected
    assert not (root / build).exists() and not (remote / build).exists()


@pytest.mark.parametrize("activity", [".lock", ".guard.lock", "/.users/host.123"])
def test_clean_all_checks_previous_provider_build(
    tmp_path: Path, monkeypatch, activity: str
) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    local = get_provider(config)
    remote = tmp_path / "remote"
    owner = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    monkeypatch.setattr("solouvm.pipeline.get_provider", lambda config, name: owner)
    plan = _write_plan_file(root, "R1", datetime.now(timezone.utc)) / "plan.json"
    payload = json.loads(plan.read_text())
    payload.update(provider="remote", build_reuse={"default": "a" * 32})
    _write(plan, json.dumps(payload))
    _write(remote / ".solouvm/runs/R1/launch.done", "")
    lock = remote / f".solouvm/build/default/fake/111111111111{activity}"
    lock.mkdir(parents=True)
    for preview in (True, False):
        with pytest.raises(RunActiveError):
            clean_project(config=config, provider=local, all_files=True, dry_run=preview)
        assert plan.is_file() and lock.exists()
    lock.rmdir()
    clean_project(config=config, provider=local, all_files=True)
    assert not plan.exists()


@pytest.mark.parametrize("shared", [True, False])
def test_clean_preview_tracks_uvm_references(tmp_path: Path, shared: bool) -> None:
    root = _make_project(tmp_path)
    config = load_config(root)
    provider = get_provider(config)
    cache = ".solouvm/build/libs/uvm/default/vcs/abcdef"
    main = ".solouvm/build/default/vcs/old"
    setup = f"uvm : {root / cache}/.work/compiled\n"
    _write(root / cache / ".ok", "")
    _write(root / main / ".ok", "")
    _write(root / main / "synopsys_sim.setup", setup)
    if shared:
        retained = root / ".solouvm/build/default/vcs/retained"
        _write(retained / "synopsys_sim.setup", setup)
        retained.with_suffix(".lock").mkdir()
    preview = clean_project(config=config, provider=provider, dry_run=True)
    assert preview["would_remove"] == ([main] if shared else [main, cache])
    assert (root / main).exists() and (root / cache).exists()
    clean_project(config=config, provider=provider)
    assert not (root / main).exists()
    assert (root / cache).exists() == shared


def test_partial_prune_repairs_latest_and_stats(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    now = datetime.now(timezone.utc)
    for index, run in enumerate(("R1", "R2", "R3")):
        _write_plan_file(root, run, now - timedelta(days=index))
        record_run_stats(root, run, {})
    update_latest_link(root, "R1")

    def disconnect(run: str) -> None:
        if run == "R2":
            raise InfraError("SSH disconnected")

    with pytest.raises(InfraError, match="disconnected"):
        prune_history(root, keep=0, remove_remote_run=disconnect)
    latest = runs_dir(root) / "latest"
    assert latest.resolve() == run_dir(root, "R2").resolve()
    stats = root / ".solouvm/cache/run_stats.json"
    assert set(json.loads(stats.read_text())["simulators"]["fake"]) == {"R2", "R3"}
    assert prune_history(root, keep=0)["removed_runs"] == ["R2", "R3"]
    assert not latest.is_symlink()


def test_clean_rejects_mismatched_plan(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    directory.rename(run_dir(root, "R2"))
    config = load_config(root)
    config.history.keep = 0
    for run in ("R2", None):
        with pytest.raises(ConfigError, match="does not match"):
            clean_project(config=config, provider=get_provider(config), run_id=run)
    assert run_dir(root, "R2").is_dir()


def test_clean_preview_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _make_project(tmp_path)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    _write(root / "hooks/pre_main_hook.py", 'def hook(ctx): (ctx.root / "touched").touch()\n')
    command = ["-c", str(root), "clean", "--run", "R1", "--dry-run"]
    assert main(command) == 0
    assert ".solouvm/runs/R1" in capsys.readouterr().out
    assert main([*command, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["dry_run"] and data["would_remove"] == [".solouvm/runs/R1"]
    assert data["removed"] == []
    assert (directory / "plan.json").is_file()
    assert not (root / "touched").exists()


def test_clean_conflicting_modes_preserve_history(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    config = load_config(root)
    with pytest.raises(ConfigError, match="only one"):
        clean_project(config=config, provider=get_provider(config), run_id="R1", all_files=True)
    assert directory.exists()


def test_history_isolates_incomplete_launch(tmp_path: Path, capsys) -> None:
    root = _make_project(tmp_path)
    now = datetime.now(timezone.utc)
    _write_plan_file(root, "R1", now)
    directory = _write_plan_file(root, "R2", now + timedelta(days=1))
    _write(directory / "launch.pid", "")
    for command in ("history", "status"):
        assert main(["-c", str(root), command, "--json"]) == 0
        entries = json.loads(capsys.readouterr().out)["data"]["runs"]
        assert {row["run_id"]: row["status"] for row in entries} == {
            "R1": "pending",
            "R2": "unknown",
        }
    config = load_config(root)
    with pytest.raises(InfraError, match=r"launch\.pid"):
        clean_project(config=config, provider=get_provider(config), all_files=True)
    assert directory.exists()


@pytest.mark.parametrize("initial", ["one\n", "one\ntwo\nthree\nfour\n"])
@pytest.mark.parametrize("window", [{"lines_range": (2, 3)}, {"around": 2, "context": 0}])
def test_follow_respects_log_window(tmp_path: Path, monkeypatch, initial, window) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    log = _write(build / "build.log", initial)
    _write(build / "job.facts", "")
    config = load_config(root)
    provider = get_provider(config)
    read_lines = provider.transport.read_lines

    def growing_log(path, **kwargs):
        if path.endswith("job.facts"):
            _write(log, "one\ntwo\nthree\nfour\n")
        yield from read_lines(path, **kwargs)

    emitted = []
    monkeypatch.setattr(provider.transport, "read_lines", growing_log)
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    result = read_job_log(
        config=config, provider=provider, run_id="R1", build_mode="default", follow=True, **window
    )
    expected = ["two", "three"] if "lines_range" in window else ["two"]
    assert emitted == expected
    assert [row["text"] for row in result["lines"]] == expected


@pytest.mark.parametrize("tail", [0, 1])
@pytest.mark.parametrize("limit", [0, 1])
def test_follow_counts_new_lines_after_tail(tmp_path: Path, monkeypatch, tail, limit) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    log = _write(build / "build.log", "first\nold\n")
    _write(build / "job.facts", "")
    config = load_config(root)
    provider = get_provider(config)
    read_lines = provider.transport.read_lines

    def growing_log(path, **kwargs):
        if path.endswith("job.facts"):
            _write(log, "first\nold\nnew1\nnew2\n")
        yield from read_lines(path, **kwargs)

    emitted = []
    monkeypatch.setattr(provider.transport, "read_lines", growing_log)
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    result = read_job_log(
        config=config,
        provider=provider,
        run_id="R1",
        build_mode="default",
        follow=True,
        tail=tail,
        limit=limit,
    )
    expected = ["old"] * tail + ["new1", "new2"]
    assert emitted == expected
    assert result["total"] == len(expected)
    assert [row["text"] for row in result["lines"]] == expected[: limit or None]
    if limit:
        assert result["truncated"]["omitted"] == len(expected) - limit


@pytest.mark.parametrize(
    "args",
    [
        ["--lines", "2-1"],
        ["--lines", "0-2"],
        ["--lines", "²-3"],
        ["--around", "0"],
        ["--around", "1", "--context", "-1"],
        ["--tail", "9999999999999999999999"],
        ["--lines", "1-1", "--around", "3"],
    ],
)
def test_log_rejects_invalid_windows(tmp_path: Path, capsys, args) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    _write(root / ".solouvm/build/default/fake/111111111111/build.log", "abc\n")
    assert main(["-c", str(root), "log", "--build", "default", "--json", *args]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] in {"CFG_INVALID", "ARG_CONFLICT"}


@pytest.mark.parametrize("grep", [None, "ERROR"])
def test_follow_waits_for_partially_written_line(tmp_path: Path, monkeypatch, grep) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    log = _write(build / "build.log", "ERR")
    _write(build / "job.facts", "")
    config = load_config(root)
    provider = get_provider(config)
    read_lines = provider.transport.read_lines

    def finishing_log(path, **kwargs):
        if path.endswith("job.facts"):
            _write(log, "ERROR bad\nend\n")
        yield from read_lines(path, **kwargs)

    emitted = []
    monkeypatch.setattr(provider.transport, "read_lines", finishing_log)
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    result = read_job_log(
        config=config,
        provider=provider,
        run_id="R1",
        build_mode="default",
        follow=True,
        grep=grep,
    )
    expected = ["ERROR bad"] if grep else ["ERROR bad", "end"]
    assert emitted == expected
    assert [row["text"] for row in result["lines"]] == expected
    assert result["total"] == len(expected)


def test_follow_keeps_terminated_line_without_trailing_newline(tmp_path: Path, monkeypatch) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    log = _write(build / "build.log", "ERROR bad\npartial")
    _write(build / "job.facts", "")
    config = load_config(root)
    provider = get_provider(config)
    read_lines = provider.transport.read_lines

    def growing_log(path, **kwargs):
        if path.endswith("job.facts"):
            _write(log, "ERROR bad\npartial tail\nlast")
        yield from read_lines(path, **kwargs)

    emitted = []
    monkeypatch.setattr(provider.transport, "read_lines", growing_log)
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    result = read_job_log(
        config=config, provider=provider, run_id="R1", build_mode="default", follow=True
    )
    assert emitted == ["ERROR bad", "partial tail", "last"]
    assert [row["line"] for row in result["lines"]] == [1, 2, 3]


def test_follow_handles_append_between_reads(tmp_path: Path, monkeypatch) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    log = _write(build / "build.log", "old\nERR")
    _write(build / "job.facts", "")
    config = load_config(root)
    provider = get_provider(config)
    read_lines = provider.transport.read_lines

    def growing_log(path, **kwargs):
        yield from read_lines(path, **kwargs)
        if path.endswith("build.log") and kwargs.get("lines") is None:
            with log.open("a") as handle:
                handle.write("OR bad\n")

    monkeypatch.setattr(provider.transport, "read_lines", growing_log)
    result = read_job_log(
        config=config,
        provider=provider,
        run_id="R1",
        build_mode="default",
        follow=True,
        grep="ERROR",
        tail=0,
    )
    assert result["lines"] == [{"line": 2, "text": "ERROR bad"}]


def test_follow_flushes_partial_line_when_job_finished(tmp_path: Path, monkeypatch) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    _write(build / "build.log", "ERR")
    _write(build / "job.facts", "")
    config = load_config(root)
    emitted = []
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    result = read_job_log(
        config=config,
        provider=get_provider(config),
        run_id="R1",
        build_mode="default",
        follow=True,
    )
    assert emitted == ["ERR"]
    assert result["total"] == 1


def test_log_grep_repetition_overflow_reports_config_error(tmp_path: Path, capsys) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    _write(root / ".solouvm/build/default/fake/111111111111/build.log", "abc\n")
    assert (
        main(
            [
                "-c",
                str(root),
                "log",
                "--build",
                "default",
                "--grep",
                "a{4294967296}",
                "--json",
            ]
        )
        == 2
    )
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CFG_INVALID"
    assert "repetition number is too large" in error["message"]


def test_build_log_more_command_replays_filters(tmp_path: Path, capsys) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    _write(root / ".solouvm/build/default/fake/111111111111/build.log", "old\nhit 1\nhit 2\n")
    prefix = ["-c", str(root)]
    args = ["log", "--build", "default", "--grep", "hit [12]", "--limit", "1", "--json"]
    assert main([*prefix, *args]) == 0
    more = shlex.split(json.loads(capsys.readouterr().out)["truncated"]["more"])
    assert main([*prefix, *more[1:], "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)["data"]["lines"]
    assert [row["text"] for row in rows] == ["hit 1", "hit 2"]


@pytest.mark.parametrize("tail", [0, 1, None])
def test_follow_limits_initial_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: int | None
) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    _write(root / ".solouvm/build/default/fake/111111111111/build.log", "first\nsecond\nthird\n")
    config = load_config(root)
    emitted = []
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    result = read_job_log(
        config=config,
        provider=get_provider(config),
        run_id="R1",
        build_mode="default",
        tail=tail,
        follow=True,
        limit=1,
    )
    expected = ["first", "second", "third"] if tail is None else ["third"] * tail
    assert emitted == expected
    assert result["total"] == len(expected)
    assert [row["text"] for row in result["lines"]] == expected[:1]
    if tail is None:
        assert result["truncated"]["omitted"] == 2


def test_prune_history_keeps_active_and_referenced_builds(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    t0 = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)

    # Create 3 runs referencing builds: R1->k_old, R2->k_shared, R3->k_shared
    _write_plan_file(root, "R1", t0, builds={"default": "k_old"})
    _write_plan_file(root, "R2", t0 + timedelta(hours=1), builds={"default": "k_shared"})
    _write_plan_file(root, "R3", t0 + timedelta(hours=2), builds={"default": "k_shared"})
    # Plus an older run R0 that is STILL active (running)
    _write_plan_file(root, "R0", t0 - timedelta(hours=1), builds={"default": "k_active"})
    _write(
        run_dir(root, "R0") / "smoke__1" / "try1" / "job.facts",
        (
            "schema=1\ngenerator=solouvm 0.1.0\nkind=job\nrun_id=R0\n"
            "job_id=smoke__1\ntry=1\nhost=box\npid=11\ntimeout_impl=builtin\n"
            "started_at=2026-11-18T09:00:00+00:00\nstate=running\n"
        ),
    )

    for key in ("k_old", "k_shared", "k_active", "k_orphan"):
        bdir = root / ".solouvm" / "build" / "default" / "fake" / key
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / ".ok").write_text("", encoding="utf-8")

    update_latest_link(root, "R1")

    # Dry run keep=2 -> keeps R3, R2, and active R0; removes R1 and k_old, k_orphan
    preview = prune_history(root, keep=2, dry_run=True)
    assert preview["kept_runs"] == ["R3", "R2", "R0"]
    assert preview["removed_runs"] == ["R1"]
    assert preview["removed_builds"] == ["default/fake/k_old", "default/fake/k_orphan"]
    assert run_dir(root, "R1").exists()

    # Actual deletion
    res = prune_history(root, keep=2)
    assert res == preview
    assert not run_dir(root, "R1").exists()
    assert run_dir(root, "R0").exists()
    assert run_dir(root, "R2").exists()
    assert run_dir(root, "R3").exists()
    assert not (root / ".solouvm" / "build" / "default" / "fake" / "k_old").exists()
    assert not (root / ".solouvm" / "build" / "default" / "fake" / "k_orphan").exists()
    assert (root / ".solouvm" / "build" / "default" / "fake" / "k_shared").exists()
    assert (root / ".solouvm" / "build" / "default" / "fake" / "k_active").exists()
    # latest symlink updated because R1 was removed
    assert resolve_run_id(root, "latest") == "R3"


def test_history_clean_protects_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path)
    _write(
        root / "solouvm.local.py",
        "LOCAL = {'history': {'keep': 1}, 'gates': {'pr': {'baseline': 'pinned'}}}\n",
    )
    stamp = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
    pinned = _write_plan_file(root, "pinned", stamp, builds={"default": "pinned_build"})
    env_only = _write_plan_file(root, "env_only", stamp + timedelta(hours=1))
    newest = _write_plan_file(root, "newest", stamp + timedelta(hours=2))
    build = _write(root / ".solouvm/build/default/fake/pinned_build/.ok", "")
    monkeypatch.setenv("SOLOUVM_BASELINE_RUN", "env_only")
    assert main(["--json", "-c", str(root), "clean", "--local-only"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["kept_runs"] == ["newest", "pinned"]
    assert data["removed_runs"] == ["env_only"]
    assert pinned.is_dir() and newest.is_dir() and build.is_file()
    assert not env_only.exists()


def test_prune_keeps_run_while_compiling_before_first_job(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    _write_plan_file(tmp_path, "compiling", now, builds={"default": "k_build"})
    lock = tmp_path / ".solouvm" / "build" / "default" / "fake" / "k_build.lock"
    lock.mkdir(parents=True)

    assert prune_history(tmp_path, keep=0, dry_run=True)["kept_runs"] == ["compiling"]
    assert prune_history(tmp_path, keep=0)["removed_runs"] == []
    lock.rmdir()
    assert prune_history(tmp_path, keep=0)["removed_runs"] == ["compiling"]


def test_clean_passed_jobs_honors_retention_and_preserves_diagnostics(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _make_project(tmp_path)
    _write(root / "solouvm.local.py", 'LOCAL = {"history": {"keep": 3}}\n')
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    for age, run in enumerate(("active", "partial", "retained", "older")):
        date = now - timedelta(hours=age)
        pass_dir = f".solouvm/runs/{run}/pass__1"
        fail_dir = f".solouvm/runs/{run}/fail__1"
        jobs = [
            {
                "job_id": job_id,
                "case": case,
                "seed": 1,
                "build": "default",
                "params": {},
                "opts": [],
                "env": {},
                "timeout_s": 60,
                "retry": 0,
                "tags": [],
                "dir": directory,
            }
            for job_id, case, directory in (
                ("pass__1", "pass", pass_dir),
                ("fail__1", "fail", fail_dir),
            )
        ]
        _write_plan_file(root, run, date, jobs=jobs)
        attempts = []
        for number, status, wave in ((1, "fail", False), (2, "pass", False), (3, "pass", True)):
            attempt_dir = root / pass_dir / f"try{number}"
            for name in ("sim.log", "ucli.key", "wave.vcd"):
                _write(attempt_dir / name, "retention fixture\n")
            attempts.append(
                {
                    "try": number,
                    "status": status,
                    "wave": wave,
                    "log": f"{pass_dir}/try{number}/sim.log",
                }
            )
        _write(root / fail_dir / "try1/sim.log", "failed job\n")
        _write_results_file(
            root,
            run,
            date,
            [
                {"job_id": "pass__1", "status": "pass", "attempts": attempts},
                {
                    "job_id": "fail__1",
                    "status": "fail",
                    "attempts": [{"try": 1, "status": "pass", "log": f"{fail_dir}/try1/sim.log"}],
                },
            ],
            partial=run == "partial",
            simulator="fake",
        )

    _write(
        root / ".solouvm/runs/active/pass__1/try2/job.facts",
        "schema=1\ngenerator=solouvm 0.1.0\nkind=job\nrun_id=active\njob_id=pass__1\n"
        "try=2\nhost=box\npid=11\ntimeout_impl=builtin\nstarted_at=2026-11-29T00:00:00Z\nstate=running\n",
    )
    command = ["--json", "-c", str(root), "clean", "--passed-jobs", "--local-only"]
    retained = run_dir(root, "retained")
    successful = retained / "pass__1/try2"
    removed = [successful / "sim.log", successful / "ucli.key"]
    assert main([*command, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["would_remove"] == [
        path.relative_to(root).as_posix() for path in removed
    ]
    assert all(path.exists() for path in removed)
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["data"]["removed"] == [
        path.relative_to(root).as_posix() for path in removed
    ]
    assert all(not path.exists() for path in removed)
    assert all(
        (retained / name).is_file()
        for name in (
            "plan.json",
            "results.json",
            "pass__1/try1/sim.log",
            "pass__1/try2/wave.vcd",
            "pass__1/try3/sim.log",
            "fail__1/try1/sim.log",
        )
    )
    assert all(
        (run_dir(root, run) / "pass__1/try2/sim.log").is_file()
        for run in ("active", "partial", "older")
    )
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["data"]["removed"] == []
    _write(root / "solouvm.local.py", 'LOCAL = {"history": {"keep": 1}}\n')
    _write(successful / "sim.log", "now outside the retention window\n")
    assert main(command) == 0
    assert json.loads(capsys.readouterr().out)["data"]["removed"] == []
    assert (successful / "sim.log").is_file()


@pytest.mark.parametrize(
    "failure", ["disconnect", "remote-active", "local-error", "local-active", "linked", "new"]
)
def test_prune_cache_order_and_races(tmp_path: Path, monkeypatch, failure: str) -> None:
    now = datetime.now(timezone.utc)
    directory = _write_plan_file(tmp_path, "R1", now)
    plan = directory / "plan.json"
    payload = json.loads(plan.read_text())
    payload["lib_builds"] = {"default": {"alpha": "abcdef"}}
    _write(plan, json.dumps(payload))
    main = _write(tmp_path / ".solouvm/build/default/fake/111111111111/.ok", "")
    library = _write(tmp_path / ".solouvm/build/libs/alpha/default/fake/abcdef/filelist.f", "")
    events = []

    def remove_remote(run):
        assert plan.is_file() and main.exists() and library.exists()
        events.append(run)
        if failure == "disconnect":
            raise InfraError("offline")
        if failure == "remote-active":
            raise RunActiveError("busy")
        if failure == "local-error":

            def fail_remove(path):
                raise OSError("local failure")

            monkeypatch.setattr("solouvm.history.shutil.rmtree", fail_remove)
        if failure == "local-active":
            monkeypatch.setattr("solouvm.history.run_is_active", lambda path: True)
        if failure == "linked":
            outside = tmp_path / "outside"
            directory.rename(outside)
            directory.symlink_to(outside, target_is_directory=True)
        if failure == "new":
            other = _write_plan_file(tmp_path, "R2", now)
            _write(other / "plan.json", json.dumps(dict(payload, run_id="R2")))

    def prune_remote(expired, kept, preview):
        assert not directory.exists()
        assert (expired, kept, preview) == (["R1"], ["R2"], False)
        events.append("cache")
        return set()

    def prune():
        return prune_history(
            tmp_path, keep=0, remove_remote_run=remove_remote, prune_remote_builds=prune_remote
        )

    errors = {"disconnect": InfraError, "remote-active": RunActiveError, "local-error": OSError}
    if failure in errors:
        with pytest.raises(errors[failure]):
            prune()
    else:
        assert prune()["kept_runs"] == (["R2"] if failure == "new" else ["R1"])
    assert events == (["R1", "cache"] if failure == "new" else ["R1"])
    assert plan.exists() == (failure != "new")
    assert main.exists() and library.exists()


@pytest.mark.parametrize("level", [".solouvm", ".solouvm/runs"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_clean_all_rejects_symlink_before_scan(tmp_path: Path, monkeypatch, level, dry_run) -> None:
    root = _make_project(tmp_path)
    config = load_config(root)
    provider = get_provider(config)
    external = tmp_path / "external"
    directory = _write_plan_file(external, "R1", datetime.now(timezone.utc))
    link = root / level
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(external / level, target_is_directory=True)
    monkeypatch.setattr("solouvm.pipeline.run_is_active", lambda path: pytest.fail("scanned link"))
    with pytest.raises(ConfigError, match="symlinked history"):
        clean_project(config=config, provider=provider, all_files=True, dry_run=dry_run)
    assert directory.exists() and link.is_symlink()


@pytest.mark.parametrize("remote_run", [True, False])
def test_clean_prune_local_failure(tmp_path: Path, monkeypatch, remote_run: bool) -> None:
    import shutil

    class RemoteTransport(LocalTransport):
        pass

    root = _make_project(tmp_path)
    config = load_config(root)
    config.history.keep = 0
    remote = tmp_path / "remote"
    provider = Provider("remote", RemoteTransport(remote), MakeLauncher(), NoneSync())
    directory = _write_plan_file(root, "R1", datetime.now(timezone.utc))
    plan = directory / "plan.json"
    if remote_run:
        _write(plan, json.dumps({**json.loads(plan.read_text()), "provider": "remote"}))
    remote_plan = _write(remote / ".solouvm/runs/R1/plan.json", plan.read_text())
    cache = ".solouvm/build/default/fake/111111111111/.ok"
    markers = [_write(host / cache, "") for host in (root, remote)]
    remove = shutil.rmtree

    def fail_local(path, *args, **kwargs):
        if path == directory:
            assert remote_plan.exists() is not remote_run
            raise OSError("local failure")
        return remove(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail_local)
    with pytest.raises(OSError, match="local failure") as error:
        clean_project(config=config, provider=provider)
    assert (
        "remote run 'R1' already deleted, local cleanup pending" in str(error.value)
    ) is remote_run
    assert plan.exists() and all(marker.exists() for marker in markers)


def test_clean_passed_jobs_posix_guards(tmp_path: Path, monkeypatch) -> None:
    from pathlib import PureWindowsPath

    root = _make_project(tmp_path)
    config = load_config(root)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    rel = ".solouvm/runs/R1/pass__1/try1/sim.log"
    calls = []

    class RemoteTransport(LocalTransport):
        def exec(self, argv, **kwargs):
            calls.append(argv[4:])
            return 0

    remote = tmp_path / "remote"
    _write(remote / rel, "")
    provider = Provider("local", RemoteTransport(remote), MakeLauncher(), NoneSync())
    monkeypatch.setattr("solouvm.pipeline.passed_job_artifacts", lambda *a, **kw: {"R1": [rel]})
    monkeypatch.setattr("solouvm.pipeline.status_run", lambda **kw: {"active": False})
    monkeypatch.setattr(
        "solouvm.pipeline.Path", lambda path: PureWindowsPath(path) if path == rel else Path(path)
    )
    clean_project(config=config, provider=provider, passed_jobs=True)
    assert calls == [
        [
            rel,
            ".solouvm/runs/R1/pass__1/try1",
            ".solouvm/runs/R1/pass__1",
            ".solouvm/runs/R1",
            ".solouvm/runs",
            ".solouvm",
        ]
    ]


def test_follow_defers_line_on_ssh_probe_disconnect(tmp_path: Path, monkeypatch) -> None:
    root = _make_project(tmp_path)
    _write_plan_file(root, "R1", datetime.now(timezone.utc))
    build = root / ".solouvm/build/default/fake/111111111111"
    log = _write(build / "build.log", "first\npartial")
    _write(build / "job.facts", "")
    local = LocalTransport(root)
    ssh = SshTransport(host="stub", workdir="/work")
    emitted = []
    probes = []

    def disconnect(argv, **kwargs):
        probes.append(kwargs["op"])
        return subprocess.CompletedProcess(argv, 255, stdout="", stderr="offline")

    class WrappedTransport:
        exists = local.exists
        last_line_complete = ssh.last_line_complete

        def read_lines(self, path, **kwargs):
            if path.endswith("job.facts"):
                assert emitted == ["first"]
                _write(log, "first\npartial tail")
            yield from local.read_lines(path, **kwargs)

    monkeypatch.setattr(ssh, "_run", disconnect)
    monkeypatch.setattr("solouvm.ui.raw", lambda text, **kwargs: emitted.append(text))
    provider = Provider("local", WrappedTransport(), MakeLauncher(), NoneSync())
    read_job_log(
        config=load_config(root), provider=provider, run_id="R1", build_mode="default", follow=True
    )
    assert probes == ["last_line_complete"]
    assert emitted == ["first", "partial tail"]


def test_remove_build_cache_posix_guards(monkeypatch) -> None:
    from pathlib import PureWindowsPath
    from unittest.mock import Mock

    from solouvm import pipeline

    monkeypatch.setattr(pipeline, "Path", PureWindowsPath)
    transport = Mock()
    transport.exec.return_value = 0
    directory = ".solouvm/build/default/fake/111111111111"
    assert pipeline._remove_build_cache(transport, directory) == "present"
    assert transport.exec.call_args.args[0][4:] == [
        "remove",
        directory,
        ".solouvm/build/default/fake",
        ".solouvm/build/default",
        ".solouvm/build",
        ".solouvm",
        "--",
    ]


def test_concurrent_prune_fails_before_cache_removal(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace

    from solouvm.history import track_run_activity

    @track_run_activity
    def register(**kwargs):
        pytest.fail("run started during prune")

    plan = _write_plan_file(tmp_path, "R1", datetime.now(timezone.utc)) / "plan.json"
    cache = _write(tmp_path / ".solouvm/build/default/fake/111111111111/.ok", "keep")
    entered, release = Event(), Event()

    def pause(run):
        entered.set()
        assert release.wait(5)
        return True

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(prune_history, tmp_path, keep=0, remote_run_active=pause)
        try:
            assert entered.wait(5)
            with pytest.raises(ConfigError, match=r"history\.keep"):
                prune_history(tmp_path, keep=-1)
            with pytest.raises(RunActiveError, match="history prune"):
                prune_history(tmp_path, keep=0)
            with pytest.raises(RunActiveError, match="history prune"):
                register(config=SimpleNamespace(root=tmp_path), plan=SimpleNamespace(run_id="R2"))
            assert not run_dir(tmp_path, "R2").exists()
            assert plan.is_file() and cache.read_text() == "keep"
        finally:
            release.set()
        assert first.result()["kept_runs"] == ["R1"]
    assert cache.read_text() == "keep"
    assert prune_history(tmp_path, keep=0)["removed_runs"] == ["R1"]


def test_prune_missing_project(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    assert prune_history(missing, keep=0) == {
        "removed_runs": [],
        "removed_builds": [],
        "kept_runs": [],
    }
    assert not missing.exists()


def test_prune_waits_for_active_run_plan_before_reclaiming_caches(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import Mock

    from solouvm.history import track_run_activity

    now = datetime.now(timezone.utc)
    _write_plan_file(tmp_path, "R1", now)
    build = tmp_path / ".solouvm/build"
    shared = _write(build / "default/fake/111111111111/.ok", "shared")
    library = _write(build / "libs/fake/default/lib/key/filelist.f", "lib")
    registered, publish, published, finish = (Event() for _ in range(4))
    remote = Mock(return_value=set())

    @track_run_activity
    def generate(**kwargs):
        registered.set()
        assert publish.wait(5)
        _write_plan_file(tmp_path, "R2", now)
        published.set()
        assert finish.wait(5)

    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(
            generate, config=SimpleNamespace(root=tmp_path), plan=SimpleNamespace(run_id="R2")
        )
        try:
            assert registered.wait(5)
            directory = run_dir(tmp_path, "R2")
            assert (directory / ".controller").is_file()
            assert not (directory / "plan.json").exists()
            result = prune_history(tmp_path, keep=0, prune_remote_builds=remote)
            assert result == {"removed_runs": ["R1"], "kept_runs": ["R2"], "removed_builds": []}
            remote.assert_not_called()
            assert shared.is_file() and library.is_file()
            publish.set()
            assert published.wait(5)
            assert prune_history(tmp_path, keep=0)["removed_builds"] == [
                "libs/fake/default/lib/key"
            ]
            assert shared.is_file() and not library.exists()
        finally:
            publish.set()
            finish.set()
        run.result()
    assert prune_history(tmp_path, keep=0)["removed_builds"] == ["default/fake/111111111111"]
    assert not shared.exists()
