# solouvm Command & Role Reference

## Global Flags (accepted before or after subcommands)

- `-c, --config PATH`: config file or project root (searches parent dirs when omitted)
- `-v / -vv`: stream logs (`-v`), trace external commands (`-vv`; repeated read-only polling commands print once, full record in `.solouvm/solouvm.log`)
- `-q, --quiet`: suppress info, print only errors and final summary
- `--json`: emit schema-1 JSON envelope (`schema`, `command`, `ok`, `data`, `truncated`, `next`)
- `--limit N`: row/line limit (default `50`, `0` disables truncation); for `triage packet`, sets character budget
- `--role main|triage`: enforce role permissions (`ROLE_DENIED` -> exit `2`)
- `--provider NAME`: override configured provider
- `--sim NAME`: select a declared simulator instance (accepted on simulator-scoped commands)
- `--no-hooks`: skip A-side hooks
- `--version`: print version and exit

## Role Matrix

### Allowed under `--role triage`
- Read-only: `config`, `files`, `validate`, `schema`, `list`, `plan`, `uvm diff`, `lint-style`, `status`, `log`, `explain`, `wave`, `history`, `notes`, `progress`, `triage packet`, `triage status`, `help`, `version`, `completion`, `pkg list`
- Controlled writes: `bug add`, `bug update` (only if `bug.author == current_actor` and not linked to a reviewed triage task), `note add`, `todo add`, `triage write`

### Denied under `--role triage` (`ROLE_DENIED`, exit 2)
`init`, `doctor`, `new`, `uvm sync`, `gen`, `build`, `run`, `regress`, `rerun`, `check`, `stop`, `judge`, `report`, `todo done`, `triage plan`, `triage review`, `doc`, `cov merge`, `cov report`, `clean`, `update`, `pkg sync`, `pkg update`.

## Key Subcommands by Task

- **Setup & Inspect**:
  - `init [DIR] [--simulator fake|vcs|xrun|questa|xezim|verilator] [--bare] [--agents claude|codex|cursor|gemini|generic] [--from-existing --dotf F... --top-dotf F... --dotf-mode f|F --top M --uvm-test T --compile-opts S --sim-opts S -s/--seed N]`
  - `config [KEY] [--placeholders]`, `files [--incdirs] [--defines] [--libs] [--show-excluded] [--pkg NAME...] [--kind LABELS...] [--export-f PATH [--style abs|root|dotslash]]`, `validate`, `schema [case|config|facts|output|packet|plan|records|results]`, `doctor [--probe-compile] [--probe-timeout SEC]`, `help [TOPIC]`, `update [--repo URL] [--ref REF] [--user|--system] [--prefix DIR] [--python BIN] [--dry-run]`, `completion bash|zsh`
  - `pkg list [--all]`, `pkg sync [NAMES...] [--all]`, `pkg update [NAMES...] [--all]`
- **UVM Scaffolding**:
  - `new agent|env|test|seq|vseq NAME [--env E] [--agent A] [--agents A,B]`
  - `uvm sync [--env E] [--agent A] [--dry-run]`, `uvm diff [--env E] [--agent A]`, `lint-style`
- **Build & Run**:
  - `list [--owner O]`, `plan`, `gen`, `build [--build MODE...] [--rebuild]`, `run` (requires `-i/--case`/`--tag`/`--stage`), `regress`, `rerun [--failed] [--status S...] [--run ID] [--note REF]`
  - Selection flags: `-i/--case PAT`, `--tag T`, `--exclude-tag T`, `--stage S`, `-s/--seed N`, `--seeds SPEC`, `--build MODE`, `--shard I/N`, `--shard-seed KEY`, `--allow-empty`, `--order name|duration`
  - Exec flags: `-j N`, `--force`, `--detach`, `--wave`, `--retry N`, `--max-fail N`, `--budget DUR`, `--dry-run`, `--rebuild`
  - `check [--where local|remote] [--format text|gcc|json]`（slang 静态检查）
- **Monitor & Post-Run**:
  - `status [--run ID] [--watch]`, `stop [--run ID]`
  - `log [JOB_ID] [--run ID] [--try N] [--tail N | --lines A-B | --around N --context C] [--grep PAT] [-f] [--build MODE]`
  - `explain JOB_ID [--run ID] [--try N]`, `wave JOB_ID --signals S [--from T1] [--to T2] [--changes|--all]`
  - `judge [--run ID] [--allow-missing] [--partial]`, `report [--run ID] [--format text|json|junit|html] [--compare ID] [--compare-mode status|judged] [--gate NAME] [--baseline RUN_ID] [-o PATH]`
  - `history [CASE | -i/--case CASE]`, `cov merge [--run ID] [-o DIR]`, `cov report [--run ID] [--merged-dir DIR]`, `clean [--run ID | --all | --locks | --passed-jobs] [--local-only]`
