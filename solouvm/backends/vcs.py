"""Built-in Synopsys VCS backend (S-01, S-10)."""

from __future__ import annotations

import shlex
from collections.abc import Iterable, Iterator
from pathlib import PurePath

from solouvm.backends.base import Backend

C_COMPILER_FLAGS = ("-CFLAGS", "-ccflags")
LINKER_FLAGS = ("-LDFLAGS", "-ldflags")
LINK_VALUE_FLAGS = (*C_COMPILER_FLAGS, *LINKER_FLAGS)
_LINK_INPUT_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".c++", ".o", ".a", ".so"}
VLOGAN_VALUE_FLAGS = ("-f", "-F", "-v", "-y", "-ntb_define", "-ntb_incdir", "-ntb_vipext")
VCS_SHARED_VALUE_FLAGS = ("-cm", "-timescale", "-ntb_opts")
VLOGAN_OPTIONS = ("-sverilog", "+v2k", "+define+*", "+incdir+*", "+libext+*")
VLOGAN_SOURCE_SUFFIXES = (".v", ".sv", ".vh", ".svh")


def uses_builtin_uvm(ntb_opts: str) -> bool:
    tokens = iter(shlex.split(ntb_opts))
    for token in tokens:
        flag, equal, value = token.partition("=")
        if flag == "-ntb_opts":
            value = value if equal else next(tokens, "")
            if value == "uvm" or value.startswith("uvm-"):
                return True
    return False


def option_groups(options: Iterable[str]) -> Iterator[tuple[str, ...]]:
    """Keep recognized option operands together, including when they resemble inputs."""
    value_flags = {*LINK_VALUE_FLAGS, *VLOGAN_VALUE_FLAGS, *VCS_SHARED_VALUE_FLAGS}
    remaining = iter(options)
    for token in remaining:
        if token in value_flags and (value := next(remaining, None)) is not None:
            yield token, value
        else:
            yield (token,)


def is_link_input(token: str) -> bool:
    return (
        not token.startswith(("-", "+")) and PurePath(token).suffix.lower() in _LINK_INPUT_SUFFIXES
    )


def split_link_options(options: list[str]) -> tuple[list[str], list[str]]:
    """Move C compilation and linking options from library analysis to the main build."""
    analysis = []
    link = []
    for group in option_groups(options):
        token = group[0]
        flag = token.partition("=")[0]
        stage = link if flag in LINK_VALUE_FLAGS or is_link_input(token) else analysis
        stage.extend(group)
    return analysis, link


def _library_mappings(own: str | None, libraries: dict[str, str]) -> dict[str, str]:
    entries = [f"{name} : {directory}/.work/compiled" for name, directory in libraries.items()]
    if own is not None:
        entries.extend((f"WORK > {own}", f"{own} : ./compiled"))
    else:
        entries.extend(("WORK > DEFAULT", "DEFAULT : ./work"))
    return {"synopsys_sim.setup": "\n".join(entries) + "\n"}


# 不确定：各版本的确切选项需逐一核对（S-10）
VCS = Backend(
    name="vcs",
    build=(
        "vcs -full64 -sverilog {ntb_opts} -timescale=1ns/1ps"
        " -kdb -debug_access+all -f {filelist} -top {top} -o {simv}"
    ),
    run="{simv}",
    simv="simv",
    seed="+ntb_random_seed={seed}",
    wave="-ucli -do {root}/.solouvm/gen/bin/vcs_wave.tcl",
    cov_build="-cm line+cond+fsm+tgl+branch",
    cov_run="-cm line+cond+fsm+tgl+branch -cm_dir {job_dir}/cov.vdb",
    error_regex=(r"^Error-\[", r"^Fatal:", r"Offending '"),
    license_regex=("Failed to obtain license",),
    time_regex=r"\$finish.* at time (\d+)",
    version="vcs -full64 -ID",
    ntb_opts="-ntb_opts uvm-1.2",
    lib_build=(
        "bash {root}/.solouvm/gen/bin/vcs_lib.sh library"
        " -work {lib} -f {filelist} --ntb {ntb_opts} --"
    ),
    build_with_libs=(
        "bash {root}/.solouvm/gen/bin/vcs_lib.sh main"
        " -f {filelist} -top {top} -o {simv} --ntb {ntb_opts} --"
    ),
    lib_outputs=(".work/compiled",),
    lib_setup_files=_library_mappings,
    lib_unverified=False,
)
