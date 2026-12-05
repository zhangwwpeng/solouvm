"""Regression tests for ``solouvm.pipeline._b_root`` SSH argv and path resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from solouvm.errors import InfraError
from solouvm.gen.pkg import PkgFileList
from solouvm.pipeline import _b_root, _tool_abi
from solouvm.providers.transport_ssh import SshTransport


def test_b_root_ssh_argv_has_no_newlines_and_resolves_path(tmp_path: Path) -> None:
    captured: list[tuple[list[str], str]] = []

    class StubSshTransport:
        kind = "ssh"
        workdir = "/w/proj"

        def exec_output(
            self, argv: list[str], *, cwd: str = ".", check: bool = False
        ) -> tuple[int, str]:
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

    def exec_output(
        self, argv: list[str], *, cwd: str = ".", check: bool = False
    ) -> tuple[int, str]:
        assert all("\n" not in str(part) and "\r" not in str(part) for part in argv)
        proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=check)
        return proc.returncode, proc.stdout


@pytest.mark.parametrize("case", ["abs_symlink", "abs_tail", "tilde", "tilde_tail", "rel_tail"])
def test_b_root_single_line_script_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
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


def test_b_root_exec_capture_ignores_stderr_noise(tmp_path: Path) -> None:
    calls: list[str] = []

    class CaptureTransport:
        kind = "ssh"
        workdir = "/w/proj"

        def exec_capture(
            self,
            argv: list[str],
            *,
            cwd: str = ".",
            check: bool = False,
        ) -> tuple[int, str, str]:
            calls.append("exec_capture")
            return (
                0,
                "/r/real\n",
                "** WARNING: connection is not using a post-quantum key exchange algorithm.\n",
            )

        def exec_output(
            self, argv: list[str], *, cwd: str = ".", check: bool = False
        ) -> tuple[int, str]:
            calls.append("exec_output")
            raise AssertionError("exec_output should not be used when exec_capture is present")

    config = SimpleNamespace(root=tmp_path)
    provider = SimpleNamespace(transport=CaptureTransport())
    assert _b_root(config, provider) == "/r/real"
    assert calls == ["exec_capture"]


def test_b_root_stdout_multiline_noise_takes_last_path(tmp_path: Path) -> None:
    class MultilineCaptureTransport:
        kind = "ssh"
        workdir = "/w/proj"

        def exec_capture(
            self,
            argv: list[str],
            *,
            cwd: str = ".",
            check: bool = False,
        ) -> tuple[int, str, str]:
            return 0, "motd banner\n\n/r/real\n\n", ""

    config = SimpleNamespace(root=tmp_path)
    provider = SimpleNamespace(transport=MultilineCaptureTransport())
    assert _b_root(config, provider) == "/r/real"


@pytest.mark.parametrize("stdout", ["warning\nrelative/path\n", "\n   \n", ""])
def test_b_root_stdout_without_absolute_path_raises(tmp_path: Path, stdout: str) -> None:
    class BadStdoutTransport:
        kind = "ssh"
        workdir = "/w/proj"

        def exec_capture(
            self,
            argv: list[str],
            *,
            cwd: str = ".",
            check: bool = False,
        ) -> tuple[int, str, str]:
            return 0, stdout, ""

    config = SimpleNamespace(root=tmp_path)
    provider = SimpleNamespace(transport=BadStdoutTransport())
    with pytest.raises(InfraError) as exc_info:
        _b_root(config, provider)
    assert exc_info.value.code == "PROVIDER_FAILED"


def test_b_root_fallback_exec_output_without_exec_capture(tmp_path: Path) -> None:
    class FallbackTransport:
        kind = "ssh"
        workdir = "/w/proj"

        def __init__(self, out: str) -> None:
            self.out = out

        def exec_output(
            self, argv: list[str], *, cwd: str = ".", check: bool = False
        ) -> tuple[int, str]:
            return 0, self.out

    config = SimpleNamespace(root=tmp_path)
    ok_provider = SimpleNamespace(
        transport=FallbackTransport("** WARNING: banner\n/r/fallback\n"),
    )
    assert _b_root(config, ok_provider) == "/r/fallback"

    bad_provider = SimpleNamespace(
        transport=FallbackTransport("** WARNING: no path here\n"),
    )
    with pytest.raises(InfraError) as exc_info:
        _b_root(config, bad_provider)
    assert exc_info.value.code == "PROVIDER_FAILED"


def test_tool_abi_ignores_stderr_noise() -> None:
    files = PkgFileList(groups={}, incdirs={}, defines={}, entries=[])

    class CaptureAbiTransport:
        def exec_capture(
            self,
            argv: list[str],
            *,
            cwd: str = ".",
            check: bool = False,
        ) -> tuple[int, str, str]:
            assert argv == ["uname", "-sm"]
            return 0, "Linux x86_64\n", "** WARNING: post-quantum\n"

    provider = SimpleNamespace(transport=CaptureAbiTransport())
    assert _tool_abi(provider, files) == "Linux x86_64"

    class FallbackAbiTransport:
        def exec_output(
            self, argv: list[str], *, cwd: str = ".", check: bool = False
        ) -> tuple[int, str]:
            assert argv == ["uname", "-sm"]
            return 0, "** WARNING: post-quantum\nLinux x86_64\n"

    fallback_provider = SimpleNamespace(transport=FallbackAbiTransport())
    assert _tool_abi(fallback_provider, files) == "Linux x86_64"
