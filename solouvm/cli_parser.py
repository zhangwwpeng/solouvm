"""Argument parser definitions for ``solouvm.cli`` (cli.md §1-§7)."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import Any

from solouvm.init import SUPPORTED_AGENTS_FRAMEWORKS, SUPPORTED_TEMPLATES
from solouvm.update import DEFAULT_UPDATE_REPO

Handler = Callable[[argparse.Namespace], int]
SIM_COMMANDS = frozenset(
    {
        "gen",
        "build",
        "run",
        "regress",
        "check",
        "lsp",
        "files",
        "list",
        "plan",
        "config",
        "validate",
        "doctor",
        "cov merge",
        "cov report",
        "judge",
        "wave",
        "explain",
        "status",
        "log",
        "stop",
        "rerun",
        "report",
        "pkg list",
        "pkg sync",
        "pkg update",
    }
)


def _add_sim_flag(parser: argparse.ArgumentParser, *, dest: str = "sim") -> None:
    parser.add_argument(
        "--sim",
        dest=dest,
        action="append",
        default=argparse.SUPPRESS,
        metavar="NAME",
        help="Select a declared simulator instance",
    )


def add_global_flags(parser: argparse.ArgumentParser, *, suppress: bool) -> None:
    """Register global flags on root parser or ``common`` subparser parent."""
    d = argparse.SUPPRESS if suppress else None
    parser.add_argument("-c", "--config", default=d, help="Config file or project directory")
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=argparse.SUPPRESS if suppress else 0,
        help="Verbose output (-v stream logs, -vv trace external commands)",
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="Only print errors and final summary",
    )
    parser.add_argument(
        "--no-hooks",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="Skip A-side pre/post hook scripts",
    )
    parser.add_argument("--provider", default=d, help="Override configured provider")
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=d,
        help="Output row/line limit (0 disables truncation)",
    )
    parser.add_argument(
        "--role",
        default=argparse.SUPPRESS if suppress else "main",
        help="Execution role (main or triage)",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="Print solouvm version and exit",
    )


def _split_group_names(value: str) -> list[str]:
    return [name for part in value.split(",") if (name := part.strip())]


def add_selection_flags(
    parser: argparse.ArgumentParser,
    *,
    include_full: bool = True,
    catalog: bool = False,
    include_groups: bool = False,
) -> None:
    """Register shared case/job selection options (cli.md §1.3)."""
    parser.add_argument(
        "-i",
        "--case",
        action="append",
        default=[],
        help="Case name or alias glob pattern",
    )
    parser.add_argument("--tag", action="append", default=[], help="Select cases with tag")
    parser.add_argument("--exclude-tag", action="append", default=[], help="Exclude cases with tag")
    if include_groups:
        parser.add_argument(
            "--group",
            action="extend",
            type=_split_group_names,
            default=[],
            metavar="GROUPS",
            help="Select cases in comma-separated groups (repeatable)",
        )
        parser.add_argument(
            "--exclude-group",
            action="extend",
            type=_split_group_names,
            default=[],
            metavar="GROUPS",
            help="Exclude cases in comma-separated groups (repeatable)",
        )
    if include_full:
        parser.add_argument("--stage", default=None, help="Comma-separated stages")
        parser.add_argument("--build", default=None, help="Select cases using build mode")
        parser.add_argument("--allow-empty", action="store_true", help="Return 0 when empty")
        if catalog:
            parser.add_argument("--owner", help="Select cases assigned to this owner")
            for name in ("--seed", "--seeds", "--shard", "--shard-seed", "--order"):
                parser.add_argument(name, nargs="?", const="", help=argparse.SUPPRESS)
            return
        parser.add_argument("-s", "--seed", type=int, default=None, help="Single seed override")
        parser.add_argument("--seeds", default=None, help="Seed range/random spec override")
        parser.add_argument("--shard", default=None, help="Shard selection I/N")
        parser.add_argument(
            "--shard-seed",
            default=None,
            help="Shared RNG key for deterministic random:N across shards",
        )
        parser.add_argument(
            "--order",
            choices=("name", "duration"),
            default="name",
            help="Job scheduling order",
        )


def add_exec_flags(parser: argparse.ArgumentParser) -> None:
    """Register shared execution flags for build/run/regress/rerun (cli.md §1.6)."""
    parser.add_argument("-j", "--jobs", type=int, default=None, help="Parallel job count")
    parser.add_argument("--force", action="store_true", help="Bypass limits.max_jobs")
    parser.add_argument("--detach", action="store_true", help="Launch in background and exit")
    parser.add_argument("--wave", action="store_true", help="Enable waveform capture")
    parser.add_argument("--retry", type=int, default=None, help="Override regress.retry")
    parser.add_argument("--max-fail", type=int, default=None, help="Stop after N failures")
    parser.add_argument("--budget", default=None, help="Total regression time budget")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without running")
    parser.add_argument("--rebuild", action="store_true", help="Force clean rebuild")
    parser.add_argument(
        "-ru",
        "--use-build-from",
        nargs="?",
        const="latest",
        metavar="RUN_ID",
        help="Reuse a historical build (default source: latest)",
    )


class _ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, allow_abbrev=False, **kwargs)


def _add_sub(
    subparsers: Any,
    name: str,
    canon: str,
    handlers: dict[str, Handler],
    common: argparse.ArgumentParser,
    help_text: str,
) -> argparse.ArgumentParser:
    parents = [common]
    if canon in SIM_COMMANDS:
        simulator = _ArgumentParser(add_help=False)
        _add_sim_flag(simulator)
        parents.append(simulator)
    p = subparsers.add_parser(name, parents=parents, help=help_text)
    p.set_defaults(canon_cmd=canon, func=handlers[canon])
    return p


def build_parser(handlers: dict[str, Handler]) -> argparse.ArgumentParser:
    """Build the complete CLI parser wiring every command from ``cli.md``."""
    parser = _ArgumentParser(
        prog="solouvm",
        description="SystemVerilog/UVM regression runner and scaffolding toolkit",
    )
    add_global_flags(parser, suppress=False)

    common = _ArgumentParser(add_help=False)
    add_global_flags(common, suppress=True)

    sub = parser.add_subparsers(dest="command", required=False)

    # Preparation & inspection
    p = _add_sub(sub, "init", "init", handlers, common, "Initialize a starter project")
    p.add_argument("dir", nargs="?", default=None, help="Target project directory (default: cwd)")
    p.add_argument(
        "--template",
        default=None,
        choices=SUPPORTED_TEMPLATES,
        help="Project template (" + ", ".join(SUPPORTED_TEMPLATES) + ")",
    )
    p.add_argument(
        "--simulator",
        default=None,
        help="Simulator backend (default: vcs for --template dvlib, fake otherwise)",
    )
    p.add_argument(
        "--agents",
        default=None,
        help="Generate subagent templates (comma-separated; supported: "
        + ", ".join(SUPPORTED_AGENTS_FRAMEWORKS)
        + ")",
    )
    p.add_argument("--bare", action="store_true", help="Only create config files")
    p.add_argument(
        "--from-existing", action="store_true", help="Onboard an existing RTL/UVM project"
    )
    p.add_argument("--dotf", action="append", help="Existing RTL filelist (repeatable)")
    p.add_argument("--top-dotf", action="append", help="Existing top/bind filelist (repeatable)")
    p.add_argument("--dotf-mode", choices=("f", "F"), help="Base for paths inside the .f")
    p.add_argument("--top", help="Existing top module")
    p.add_argument("--uvm-test", help="UVM test for the smoke case")
    p.add_argument("--compile-opts", help="Shell-quoted compiler argument string")
    p.add_argument("--sim-opts", help="Shell-quoted simulation argument string")
    p.add_argument("-s", "--seed", type=int, help="Smoke seed (default: 1)")

    p = _add_sub(sub, "config", "config", handlers, common, "Show merged config and sources")
    p.add_argument("key", nargs="?", default=None, help="Optional dotted key path")
    p.add_argument(
        "--placeholders",
        action="store_true",
        help="List supported placeholders by field (no project required, incompatible with KEY)",
    )

    p = _add_sub(sub, "files", "files", handlers, common, "List collected compile files")
    p.add_argument("--incdirs", action="store_true", help="List include directories")
    p.add_argument("--defines", action="store_true", help="List macro definitions")
    p.add_argument("--libs", action="store_true", help="List library directives")
    p.add_argument("--show-excluded", action="store_true", help="Show excluded package inputs")
    p.add_argument("--pkg", action="append", metavar="NAME", help="Filter by package name")
    p.add_argument(
        "--kind", action="append", metavar="LABELS", help="Filter by comma-separated package labels"
    )
    p.add_argument("--export-f", metavar="PATH", help="Export the selected package sources as a .f")
    p.add_argument("--style", choices=("abs", "root", "dotslash"), help="Path style for --export-f")
    _add_sub(sub, "validate", "validate", handlers, common, "Validate config, files and cases")

    p = _add_sub(sub, "schema", "schema", handlers, common, "Show JSON schemas")
    p.add_argument("name", nargs="?", default=None, help="Schema name")

    p = _add_sub(sub, "list", "list", handlers, common, "List cases and their source metadata")
    add_selection_flags(p, catalog=True, include_groups=True)

    p = _add_sub(
        sub, "plan", "plan", handlers, common, "Preview jobs (case × seed) without running"
    )
    add_selection_flags(p, include_groups=True)

    p = _add_sub(sub, "doctor", "doctor", handlers, common, "Check A and B environment readiness")
    p.add_argument("--probe-compile", action="store_true", help="Compile a minimal SV module")
    p.add_argument(
        "--probe-timeout", type=float, default=60, help="Probe operation timeout in seconds"
    )

    # UVM scaffolding & style
    p = _add_sub(sub, "new", "new", handlers, common, "Generate UVM component skeleton")
    p.add_argument("kind", choices=("agent", "env", "test", "seq", "vseq"))
    p.add_argument("name")
    p.add_argument("--env", dest="env_name", default=None)
    p.add_argument("--agent", dest="agent_name", default=None)
    p.add_argument("--agents", default=None, help="Comma-separated agent list for env")

    uvm_grp = sub.add_parser("uvm", parents=[common], help="UVM sync/diff commands")
    uvm_sub = uvm_grp.add_subparsers(dest="uvm_command", required=True)
    p = _add_sub(uvm_sub, "sync", "uvm sync", handlers, common, "Sync UVM files with tbspec.py")
    p.add_argument("--env", dest="env_name", default=None)
    p.add_argument("--agent", dest="agent_name", default=None)
    p.add_argument("--dry-run", action="store_true")
    p = _add_sub(uvm_sub, "diff", "uvm diff", handlers, common, "Preview uvm sync diff")
    p.add_argument("--env", dest="env_name", default=None)
    p.add_argument("--agent", dest="agent_name", default=None)

    _add_sub(sub, "lint-style", "lint-style", handlers, common, "Lint UVM style rules")

    p = _add_sub(sub, "fmt", "fmt", handlers, common, "Format project Python and SystemVerilog")
    p.add_argument("--check", action="store_true", help="Check formatting without writing files")
    p.add_argument("--diff", action="store_true", help="Show a unified diff without writing files")
    p.add_argument("paths", nargs="*", metavar="PATH", help="Project-relative files or directories")

    # Generation, build, execution
    p = _add_sub(sub, "gen", "gen", handlers, common, "Generate build keys, filelists, run.mk")
    add_selection_flags(p)

    p = _add_sub(sub, "build", "build", handlers, common, "Compile selected build modes")
    p.add_argument(
        "-i",
        "--case",
        action="append",
        default=[],
        help="Case name or alias glob pattern",
    )
    p.add_argument("--tag", action="append", default=[])
    p.add_argument("--exclude-tag", action="append", default=[])
    p.add_argument("--stage", default=None)
    p.add_argument("-s", "--seed", type=int, default=None)
    p.add_argument("--seeds", default=None)
    p.add_argument("--shard", default=None)
    p.add_argument("--shard-seed", default=None)
    p.add_argument("--allow-empty", action="store_true")
    p.add_argument("--order", choices=("name", "duration"), default="name")
    p.add_argument("--build", dest="build_modes", action="append", default=[])
    p.add_argument("--rebuild", action="store_true")
    p.add_argument("-j", "--jobs", type=int, default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")

    for cmd_name in ("run", "regress"):
        msg = "Run selected cases" if cmd_name == "run" else "Run full regression"
        p = _add_sub(sub, cmd_name, cmd_name, handlers, common, msg)
        add_selection_flags(p, include_groups=True)
        add_exec_flags(p)

    p = _add_sub(sub, "rerun", "rerun", handlers, common, "Rerun jobs preserving seeds")
    p.add_argument("--failed", action="store_true")
    p.add_argument("--status", action="append", default=[])
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--note", dest="note_ref", default=None)
    add_exec_flags(p)

    p = _add_sub(sub, "check", "check", handlers, common, "Run fast compile checks")
    p.add_argument("--where", choices=("local", "remote"), default=None)
    p.add_argument("--format", dest="fmt", choices=("text", "gcc", "json"), default="text")
    p.add_argument(
        "--linters",
        action="append",
        default=[],
        help="Enable local SV linters (verible, svlint, verilator); comma-separated or repeatable",
    )

    p = _add_sub(
        sub, "lsp", "lsp", handlers, common, "Generate slang-server filelists and workspace config"
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="Check whether LSP artifacts are up-to-date without writing files",
    )
    p.add_argument(
        "--stdout",
        action="store_true",
        help="Print generated LSP artifacts to stdout without writing files",
    )

    # Monitoring, logs, post-run
    p = _add_sub(sub, "status", "status", handlers, common, "Show run progress")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--watch", action="store_true")

    p = _add_sub(sub, "log", "log", handlers, common, "Read job or build log")
    p.add_argument("job_id", nargs="?", default=None)
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--try", dest="try_num", default=None)
    p.add_argument("--tail", type=int, default=None)
    p.add_argument("--lines", default=None, help="Line range A-B")
    p.add_argument("--around", type=int, default=None)
    p.add_argument("--context", type=int, default=30)
    p.add_argument("--grep", default=None)
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("--build", dest="build_mode", default=None)

    p = _add_sub(sub, "explain", "explain", handlers, common, "Explain a job outcome")
    p.add_argument("job_id")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--try", dest="try_num", type=int, default=None)

    p = _add_sub(sub, "wave", "wave", handlers, common, "Query waveform signal values")
    p.add_argument("job_id")
    p.add_argument("--signals", required=True)
    p.add_argument("--from", dest="time_from", default=None)
    p.add_argument("--to", dest="time_to", default=None)
    p.add_argument("--changes", action="store_true", default=True)
    p.add_argument("--all", dest="changes", action="store_false")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--try", dest="try_num", default=None)

    p = _add_sub(sub, "stop", "stop", handlers, common, "Stop an active run on B")
    p.add_argument("--run", dest="run_id", default=None)

    p = _add_sub(sub, "judge", "judge", handlers, common, "Judge completed jobs on A")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--allow-missing", action="store_true")
    p.add_argument("--partial", action="store_true")

    p = _add_sub(sub, "report", "report", handlers, common, "Render report from results.json")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument(
        "--format",
        dest="formats",
        action="append",
        choices=("text", "json", "junit", "html"),
        default=[],
    )
    p.add_argument("--compare", default=None)
    p.add_argument(
        "--gate", action="append", metavar="NAME", help="Evaluate one configured CI gate"
    )
    p.add_argument(
        "--baseline",
        metavar="RUN_ID",
        help="Pin a baseline for --gate. Automatic clean retains only baselines pinned in CFG.",
    )
    p.add_argument(
        "--compare-mode",
        choices=("status", "judged"),
        default="status",
        help="Status field for --compare (default: status)",
    )
    p.add_argument("-o", "--output", dest="output_path", default=None)

    p = _add_sub(sub, "history", "history", handlers, common, "Show run or case history")
    p.add_argument("case", nargs="?", default=None, help="Case name or alias")
    p.add_argument("-i", "--case", dest="case_filter", help="Case name or alias")

    # Case records & triage
    p = _add_sub(sub, "notes", "notes", handlers, common, "Query bugs/todos/logs/notes")
    p.add_argument("--type", dest="types", action="append", default=[])
    p.add_argument("--status", dest="statuses", action="append", default=[])
    p.add_argument("--owner", default=None)
    p.add_argument("--since", default=None)
    p.add_argument("--until", default=None)
    p.add_argument("--overdue", action="store_true")
    p.add_argument("--next-id", default=None)
    add_selection_flags(p, include_full=False)

    bug_grp = sub.add_parser("bug", parents=[common], help="Manage Bug records")
    bug_sub = bug_grp.add_subparsers(dest="bug_command", required=True)
    p = _add_sub(bug_sub, "add", "bug add", handlers, common, "Add a Bug record")
    p.add_argument("case")
    p.add_argument("--title", required=True)
    p.add_argument("-s", "--seed", type=int, default=None)
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--job", dest="job_id", default=None)
    p.add_argument("--owner", default=None)
    p.add_argument("--link", default=None)
    p.add_argument("--body", default="")
    p.add_argument("--author", default=None)
    p.add_argument("--id", dest="bug_id", type=int, default=None)

    p = _add_sub(bug_sub, "update", "bug update", handlers, common, "Update a Bug record")
    p.add_argument("ref")
    p.add_argument("--status", default=None)
    p.add_argument("--owner", default=None)
    p.add_argument("--link", default=None)
    p.add_argument("--append-body", default=None)
    p.add_argument("--author", default=None)

    note_grp = sub.add_parser("note", parents=[common], help="Manage Log/Note records")
    note_sub = note_grp.add_subparsers(dest="note_command", required=True)
    p = _add_sub(note_sub, "add", "note add", handlers, common, "Append Log or Note")
    p.add_argument("case")
    p.add_argument("--text", required=True)
    p.add_argument("--kind", choices=("log", "note"), default="log")
    p.add_argument("--date", dest="date_str", default=None)
    p.add_argument("--author", default=None)

    todo_grp = sub.add_parser("todo", parents=[common], help="Manage Todo records")
    todo_sub = todo_grp.add_subparsers(dest="todo_command", required=True)
    p = _add_sub(todo_sub, "add", "todo add", handlers, common, "Add a Todo record")
    p.add_argument("case")
    p.add_argument("--title", required=True)
    p.add_argument("--owner", default=None)
    p.add_argument("--due", default=None)
    p.add_argument("--author", default=None)
    p = _add_sub(todo_sub, "done", "todo done", handlers, common, "Mark a Todo completed")
    p.add_argument("ref")

    tri_grp = sub.add_parser("triage", parents=[common], help="AI triage workflow commands")
    tri_sub = tri_grp.add_subparsers(dest="triage_command", required=True)
    p = _add_sub(tri_sub, "plan", "triage plan", handlers, common, "Plan triage tasks")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--pass-policy", choices=("none", "changed", "all"), default=None)
    p.add_argument("--group-by", choices=("signature", "case", "job"), default=None)

    p = _add_sub(tri_sub, "packet", "triage packet", handlers, common, "Render triage packet")
    p.add_argument("task")
    p.add_argument("--run", dest="run_id", default=None)

    p = _add_sub(tri_sub, "write", "triage write", handlers, common, "Write triage result")
    p.add_argument("task")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--verdict", required=True)
    p.add_argument("--confidence", required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--evidence", action="append", default=[], required=True)
    p.add_argument("--bug", dest="bugs", action="append", default=[])
    p.add_argument("--doc", required=True)
    p.add_argument("--author", default=None)

    p = _add_sub(tri_sub, "review", "triage review", handlers, common, "Review triage task")
    p.add_argument("task")
    p.add_argument("--run", dest="run_id", default=None)
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("--accept", action="store_true")
    grp.add_argument("--reject", default=None)
    p.add_argument("--author", default="main")

    p = _add_sub(tri_sub, "status", "triage status", handlers, common, "Show triage review status")
    p.add_argument("--run", dest="run_id", default=None)

    p = _add_sub(sub, "doc", "doc", handlers, common, "Export markdown case documentation")
    p.add_argument("-o", "--output", dest="out_dir", default=None)
    p.add_argument("--lang", choices=("zh", "en"), default=None)
    p.add_argument("--with-results", action="store_true", default=True)
    p.add_argument("--no-results", dest="with_results", action="store_false")

    _add_sub(sub, "progress", "progress", handlers, common, "Show verification progress overview")

    cov_grp = sub.add_parser("cov", parents=[common], help="Coverage merge and reporting")
    _add_sim_flag(cov_grp, dest="group_sim")
    cov_sub = cov_grp.add_subparsers(dest="cov_command", required=True)
    p = _add_sub(cov_sub, "merge", "cov merge", handlers, common, "Merge coverage databases")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("-o", "--output", dest="out_dir", default=None)
    p = _add_sub(cov_sub, "report", "cov report", handlers, common, "Generate coverage summary")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--merged-dir", default=None)

    p = _add_sub(sub, "clean", "clean", handlers, common, "Clean generated runs and artifacts")
    p.add_argument("--run", dest="run_id", default=None)
    p.add_argument("--all", dest="all_files", action="store_true")
    p.add_argument("--locks", action="store_true")
    p.add_argument(
        "--passed-jobs", action="store_true", help="Remove logs of retained passing attempts"
    )
    p.add_argument("--local-only", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="List cleanup targets without deleting")

    p = _add_sub(sub, "help", "help", handlers, common, "Read offline design topics")
    p.add_argument("topic", nargs="?", default=None)

    p = _add_sub(sub, "update", "update", handlers, common, "Update solouvm from a git repo")
    p.add_argument(
        "--repo",
        default=DEFAULT_UPDATE_REPO,
        help=f"Git repository URL (default: {DEFAULT_UPDATE_REPO})",
    )
    p.add_argument("--ref", default=None, help="Branch, tag, or commit to install")
    grp_mode = p.add_mutually_exclusive_group()
    grp_mode.add_argument("--user", dest="install_mode", action="store_const", const="user")
    grp_mode.add_argument("--system", dest="install_mode", action="store_const", const="system")
    p.set_defaults(install_mode=None)
    p.add_argument("--prefix", default=None, help="Custom installation prefix directory")
    p.add_argument("--python", dest="python_bin", default=None, help="Python >= 3.10 binary path")
    p.add_argument("--dry-run", action="store_true", help="Print planned git and install actions")

    p = _add_sub(
        sub, "completion", "completion", handlers, common, "Generate shell completion script"
    )
    p.add_argument("shell", choices=("bash", "zsh"), help="Target shell (bash or zsh)")

    pkg_grp = sub.add_parser("pkg", parents=[common], help="Manage external git/local packages")
    _add_sim_flag(pkg_grp, dest="group_sim")
    pkg_sub = pkg_grp.add_subparsers(dest="pkg_command", required=True)
    p = _add_sub(
        pkg_sub, "list", "pkg list", handlers, common, "List configured packages and local status"
    )
    p.add_argument("--all", action="store_true", help="List packages across all simulators")
    p = _add_sub(
        pkg_sub,
        "sync",
        "pkg sync",
        handlers,
        common,
        "Clone missing git packages (skip existing)",
    )
    p.add_argument("names", nargs="*", help="Optional package names to sync")
    p.add_argument("--all", action="store_true", help="Sync packages across all simulators")
    p = _add_sub(
        pkg_sub,
        "update",
        "pkg update",
        handlers,
        common,
        "Re-fetch git packages from upstream",
    )
    p.add_argument("names", nargs="*", help="Optional package names to update")
    p.add_argument("--all", action="store_true", help="Update packages across all simulators")

    return parser
