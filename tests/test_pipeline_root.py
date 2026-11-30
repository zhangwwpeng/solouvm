"""Regression tests for ``solouvm.pipeline._b_root`` SSH argv and path resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from solouvm.errors import InfraError
from solouvm.pipeline import _b_root
from solouvm.providers.transport_ssh import SshTransport


def test_b_root_ssh_argv_has_no_newlines_and_resolves_path(tmp_path: Path) -> None:
    captured: list[tuple[list[str], str]] = []

    class StubSshTransport:
        kind = "ssh"
        workdir = "/w/proj"

        def exec_output(self, argv: list[str], *, cwd: str = ".", check: bool = False) -> tuple[int, str]:
            captured.append((list(argv), cwd))
            return 0, "/r/real\n"

    config = SimpleNamespace(root=tmp_path)
    provider = SimpleNamespace(transport=StubSshTransport())

    resolved = _b_root(config, provider)
    assert resolved == "/r/real"
    assert len(captured) == 1

    argv, cwd = captured[0]
    assert cwd == "/"
    assert argv[:2] == ["sh", "-c"]
    assert len(argv) == 5
    assert argv[-2:] == ["solouvm", "/w/proj"]
    assert all("\n" not in str(part) and "\r" not in str(part) for part in argv)

    remote_cmd = SshTransport(host="h", workdir="/w/proj")._remote_cd_cmd(argv, cwd=cwd)
    assert remote_cmd.startswith("cd / && sh -c ")


class _SubprocessSshTransport:
    kind = "ssh"

    def __init__(self, workdir: str) -> None:
        self.workdir = workdir

    def exec_output(self, argv: list[str], *, cwd: str = ".", check: bool = False) -> tuple[int, str]:
        assert all("\n" not in str(part) and "\r" not in str(part) for part in argv)
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=check)
        return proc.returncode, proc.stdout


@pytest.mark.parametrize("case", ["abs_symlink", "abs_tail", "tilde", "tilde_tail", "rel_tail"])
def test_b_root_single_line_script_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    home = tmp_path / "home dir"
    (home / "work tree").mkdir(parents=True)
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    monkeypatch.setenv("HOME", str(home))

    mapping = {
        "abs_symlink": (str(link_dir), str(real_dir.resolve())),
        "abs_tail": (f"{link_dir}/sub/leaf", str(real_dir.resolve() / "sub" / "leaf")),
        "tilde": ("~", str(home.resolve())),
        "tilde_tail": ("~/work tree/new/sub", str(home.resolve() / "work tree" / "new" / "sub")),
        "rel_tail": ("work tree/sub", str(home.resolve() / "work tree" / "sub")),
    }
    workdir, expected = mapping[case]
    config = SimpleNamespace(root=tmp_path)
    provider = SimpleNamespace(transport=_SubprocessSshTransport(workdir))

    assert _b_root(config, provider) == expected


@pytest.mark.parametrize("suffix", ["blocker", "blocker/child"])
def test_b_root_non_directory_component_fails(tmp_path: Path, suffix: str) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")

    config = SimpleNamespace(root=tmp_path)
    provider = SimpleNamespace(transport=_SubprocessSshTransport(str(tmp_path / suffix)))

    with pytest.raises(InfraError) as exc_info:
        _b_root(config, provider)
    assert exc_info.value.code == "PROVIDER_FAILED"