- **Notes & Triage**:
  - `notes [--type bug|todo|log|note] [--status ...] [--owner O] [--since YYYY-MM-DD] [--until YYYY-MM-DD] [--overdue] [--next-id CASE] [-i/--case PAT] [--tag T] [--exclude-tag T]`
  - `bug add CASE --title T [-s/--seed N] [--run ID] [--job JID] [--owner O] [--link L] [--body TEXT|-] [--author A] [--id N]`
  - `bug update CASE#ID [--status open|fixed|verified|wontfix|invalid|duplicate] [--owner O] [--link L] [--append-body TEXT|-] [--author A]`
  - `note add CASE --text TEXT|- [--kind log|note] [--date YYYY-MM-DD] [--author A]`
  - `todo add CASE --title T [--owner O] [--due YYYY-MM-DD] [--author A]`, `todo done CASE#ID`
  - `doc [-o DIR] [--lang zh|en] [--with-results|--no-results]`, `progress`

## Package Compilation Libraries

- Select a named package with `use("vip", lib=True)` to build it independently. Omit `lib` to inherit `LIB` from `filelist.py` or `lib` from the `.f` package declaration. `lib=False` disables the library for that selection.
- Put library-to-library dependencies in `DEPENDS`. Consumers can use dependency include directories. Put shared macro definitions in project or build-mode `defines`.
- Select a named package with `use("vip", lib=True)` to build it under its package name, or use `use("uvm-1.2", lib="uvm12")` to assign a valid library name. Omit `lib` to inherit the boolean `LIB` from `filelist.py` or `lib` from the `.f` package declaration. `lib=False` disables the library for that selection.
- Use package names in `DEPENDS`. A direct library dependency creates a build prerequisite. A non-library dependency contributes its transitive include directories for compilation. Move macros shared across compile units into project or build-mode `defines`.
- Project `filelist.py` must not reference `.solouvm/**` directly. Expose shared headers through the owning package's `INCDIRS`, or place them on a project-visible path listed in project or build-mode `incdirs`.
- Use `solouvm build --dry-run --json` to see per-mode `lib_builds` and generated input paths. Use `solouvm status --run ID --json` to check readiness. On failure, follow the named library's `build.log`.
- The fake backend supports end-to-end execution. VCS and xrun library command templates await validation on the actual tools.
- The fake backend supports end-to-end execution. VCS compiled both libraries and passed the no-library baseline in the live check. Post-fix VCS validation, main-build library consumption, and xrun remain pending on the actual tools.

## JSON Error Codes (`error.code`)

- Exit `2`: `CFG_NOT_FOUND`, `CFG_UNKNOWN_KEY`, `CFG_INVALID`, `CFG_LOAD_FAILED`, `FILES_MISSING`, `CASE_INVALID`, `CASE_PLANNED`, `RECORD_INVALID`, `RECORD_CONFLICT`, `RECORD_WRITE_FAILED`, `SELECT_EMPTY`, `LIMIT_EXCEEDED`, `ROLE_DENIED`, `BUILD_FAILED`, `PROVIDER_FAILED`, `GIT_DIRTY`, `RUN_ACTIVE`, `RUN_NOT_FOUND`, `JOB_NOT_FOUND`, `TASK_NOT_FOUND`, `TRIAGE_INVALID`, `UVMGEN_EXISTS`, `CHECK_UNAVAILABLE`, `CHECK_SETUP_FAILED`, `HOOK_FAILED`, `ARG_CONFLICT`, `BASELINE_INVALID`, `BASELINE_NOT_FOUND`, `BASELINE_CORRUPT`, `BASELINE_SAME_RUN`, `BASELINE_PROJECT_MISMATCH`, `BASELINE_SIM_MISMATCH`, `BASELINE_MISSING`.
- Exit `1`: `TESTS_FAILED`, `CHECK_FAILED`, `STYLE_VIOLATION`, `TRIAGE_PENDING`.
- Exit `130`: `INTERRUPTED`.
