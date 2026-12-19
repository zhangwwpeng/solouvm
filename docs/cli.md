# 命令行参考

本文列出 solouvm 全部命令、参数与退出码。人和 AI 使用同一套命令（N-16）：默认输出给人看，`--json` 给程序与 AI。命令行输出、错误信息一律为英文（N-15）；本文的说明用中文。

> 命令标题中的（M2）等表示所属里程碑，未标注的属于 M1。里程碑划分见 requirements.md §25。

## 1. 约定

```text
solouvm [全局参数] <命令> [命令参数]
```

### 1.1 退出码

| 码 | 含义 |
|----|------|
| 0 | 成功；对回归类命令表示全部通过（含 xfail） |
| 1 | 有不算通过的结果：fail / timeout / killed / error / incomplete / xpass / false_pass；slang 检查发现错误；`lint-style` 发现违规；`fmt --check` 或 `fmt --diff` 发现格式差异；`lsp --check` 发现产物缺失或过期；`triage status` 有未审查的任务 |
| 2 | 配置、环境或编译错误；linter 检查发现错误；选择条件为空；角色不允许；hook 抛出异常 |
| 130 | 被 Ctrl-C 中断 |

### 1.2 全局参数

所有命令都接受：

| 参数 | 说明 |
|------|------|
| `-c, --config PATH` | 配置文件或其所在目录；默认向上查找 `solouvm.conf.py` |
| `-v` / `-vv` | `-v` 把仿真输出同时打到终端；`-vv` 再打印 solouvm 执行的每条外部命令（重复的只读轮询命令只在首次打印，完整记录仍写入 `.solouvm/solouvm.log`）（Z-07） |
| `-q, --quiet` | 只输出错误与最终摘要 |
| `--no-hooks` | 跳过全部 A 端 hook（`pre_hook_<阶段>.py` / `post_hook_<阶段>.py`，W-03） |
| `--provider NAME` | 临时指定 provider（H-01a） |
| `--json` | 以 JSON 输出，结构见 §1.4（N-17） |
| `--limit N` | 列表与日志的输出上限，`0` 表示不截断（N-19） |
| `--role main\|triage` | 运行角色，默认 `main`；`triage` 下只允许只读命令与记录写入（AI-10） |
| `--version` | 打印版本 |

`gen`、`build`、`run`、`regress`、`check`、`lsp`、`files`、`list`、`plan`、`config` 支持 `--sim NAME`，省略时使用 `default_simulator`。`validate` 和 `doctor` 默认检查全部实例，指定 `--sim` 可单独检查。全量 `doctor` 中，非默认实例的失败显示为警告。

`judge`、`wave`、`explain`、`status`、`log`、`stop`、`report` 与 `cov merge/report` 用 `--sim` 断言运行记录中的实例。`status` 和 `log` 省略 `--run` 时按 `--sim` 过滤。`rerun` 默认继承原运行实例，可用 `--sim` 换实例并生成新运行 ID。`init` 使用 `--simulator` 来生成配置。

### 1.3 选择参数

用于 `plan`、`gen`、`build`、`run`、`regress` 等需要挑选 case 并展开 job 的命令。`list` 的目录筛选见下文。

| 参数 | 说明 |
|------|------|
| `--case PATTERN`（短写 `-i`） | 按 case 名或别名选，支持通配，可重复（T-09） |
| `--tag TAG` | 只选带此 tag 的 case，可重复；多个 tag 之间为"或" |
| `--exclude-tag TAG` | 排除带此 tag 的 case，可重复，优先于 `--tag` |
| `--group GROUPS` | `list`、`plan`、`run`、`regress` 按组名精确选择，支持逗号分隔和重复传参，多个组之间取并集 |
| `--exclude-group GROUPS` | `list`、`plan`、`run`、`regress` 按组名精确排除，支持逗号分隔和重复传参，优先于 `--group` |
| `--stage LIST` | 按开发阶段选，如 `ready,signoff`；默认 `wip,ready,signoff`（T-19、M-18） |
| `--seed N`（短写 `-s`） / `--seeds SPEC` | 覆盖 case 和全局配置的种子。`SPEC` 如 `"1-5,42"` 或 `"random:10"` |
| `--build MODE` | 只选使用该编译配置的 case |
| `--shard I/N` | 稳定地把 job 分成 N 份，只取第 I 份（1 起计）（T-16，M2） |
| `--shard-seed KEY` | 分片展开 `random:N` 时的共享随机序列标识（未传时回退 `SOLOUVM_SHARD_SEED` 环境变量或 `run_id`） |
| `--allow-empty` | 选择结果为空时返回 0 而不是 2（T-17） |

先按 `--stage` 过滤，再按 `--case`、`--tag`、`--exclude-tag`、`--group`、`--exclude-group`、`--build`，然后展开种子成 job，最后分片。`--group` 匹配 `Case.groups`，可与匹配 `Case.tags` 的 `--tag` 同时使用，两者取交集。`--case` 选中 `planned` 的 case 时报错，选中 `deprecated` 的 case 时照跑并警告（config.md §5.1）。

`--group b2b,p1a` 等同于 `--group b2b --group p1a`。组名首尾空白和空项会被忽略。标签参数中的逗号仍是标签值的一部分。

当前实例选不到用例，而其它已配置实例中有符合选择条件的 `Case.sims` 专属用例时，`SELECT_EMPTY` 的提示会列出实例名，如 `defined for simulators: questa, vcs`。

`--order duration` 按各 case 最近一轮完整结果中的最大 job 耗时降序排列。没有历史数据的 case 排在末尾，同耗时按名称和种子排序。

### 1.4 机器可读输出

`--json` 时，标准输出只有一个 JSON 对象（流式命令为 JSON Lines，每行一个事件）：

```json
{"schema": 1, "command": "list", "ok": true, "data": {"total_cases": 0, "cases": []}, "truncated": null, "next": ["solouvm plan", "solouvm gen"]}
```

出错时：

```json
{"schema": 1, "command": "gen", "ok": false,
 "error": {"code": "CFG_UNKNOWN_KEY", "message": "unknown key 'regres' in CFG",
           "file": "solouvm.conf.py", "line": 12, "hint": "did you mean 'regress'?"}}
```

- `error.code` 是稳定的错误码，完整列表见 [formats.md](formats.md) §8（N-18）；
- `truncated`：输出被截断时给出省略数量与继续查看的命令（N-19），例如 `{"omitted": 1840, "more": "solouvm log burst__4417 --lines 200-400"}`；
- `next`：建议的下一步命令，人类输出模式下以 `[info]  next:` 行打印。

默认的人类输出同样遵守输出上限：列表超过 50 行、日志超过 200 行时截断并提示，用全局参数 `--limit` 调整。多行同构列表统一按横向列对齐打印（数字列右对齐、空值用 `-`，超长文本按词折行控制在 100 列内）；单条详情记录使用竖向 `KEY : VALUE`。

人类模式下，阶段名、普通消息、摘要、`next:` 和警告或错误的正文均从第 9 列开始。超长消息按词折行，续行与该行正文对齐，路径等单个词保留完整。表格、键值详情与原始日志各自保留原有布局。

标准输出不是终端时（被 AI、管道、CI 读取），不输出颜色与控制字符；进度不做原地刷新，改为阶段跳转行、简洁状态行与每完成一个 job 打印一行（N-22）。在交互终端（TTY）下运行 `gen` / `build` / `run` / `regress` / `rerun` / `judge` 时，默认按阶段在底部状态栏上方展开固定高度的可折叠实时视口（滚动展示 hook 中的 `ctx.log()`/`print()` 与最新编译/仿真日志），阶段成功后自动收起为 `[info]  <Stage>  ...`，若阶段失败则保留尾部日志便于排查；传 `-v` 可全程保留展开的完整日志（非终端加 `-v` 亦可流式输出完整纯文本日志）。如需在收起后仍永久保留某条重要信息，可显式调用 `ctx.echo(...)` 或 `solouvm.echo(...)`（`--json` 与 `--quiet` 下自动静默）。

`--json` 模式下，`build` / `run` / `regress` / `rerun` 会按执行进度先输出 `stage_start`、`stage_done`、`hook_start`、`hook_done`、`build_cached`、`build_start`、`build_done`、`progress` 与 `job_done` 等 JSON Lines 事件，最后输出总信封对象。

### 1.5 角色与权限

`--role triage` 下允许的命令（AI-10）：

| 类别 | 命令 |
|------|------|
| 只读 | `uvm diff`、`lint-style`、`list`、`plan`、`files`、`config`、`validate`、`status`、`log`、`explain`、`wave`、`notes`、`history`、`progress`、`schema`、`help`、`completion`、`pkg list`、`triage packet`、`triage status` |
| 记录写入 | `bug add`、`bug update`（只能改自己登记且尚未审查的 bug）、`note add`、`todo add`、`triage write` |

其余命令（`gen`、`build`、`regress`、`rerun`、`stop`、`clean`、`triage plan`、`triage review`、`todo done` 等）一律拒绝，错误码 `ROLE_DENIED`，退出码 2。

### 1.6 执行参数

用于 `build`、`run`、`regress`、`rerun`：

| 参数 | 说明 |
|------|------|
| `-j, --jobs N` | 并行数 |
| `--force` | 允许 job 数超过 `limits.max_jobs`（防止误起大量仿真） |
| `--detach` | 提交后台任务后返回（Z-06）。配置了 `pre:build` hook 的工作区，以及启用了失败数上限、自动重试或失败后自动补波形的运行，需要前台执行 |
| `--wave` | 所有 job 打开波形 |
| `--retry N` | 覆盖 `regress.retry` |
| `--max-fail N` | 失败数达到 N 后停止派发（X-12） |
| `--budget DUR` | 总回归时间预算（如 `"30m"`、`"2h"`），超时后中止派发并标记未完成 |
| `--dry-run` | 只打印将要 push 的文件与在 B 上执行的命令（Z-03） |
| `--rebuild` | 强制重编包级库和主构建。开启复用的 mode 重建稳定键目录，其余 mode 写入新目录 |
| `-ru, --use-build-from [RUN_ID]` | 仅用于 `run`、`regress`、`rerun`。跳过本轮编译，沿用来源的编译键。省略 `RUN_ID` 时取 `latest`，与 `--rebuild` 互斥 |

例如 `solouvm run -i smoke -ru`、`solouvm regress -ru 20261212-083000-1a2b` 和
`solouvm rerun --status fail -ru latest`。`rerun --run` 选择要重跑的 job，`-ru` 独立选择编译来源。

来源必须是同一仿真器实例及内建后端的非 legacy 轮次，并覆盖本轮使用的全部编译模式。
当前执行端的来源编译目录必须存在 `.ok`。校验失败时退出 2，停止本轮执行。
沿用成功时，终端显示一条包含来源与各模式编译键的 `[info]`，本轮 `plan.json` 的
`build_source` 保存 `run_id` 和 `builds`。如果共享编译目录已被原地重建，job 使用目录中的当前产物。

## 2. 准备与查看

### `solouvm init`

在当前目录生成起步项目（Z-01、U-03）：`solouvm.conf.py`、`filelist.py`、`tbspec.py`、`case.py`、系统文档骨架、`.gitignore` 条目，以及按 uvm-style.md 生成的示例 env、agent、test。生成的配置声明 `pkgs` 和 `use`，以项目根的清单作为 `project` 包。默认使用 `fake` 后端，生成后直接 `solouvm regress` 即可跑通。已有同名文件时不覆盖，报错退出。

| 参数 | 说明 |
|------|------|
| `DIR` | 目标项目目录（可选，默认当前目录） |
| `--simulator NAME` | 示例配置使用的后端，默认 `fake` |
| `--agents FRAMEWORK` | 同时生成子 agent 定义模板，支持逗号分隔多值，可选 `claude`、`codex`、`cursor`、`gemini`、`generic`（`claude` 生成 `.claude/agents/solouvm-triage.md`，其余生成 `docs/ai/<framework>/solouvm-triage.md`）（AI-12） |
| `--bare` | 只生成配置文件，不生成示例环境 |
| `--from-existing` | 接入已有 RTL/UVM 工程（详见 [02b-existing-project.md](guide/02b-existing-project.md)）；配套接受 `--dotf`、`--top-dotf`、`--dotf-mode f\|F`、`--top`、`--uvm-test`、`--compile-opts`、`--sim-opts`、`-s/--seed` |

### `solouvm config`（M2）

打印合并后的最终配置，每个值标注来源：`default` / `conf` / `local` / `cli`（C-08）。

| 参数 | 说明 |
|------|------|
| `KEY` | 只看某个键，如 `solouvm config regress.jobs` |
| `--placeholders` | 按字段列出可用占位符。可在项目目录之外运行，与 `KEY` 互斥。 |

`solouvm config --placeholders --json` 在 `data.placeholders` 下返回 `command_templates`、`option_lists`、`package_options` 和 `special` 四组，每组将字段名映射到占位符字符串列表。清单始终完整。

清单在支持绝对路径的字段中列出 `{abs:NAME}` 形式，例如 `{abs:root}`。

### `solouvm files`

默认以两张不折行的表展示解析结果：第一张为包总表（`PKG | SOURCE | PRIORITY | FILES | INCDIR | STATUS`），按包拓扑顺序每包一行（空包也只占一行）；第二张为文件明细表（`PKG | GROUP | PATH`，存在 `outside-root` 或 `--show-excluded` 条目时追加 `NOTE` 列），按包拓扑顺序及包内 `rtl → tb → top` 顺序展示，只列有文件或有排除项的包。明细路径使用项目内相对路径（git 包显示 `<pkg>/<pkg_path>`，外部文件显示 B 端绝对路径并标记 `outside-root`）。

可用 `--incdirs`、`--defines`、`--libs`（及 `-v` 默认展开 include 与宏定义）输出带 `PKG` 列的指令表，只输出非空条目，项目/模式级指令保留在 `PKG config` 段。`--json` 提供 `sources`（保留 `kind`、`use_index`、`priority_source` 等字段）、`entries`、`excluded`、`directives` 和 `total`。`--limit` 只截断文件明细行数（包总表始终完整），`--limit 0` 显示全部。

| 参数 | 说明 |
|------|------|
| `--show-excluded` | 显示被子包归属、托管目录或重复引用排除的条目。跨包物理重复和 `-y` 仍报错，JSON 错误记录附对应排除项。 |
| `--pkg NAME` / `--kind rtl,sim` | 按包名或标签筛选展示和导出，依赖与归属校验仍覆盖整个生效集合。 |
| `--verbose` | 显示 include 和宏定义的来源包。 |
| `--export-f PATH --style abs\|root\|dotslash` | 将选中包的源文件及相关指令导出为 `.f`。默认 `root` 使用项目根相对路径，`dotslash` 加 `./`，`abs` 使用 A 端绝对路径。外部输入始终使用 A 端绝对路径，便于本机工具读取。 |

### `solouvm validate`

只加载与校验配置、文件清单、case、记录，不生成任何文件（Z-10）。问题按 `文件:行` 报告：

```text
case.py:42: error: Case 'burst' is stage 'ready' but has no 'expect' (AI-02)
case.py:57: warning: Case 'neg_len0' uses expect_fail=True; name the expected error (J-20)
cases/axi_wrap.py:18: error: Bug id 3 duplicated in case 'axi_wrap'
solouvm.conf.py:12: error: unknown key 'regres' in CFG; did you mean 'regress'?

3 errors, 1 warning
```

有错误时退出码 2。改完 case 后先跑它，是主 agent 的标准动作。

省略 `--sim` 时检查全部实例，非默认实例缺包记为警告，并提示 `solouvm pkg sync --sim NAME`。默认实例缺包是错误。指定 `--sim NAME` 时只检查该实例，缺包也报错。校验期间不克隆包。

### `solouvm schema [NAME]`（M2）

打印 JSON Schema：`config`、`case`、`records`、`plan`、`results`、`facts`、`packet`、`output`（Z-11）。不带参数时列出可用名称。

### `solouvm list`

按名称排序，列出所有阶段的 case。`ALIAS` 显示别名，未设置时显示 `-`。`GROUP` 显示用例分组，包括 Suite 展开时加入的套件名。`FILE` 显示项目根相对路径和可知的定义行号，`BUGS` 统计该 case 中 `open` 与 `fixed` 的 Bug。

```text
CASE   ALIAS   GROUP    FILE              STAGE  TAGS         OWNER  BUGS
burst  tb_000  nightly  cases/burst.py:8  wip    nightly,axi  lchen     2
smoke  -       -        case.py:4         ready  -            -         0
```

可用 `--case`、`--tag`、`--exclude-tag`、`--group`、`--exclude-group`、`--stage`、`--build` 及 `--owner` 筛选。`--owner` 精确匹配负责人。空选择报 `SELECT_EMPTY`，加 `--allow-empty` 可返回空目录。种子、分片和 `--order duration` 参数请传给 `solouvm plan`。

`--json` 的 `data` 包含 `total_cases` 和 `cases`。每项包含 `name`、`alias`（未设置时为 `null`）、`group`（组名数组，未分组为空数组）、`file`、`line`（未知时为 `null`）、`stage`、`tags`、`owner`（未指定时为 `null`）、`bugs`（`open`、`fixed` 和两者之和 `total`）。`--limit` 截断 `cases`，`total_cases` 仍为匹配总数。

### `solouvm plan`

预览即将执行的 job（case × seed）。命令接受 §1.3 的全部 job 选择参数。`--json` 的 `data` 包含 `total_jobs`、`total_cases` 和 `jobs`，每条 job 包含 `job_id`、`case`、`alias`（未设置时为 `null`）、`seed`、`build`、`tags`、`stage`。job ID 和产物路径使用 case 原名。

使用组筛选时，`plan`、`run` 和 `regress` 的 JSON 响应通过 `data.selection.group` 和 `data.selection.exclude_group` 记录组名数组。生成的 `plan.json` 在 `selection` 中保存同名字段。

```text
JOB          CASE   ALIAS   SEED  BUILD    TAGS         STAGE
burst__4417  burst  tb_000  4417  default  nightly,axi  wip
smoke__1     smoke  -          1  default  -            ready

[info]  2 jobs from 2 cases
```

存在项目根 `testplan.py`（见 [config.md](config.md) §5.6）时，job 表后追加功能点对照：

```text
Testplan:
FEATURE      STAGE  CASES       JOBS  STATUS
fifo_basic   V1     smoke,burst    4  covered
fifo_reset   V1     -              0  gap

[info] 2 features, 1 gaps
```

`CASES` 是 `Testpoint.tests` 与该功能点下所有 `Case(features=...)` 的并集；`STATUS` 为 `covered`（并集非空）或 `gap`（两侧都没有映射）。`JOBS` 是本轮 plan 选中的、属于这些 case 的 job 数，按完整 plan 计算，不受下面 `--limit` 的展示截断影响。

`--limit N` 只截断上面的 job 表；功能点表与 `[info]` 汇总始终输出全部功能点，省略信息只在 `truncated` 中说明 job 表。`--json` 的 `data` 增加 `testplan` 对象：`features[]`（`name`、`stage`、`desc`、`cases`、`jobs`、`status`）与 `summary`（`features`、`gaps`）；即使 job 表被截断，`features[].jobs` 仍按完整 plan 统计。没有 `testplan.py` 时输出不变。

### `solouvm doctor`（M2）

检查环境并逐项给出结论与修复建议（Z-02）：

- A：Python 版本、配置能否加载、生效包目录是否就绪、`make` 是否可用；
- 当前 provider 的 B：ssh 连通性、远端目录可写、`make` / `bash` 存在、超时实现（`timeout` / `gtimeout` / 内置）、仿真器在 PATH 中、`setup` 片段能执行；
- 统一包：每个生效的外部包在 B 端有一条 `external_pkg:<名称>` 检查，要求 `b_path` 目录可读且可进入。A 端镜像必须可读；
- fast compile：slang 是否可用及版本；
- LSF：`bsub` / `bjobs` / `bkill` 是否可用，队列是否存在。

省略 `--sim` 时检查全部实例，非默认实例的失败作为提示。指定 `--sim NAME` 时只检查该实例。必需项失败时退出码为 2。检查期间不克隆包。支持 `--probe-compile`（在 B 上试编最小 SV 模块）与 `--probe-timeout SEC`（探针超时秒数，默认 `60`）。

## 3. UVM 环境

### `solouvm new KIND NAME`

按模板生成组件（U-01），位置见 uvm-style.md §2。`KIND`：

| KIND | 生成 | 必需参数 |
|------|------|----------|
| `agent` | interface、package、txn、cfg、drv、mon、sqr、cov、agent、base_seq | 若 `tbspec.py` 中已有同名 agent，按其描述生成；否则生成带占位信号的骨架 |
| `env` | package、env_cfg、scb、vsqr、env、base_vseq，以及 test package 与 base_test | `--agents a,b` 或使用 `tbspec.py` 中的描述 |
| `test` | `<env>_<name>_test.sv`，并在 `case.py`（或 `cases/`）中登记一个 `stage="wip"` 的 case，带默认的 `Expect(scoreboard="<ENV>_SCB", min=1)`（U-09） | `--env E` |
| `seq` | `<agent>_<name>_seq.sv` | `--agent A` |
| `vseq` | `<env>_<name>_vseq.sv` | `--env E` |

已存在的文件不覆盖，报错退出（`UVMGEN_EXISTS`）；需要按新模板更新已有文件时用 `uvm sync`。新文件会登记到所属 package 的 `<pkg>_files.svh`（U-11），`filelist.py` 不用改（U-07）。

### `solouvm uvm sync`（M2）

按 `tbspec.py` 与当前模板重新生成全部组件，保留用户代码区（U-04、U-05）。

| 参数 | 说明 |
|------|------|
| `--env E` / `--agent A` | 只处理指定组件 |
| `--dry-run` | 等同 `uvm diff` |

输出：更新的文件、新生成的文件、`.orphan` 文件、区域外被手工修改的文件、`tbspec.py` 中已不存在的多余文件。

### `solouvm uvm diff`（M3）

预览 `uvm sync` 的改动，以统一 diff 格式输出（U-10）。

### `solouvm lint-style`（M3）

按 uvm-style.md 检查目录、命名、消息 ID 与禁止事项（U-08），问题按 `文件:行` 报告。

### `solouvm fmt`

格式化项目中的 Python（`.py`）和 SystemVerilog（`.sv`、`.svh`、`.v`、`.vh`）文件。默认写回修改。

| 参数 | 说明 |
|------|------|
| `PATH ...` | 项目根内的文件或目录，支持项目根相对路径与绝对路径 |
| `--check` | 检查格式，发现差异时返回 1 |
| `--diff` | 输出 unified diff，发现差异时返回 1 |
| `--json` | `data.files` 为项目相对路径，`data.changed` 与 `data.would_change` 分别为实际写回和预览中的文件数，`--diff` 附带 `data.diff` |

`--check` 和 `--diff` 均为只读。`fmt` 跳过 main hook。Git 工程中的目录按 Git 跟踪文件筛选，其他工程递归扫描。显式指定的文件也可处理尚未跟踪的文件。外部包目录与指向项目外的路径不参与格式化，扫描跳过符号链接及 `.git`、`.venv`、`venv`、`env`、`__pycache__`、`.solouvm`、`build`、`dist`、`node_modules`。

`fmt.exclude` 默认是 `[]`，可配置按项目根相对路径匹配的排除 glob。命中的文件在读取源码和调用格式化工具之前就被过滤。`--check` 计数、`--diff` 补丁和 JSON 的 `data.files` 均省略这些文件。显式传入被排除的文件或整个排除目录时，终端在 stderr 提示 `skipping PATH (fmt.exclude)`，JSON 则在 `data.skipped` 数组中列出项目根相对路径。跳过本身的退出码为 0。匹配规则见 [config.md](config.md) §2.14。

`fmt.ruff.command` 和 `fmt.svfmt.command` 可直接选择可执行文件。默认值 `None` 启用自动查找。Ruff 依次使用 `SOLOUVM_RUFF`、项目 `.venv/bin/ruff` 和 `PATH` 上的 `ruff`。svfmt 依次使用 `SOLOUVM_SVFMT` 和 `PATH` 上的 `svfmt`。

`fmt.ruff.args` 追加选项到 `ruff format`，例如 `["--line-length", "120"]`。显式列宽优先。省略列宽选项时，Ruff 使用 `ruff.toml`、`.ruff.toml` 或 `pyproject.toml` 中的 `[tool.ruff]` 配置。检测不到这些配置时，`solouvm fmt` 传入 100 列作为回退值。

命令成功返回 0。所选文件需要的工具缺失时返回 2 和 `TOOL_MISSING`，并提示安装位置或环境变量。单文件处理失败时继续处理其余文件，最终返回 2，JSON 的 `data.failed` 通过 `file` 和 `stderr` 记录失败。

格式化 SystemVerilog 时，`fmt` 直接把原文从 stdin 交给 `svfmt`，并通过 `--stdin_name` 传入项目相对路径；不扫描 include 链、不收集宏，也不传 `--define`/`--incdir`。依赖 include 中宏定义的文件由 `svfmt` 自行解析，失败时记入 `data.failed` 并保留原文件，最终返回 2。

`fmt.svfmt.args` 的显式列表整体替换团队参数。`[]` 使用工具自身默认值，省略该键或设为 `None` 时使用下面的团队参数。`SOLOUVM_SVFMT_ARGS` 仍追加到生效的参数列表之后，支持引号保留值中的空格。`--inplace=false` 和 stdin 所需参数由 `fmt` 添加。

默认团队参数来自团队 Neovim 配置。

```text
--failsafe_success=false
--verify_convergence=false
--column_limit 120
-indentation_spaces 4
--alignment_group_boundary blank-lines-and-separator-comments
--assignment_statement_alignment=align
--case_items_alignment=align
--class_member_variable_alignment=align
--distribution_items_alignment=align
--enum_assignment_statement_alignment=align
--formal_parameters_alignment=align
--module_parameter_align_commas
--module_net_variable_alignment=align
--named_parameter_alignment=align
--named_parameter_align_closing_parentheses
--named_port_alignment=align
--named_port_align_closing_parentheses
--named_connection_min_spacing=4
--port_declarations_alignment=align
--module_port_align_commas
--struct_union_members_alignment=align
--formal_parameters_indentation=indent
--named_parameter_indentation=indent
--named_port_indentation=indent
--port_declarations_indentation=indent
--port_declarations_right_align_packed_dimensions=true
--max_dimension_padding=3
--port_declarations_right_align_unpacked_dimensions=true
```

## 4. 生成与执行

### `solouvm gen`

收集、生成全部产物，不 push、不执行。接受选择参数。产物位置见 [architecture.md](architecture.md) §4。

```text
[info]  Generate  planned 2 jobs (run.mk, filelist)     0.34s
[info]  generated run 20261203-204600-03f5 (2 jobs)
[info]  next: make build
[info]  next: make regress
```

### `solouvm build`

gen → push → 在 B 上编译。默认编译所选 case 用到的全部 build mode。

| 参数 | 说明 |
|------|------|
| `--build MODE` | 只编译指定的 build mode，可重复 |
| `--rebuild` | 强制重新编译。开启复用的 mode 重建稳定键目录，其余 mode 写入新目录 |

编译键相同且已编译成功时直接复用并提示 `[build/<mode>] cached (<key>)`（D-06）。交互终端默认在下方状态栏上方实时滚动输出 `build.log`（单模式原样输出，多模式带 `[build/<mode>]` 前缀）；非终端模式下加 `-v` 亦可实时流式输出，`--json` 输出 `build_cached`/`build_start`/`build_done` 事件。编译失败时打印编译日志中第一个错误的位置与上下文，退出码 2（D-03）。

`builds.<mode>.reuse` 默认关闭。开启后，指纹不完整的构建命中也会复用，前台在 stderr 输出带原因的警告，后台写入该轮的 `launch.log`。`build --json` 在发生此类命中时返回 `build_reused_unverified=true`。回归的 `results.json` 和报告也会标记此字段，JSON 中的 `build_reuse_warnings` 保存原因。冷编译和完整指纹命中省略该字段。

开启复用的运行对内置 Git 和 rsync 的每次同步设 300 秒时限。同步超时以 `PROVIDER_FAILED` 退出。模拟器版本命令失败时，指纹会记录该原因。版本探测的传输错误或超时会终止运行。

启用包级库后，库和主构建共享 `-j` 并发额度。`build --dry-run --json` 给出各 mode 的 `lib_builds` 和推送文件，`--rebuild` 重建该 mode 的全部库及主构建。`use("uvm-1.2", lib="uvm12")` 指定库别名，计划、构建目标和失败诊断均使用 `uvm12`。`DEPENDS` 使用包名，指向非库包时只为该库编译提供传递头文件可见性。

迁移独立库时，把跨编译单元共用的宏移到项目或 build mode 的 `defines`。项目 `filelist.py` 不得直接引用 `.solouvm/**`，可通过包的 `INCDIRS` 继承公共头文件，或在工程可见路径存放头文件并配置项目或 build mode 的 `incdirs`。fake 可本地端到端执行。VCS 已验证无库基线和独立编库，修复后回归及主构建消费库待实机验证。xrun 待实机验证。

### `solouvm run` / `solouvm regress`

gen → push → build → run → judge → report。两者流程相同，区别只在默认选择：

| 命令 | 不带选择参数时 |
|------|----------------|
| `regress` | 选择全部可回归的 case（见 config.md §5.1 的 stage 表） |
| `run` | 报错，要求至少给出 `--case`、`--tag`、`--group` 或 `--stage`，避免误跑全量 |

默认阻塞，按顺序显示 `Generate`、`Sync`、`Compile`、`Simulate` 和 `Judge`。对应的内部阶段名 `gen`、`push`、`build`、`run`、`judge` 用于 hook 脚本 `pre_hook_<阶段>.py` / `post_hook_<阶段>.py` 与 `--json` 事件。交互终端在固定高度的视口里滚动显示 hook 与编译、仿真日志，底部状态栏显示当前进度与耗时。阶段成功后自动收起，失败时保留尾部日志，`-v` 可保持展开。结束时汇总运行与 job 结果。管道模式打印阶段行与简洁状态行，`-v` 可实时输出完整编译和仿真日志。`--json` 输出 `stage_*`、`hook_*`、`build_*`、`progress` 与 `job_done` 等 JSON Lines 事件（H-13）。

```text
[info]  Simulate  smoke__1 try1 finished (rc=0)         0.01s
[info]  Simulate  finished 1 job (j=4)                  0.16s
[info]  Judge     evaluating 1 job
[info]  Judge     1/1 passed                            0.01s
```

按 Ctrl-C：终止 B 上本轮全部 job，对已完成的 job 判定并输出报告，退出码 130（Q3）。某个编译模式编译失败时，依赖它的 job 不执行、记为 `error`，其他模式的 job 照常执行，最终退出码 2（D-07）。

### `solouvm rerun`

重跑上一轮（或指定轮次）的部分 job，**使用相同种子**（R-02）。

| 参数 | 说明 |
|------|------|
| `--failed` | 重跑全部失败 job（默认） |
| `--status S` | 只重跑指定状态，如 `--status timeout`，可重复 |
| `--run RUN_ID` | 基于哪一轮，默认 `latest` |
| `--note CASE#ID` | 用某个 bug 记录的种子重跑该 case（M-12，M2） |
| `--wave` | 打开波形 |

`rerun` 产生新的 run_id，结果不覆盖原轮次。

### `solouvm check`（M3）

`check` 用 slang 检查整个编译清单，还可在本地运行 Verible、svlint 和 Verilator。Verilator 按完整编译单元解析依赖并报告项目诊断。Verible 和 svlint 检查清单中项目自有的 `.sv` 和 `.v` 文件，`.svh` 和 `.vh` 通过 include 参与解析。额外检查默认关闭。slang 的用法见 [fast-compile.md](fast-compile.md)。

| 参数 | 说明 |
|------|------|
| `--where local\|remote` | 覆盖 slang 的 `check.where` |
| `--format text\|gcc\|json` | 诊断输出格式。`gcc` 输出诊断行，便于编辑器解析（E-10） |
| `--linters NAME[,NAME...]` | 启用 `verible`、`svlint` 或 `verilator`，可重复指定。与 `check.linters` 取并集 |

例如 `solouvm check --linters verible,svlint --linters verilator` 会启用三个工具。仅在配置中启用的工具缺失时记为 `skipped`。显式指定的工具缺失、名称无效、slang 无法运行或 linter 检查出现错误时退出码为 2。只有 slang 报出错误时退出码为 1。

slang 对 `.solouvm/` 下依赖与生成目录（`packages/`、`build/` 等）里的诊断按路径区分：`warning` 不计入 `warning_count`、不在默认视图逐条打印，单独保存在 `data.dependency_warnings` 并汇总为 `data.dependency_warning_count`；`error` 照常计入并打印，依赖损坏仍会让 `check` 失败。

额外检查诊断的文本格式为 `file:line:col: [linter] severity: message`。默认文本末尾按工具汇总计数。`--json` 的 `data.linters` 按工具提供 `status`（`ok`、`skipped` 或 `failed`）、`errors`、`warnings`、`diagnostics` 和 `ignored`。`--format json` 将同一份数据直接输出。

`check.ignore` 可按工具、项目文件 glob、规则名和行号忽略 linter 诊断。命中的诊断从各输出格式的诊断列表移除，计入对应工具的 `ignored`。错误数、警告数和退出码按剩余诊断计算。忽略数量大于零时，终端在 stderr 显示 `verilator: 13 ignored by check.ignore` 一类的摘要。`--json` 通过 `ignored` 提供计数。配置见 [config.md](config.md) §2.9。

设置 `check.spyglass.enabled = True` 后，`solouvm check` 还会经 SSH 在 Rocky Linux 主机上检查 `rtl/` 下的选定文件。`--where` 继续只控制 slang。SpyGlass 的 `info` 诊断保存在两种 JSON 输出中，文本和 GCC 输出省略它们。`data.linters.spyglass.infos` 汇总剩余 `info` 数，定位诊断的 `rule` 保留 SpyGlass 报告里的规则名。SSH、许可证或锁冲突导致的 SpyGlass 错误随已有检查结果一起输出，退出码为 2。配置见 [config.md](config.md) §2.9。

### `solouvm lsp`

为 `hudson-trading/slang-server` 生成工程相对路径的文件清单与工作区配置，默认仅选中全量构建清单（UVM + `rtl` + `tb` + `top`），同时输出只含 `rtl` 组的备选清单：

- `.solouvm/lsp/filelist.f`：全量清单（含 UVM 包源码、`rtl`、`tb`、`top`，路径相对项目根）；
- `.solouvm/lsp/filelist.rtl.f`：只含 `rtl` 组的备选清单（排除库单元，源码行与 `.solouvm/gen/filelist.rtl.f` 一致，供超大工程按需切换）；
- `.slang/server.json`：workspace 配置，`build` 指向 `.solouvm/lsp/filelist.f`，`buildPattern` 匹配 `.solouvm/lsp/*.f`，`builds` 列出 `full` 与 `rtl`，`flags` 复用 `check.slang_args`，`index` 仅索引工程内的源码与 include 顶层目录（排除 `.solouvm/` 与 `.git/`），`incdirs` 汇总去重后的 include 目录。

| 参数 | 说明 |
|------|------|
| `--sim NAME` | 选择仿真器实例（默认 `default_simulator`） |
| `--check` | 只读检查上述三个文件是否存在且内容与当前配置一致；缺失或过期时退出码为 `1` |
| `--stdout` | 打印三个文件的内容到标准输出，不写盘（与 `--check` 互斥） |

`lsp` 不连接远端、不克隆 Git 包、不修改 `.slang/local/**` 或 `~/.slang/server.json`，且重复运行输出逐字节幂等。受 `--role triage` 禁止。

## 5. 运行中与运行后

### `solouvm status`（M2）

查看运行列表或某一轮的进度（Z-04）。可以在另一个终端执行，也可以用于 `--detach` 之后。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 查看指定运行，省略时列出运行并可用 `--sim` 筛选 |
| `--watch` | 持续刷新，直到该轮结束 |

库模式的 `status --run RUN_ID --json` 返回 `build_ready` 与 `libraries_missing`，按 build mode 报告当前缓存就绪状态和缺失的库。

### `solouvm log JOB_ID`

经 provider 读取某个 job 的日志（Z-05）。只读日志，不涉及波形与调试。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认 `latest` |
| `--try N` | 第几次尝试，默认最后一次 |
| `--tail N` | 只看最后 N 条匹配行。与 `--follow` 连用时仅限制初始输出，`--tail 0 --follow` 只显示新增行 |
| `--lines A-B` | 只看第 A 到 B 行，行号从 1 开始，要求 A ≤ B，不能与 `--around` 同用 |
| `--around N [--context C]` | 第 N 行前后各 C 行，默认 C=30 |
| `--grep REGEX` | 只看匹配的行，带行号 |
| `-f, --follow` | 跟随输出，job 结束后自动退出。配合 `--lines` 或 `--around` 时，只输出指定范围内的行，读到范围末尾即退出 |
| `--build MODE` | 看编译日志而不是 job 日志 |

### `solouvm explain JOB_ID`

一次给出排查一个结果所需的信息（AI-04）：

1. 状态、判定原因、类别；
2. 首条错误及前后 30 行日志；
3. 首条错误与 UVM 消息中 `file(line)` 指向的源码片段（AI-15）；
4. `expect` 逐条检查结果与 J-19 弱信号；
5. 失败签名，以及历史上同签名的失败；
6. 关联的 bug 与上次分诊结论；
7. 这个 case 上次通过的轮次，以及之后的 git 提交；
8. 复现命令。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认 `latest`，输出中写明实际 run_id |
| `--try N` | 默认最后一次尝试 |

### `solouvm wave JOB_ID`（M4）

以文本表格返回波形中指定信号在一段时间内的值（AI-13）。只读查询，不打开 GUI。

```text
solouvm wave burst__4417 --signals tb_top.dut.araddr,tb_top.dut.arvalid --from 1200ns --to 1500ns
```

| 参数 | 说明 |
|------|------|
| `--signals LIST` | 逗号分隔的层次路径，支持 `*` 通配 |
| `--from T` / `--to T` | 时间窗口 |
| `--changes` / `--all` | `--changes` 只输出值变化的时刻（默认）；`--all` 输出全部采样点 |
| `--run RUN_ID` / `--try N` | 指定运行与尝试编号（默认 `latest` / 最后一次） |
| `--limit N` | 最多输出多少行，默认 200 |

本地和 SSH 查询都从有波形的尝试中选择最新一次，扩展名不区分大小写。手动复现目录按数字后缀排序，例如 `tryr10` 优先于 `tryr9`。查询会忽略转换工具生成的临时 VCD。默认直接读取 VCD，FST 通过执行机上的 `fst2vcd` 转换，FSDB 使用 `fsdbreport`。没有波形时可用 `rerun --wave` 生成。

### `solouvm stop`（M2）

终止某一轮在 B 上的全部 job（Q3）；终止后自动执行一次 `judge`。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认为唯一一个仍在进行的轮次；有多个进行中的轮次时必须指定。输出中写明实际终止的 run_id |

### `solouvm judge`

读取事实文件与日志，按**当前**配置与 case 定义判定、汇总、输出报告（J-08）。可反复执行，不重跑仿真。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认 `latest` |
| `--allow-missing` | 未运行的 job 记为 skip 而不是 error（J-09） |
| `--partial` | 回归仍在进行时，只判已完成的 job，结果标为部分结果（J-23，M2）；不加时报 `RUN_ACTIVE` |

### `solouvm report`（M4）

基于已有的 `results.json` 生成其他格式，不重新判定。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认 `latest` |
| `--format text\|json\|junit\|html` | 可重复；默认 `text` |
| `--compare RUN_ID` | 与另一轮对比：新增失败、新修复、仍失败（K-06）；默认按包含已接受分诊结论的最终 `status` 比较 |
| `--compare-mode status\|judged` | 指定 `--compare` 使用最终状态 `status`（默认）还是机械判定 `judged_status` |
| `--gate NAME` | 评估 `CFG["gates"][NAME]` 定义的 CI 门禁；门禁状态为 `fail` 时退出码 1，`pass`/`warn` 时退出码 0 |
| `--baseline RUN_ID` | 为 `--gate` 指定基线 run ID（优先级高于环境变量 `SOLOUVM_BASELINE_RUN` 与 `gates.<name>.baseline`；自动 `clean` 仅保留配置中固定的基线） |
| `-o PATH` | 输出位置 |

存在 `testplan.py` 且该 run 有结果时，text 报告末尾追加功能点通过率（功能点 → case 的映射与 `plan` 相同，是 `tests` 与 `Case.features` 的并集）：

```text
Testplan:
FEATURE      CASES       JOBS  PASSED  PASS_RATE
fifo_basic   smoke,burst    4       3      75.0%
fifo_reset   -              0       0           -
```

`PASS_RATE` 是该功能点下通过的 job 数 / 该功能点下的 job 数，`pass` / `xfail` / `skip` 视为通过。逐功能点的计数按映射次数累计；`summary.jobs` 和 `summary.passed` 按唯一 job 去重，一个 job 同时覆盖多个功能点只计一次。两侧都没有映射的缺口功能点、以及本轮没有跑到任何 job 的功能点显示 `-`。

功能统计携带的位置分三种，结构不同：

- 不带 `-o` 的 `--json`：stdout 的 `data` 增加 `testplan` 对象（`summary` 另含 `jobs`、`passed`、整体 `pass_rate`），stdout 仍只有一个 envelope。
- `-o PATH --format json`：写出的 JSON 报告文件是一个顶层对象，含 `testplan`；stdout 是既有的写出回执 `{"run_id", "formats", "output"}`，不带 `testplan`。
- `--format junit` / `--format html`：报告文件不含功能统计。渲染这两种格式不读取当前 `testplan.py` 与当前 case 目录，历史 run 即使用例已改名也能导出。

带 `-o` 写出 text 报告时文件末尾同样追加功能点表。`--gate` 的 text/JSON 报告也携带同一份功能统计，门禁判定与退出码只由 gate 策略决定。映射来源优先是 run 目录里 `gen` 时保存的 `testplan.json` 快照；旧 run 没有快照时使用当前项目映射，映射已失效（例如用例改名）只输出一条诊断并省略功能统计，基础报告照常成功。没有 `testplan.py` 时输出不变。

### `solouvm history`（M2）

| 用法 | 说明 |
|------|------|
| `solouvm history` | 最近 N 轮：时间、git commit、通过率、耗时（Y-04） |
| `solouvm history CASE` 或 `solouvm history --case CASE`（短写 `-i`） | 按 case 名或别名查询各轮结果（Y-05） |

`history` 和 `status` 的运行列表中，无法确认本地进程状态的轮次标记为 `unknown`，其他轮次照常显示。清理时若遇到不完整的 `launch.pid`，仍会中止并报错。

## 6. case 记录

### `solouvm notes`

跨所有 case 查询记录（M-06、M-07）。不带参数时列出全部未解决的 bug（`open` + `fixed`）与未完成的 todo。

```text
ID       TYPE  STATUS  OWNER    SEED  TITLE
burst#1  bug   open    hw-zhao  4417  WRAP 跨 4K 边界地址回绕错误
burst    todo  -       wp          -  补 narrow transfer 场景（due 2026-11-20）

1 open bug, 0 fixed awaiting verification, 1 todo
```

| 参数 | 说明 |
|------|------|
| `--type bug\|todo\|log\|note` | 可重复 |
| `--status S` | 可重复；`--status all` 显示全部 |
| `--owner NAME` | |
| `--since DATE` / `--until DATE` | 按日期过滤 |
| `--overdue` | 只看逾期 todo |
| `--next-id CASE` | 打印该 case 下一个可用的 bug 编号（M-05a） |
| `--json` | 以 JSON 输出 |

另外接受选择参数中的 `--case`（短写 `-i`）、`--tag`、`--exclude-tag`。

### `solouvm bug add CASE`

登记 bug，写回 case 源文件（M-14）。

```text
solouvm bug add burst --title "WRAP 跨 4K 边界地址回绕错误" --job burst__4417 \
    --owner hw-zhao --body - <<'EOF'
第二拍 addr_q 回绕成 0，见 log 812 行。
EOF
```

| 参数 | 说明 |
|------|------|
| `--title` | 必填 |
| `--seed`（短写 `-s`） / `--run` / `--job` | 复现信息；给 `--job` 时自动取其种子与失败签名 |
| `--owner` / `--link` | |
| `--body TEXT` | 正文；`--body -` 从标准输入读（AI-19） |
| `--author NAME` | 写入者标识，例如子 agent 的编号；不写时为角色名 |
| `--id N` | 不写时取下一个可用编号（在记录锁内分配，M-14） |

输出新 bug 的完整 ID，例如 `burst#3`。`found` 取当天日期，`status` 为 `open`。

### `solouvm bug update CASE#ID`

| 参数 | 说明 |
|------|------|
| `--status S` | 按 config.md §5.2 的状态约束，自动补 `fixed` / `verified` 日期 |
| `--owner` / `--link` / `--append-body TEXT` | `--append-body -` 从标准输入读 |

triage 角色只能修改自己登记、且尚未被审查的 bug。

### `solouvm note add CASE` / `solouvm todo add CASE` / `solouvm todo done CASE#ID`

`note add` 追加调试记录（`Log`，默认）或一般备注（`--kind note`）；`todo add` 追加 todo；`todo done` 标记完成（仅限 main 角色）。命名上与查看日志的 `solouvm log JOB_ID` 区分开。

写入流程统一：获取记录锁 → 定位 `notes=[...]` → 插入 → 重新加载并校验 → 失败则恢复原文件并报错。文件在读与写之间被改动（例如编辑器同时保存）时放弃写入（`RECORD_CONFLICT`）。正文参数都支持 `-` 从标准输入读。

### `solouvm triage plan`

按 `CFG["triage"]` 为某一轮生成分诊任务（AI-05）。只能由 main 角色执行。

```text
TASK                    KIND  CASES     REASON
20261103-101500-a1b2/1  fail  burst     3fa9c2e1 UVM_ERROR ... [AXI_SCB] mismatch
20261103-101500-a1b2/2  pass  axi_wrap  stage=wip
20261103-101500-a1b2/3  pass  smoke     weak signal: sim time 0ns

[info]  3 triage task(s) for run 20261103-101500-a1b2
[info]  next: solouvm triage packet 20261103-101500-a1b2/1
```

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认 `latest` |
| `--pass-policy none\|changed\|all` | 覆盖配置 |
| `--group-by signature\|case\|job` | 覆盖分组方式 |

重复执行时不重复创建已存在的任务。

### `solouvm triage packet TASK`

输出任务的上下文包（markdown），子 agent 的起点（AI-06）。内容见 [ai-workflow.md](ai-workflow.md) §5.2。

| 参数 | 说明 |
|------|------|
| `--run RUN_ID` | 默认 `latest` |
| `--limit N` | 覆盖 `triage.packet_limit` |

### `solouvm triage write TASK`

写入分诊结论（AI-07、AI-16）。

```text
solouvm --role triage triage write 20261103-101500-a1b2/1 \
    --verdict design_bug --confidence high \
    --summary "WRAP 地址计算未对 4K 边界取模，addr_q 第二拍回绕成 0" \
    --evidence "log:812" --evidence "rtl/axi_slv.sv:120" --evidence "wave:1234ns tb_top.dut.addr_q" \
    --bug burst#3 --doc - < triage.md
```

| 参数 | 说明 |
|------|------|
| `--verdict` | `real_pass` / `false_pass` / `design_bug` / `tb_bug` / `spec_unclear` / `env_issue` / `unknown` |
| `--confidence` | `high` / `medium` / `low` |
| `--summary` | 不超过 200 字 |
| `--evidence` | 至少一条；格式 `log:行号`、`文件:行号`、`wave:时间 信号` |
| `--bug` | 关联的 bug，可重复 |
| `--doc FILE` | 调试文档。`--doc -` 从标准输入读（AI-19）。校验必需章节后写到 `triage.debug_dir` 下，默认路径为 `docs/debug/<run_id>/<序号>.md` |
| `--run RUN_ID` | 默认 `latest` |
| `--author NAME` | 写入者标识，不写时为角色名 |

约束：结论必须与任务类型相容——pass 任务只能是 `real_pass` / `false_pass`；失败任务不能是 `real_pass`（AI-08）。同一任务重复写入时，覆盖未审查的上一次结论。任务涉及多个 case 时，Triage 记录写到每个 case（AI-07）。

子 agent 没有写文件的工具，可以用 heredoc 把正文直接接在命令后面：

```text
solouvm --role triage triage write <task> --verdict ... --doc - <<'EOF'
## 现象
...
EOF
```

### `solouvm triage review TASK`

主 agent 审查（AI-09）。

| 参数 | 说明 |
|------|------|
| `--accept` | 接受结论，按 ai-workflow.md §7 更新最终状态 |
| `--reject REASON` | 驳回，理由必填；子 agent 登记的 bug 自动改为 `invalid` |
| `--run RUN_ID` | 默认 `latest` |
| `--author NAME` | 审查者标识，默认 `main` |

### `solouvm triage status`

列出某轮全部分诊任务、结论、置信度、审查状态，未审查与已过期的排在前面（AI-11、AI-20）。存在未审查任务时退出码 1，便于脚本判断"本轮是否已全部审完"。

### `solouvm doc`（M4）

导出 markdown（M-08 ~ M-10、M-21）。

| 参数 | 说明 |
|------|------|
| `-o DIR` | 覆盖 `CFG["doc"]["out"]`，默认输出到 `docs/cases` |
| `--lang zh\|en` | 覆盖 `CFG["doc"]["lang"]` |
| `--with-results` | 附带最近一轮回归结果（默认开启；`--no-results` 关闭） |

导出内容：`index.md`（进度总览、未解决 bug 汇总、case 列表）+ 每个 case 一个 `<case>.md`。目录中由 solouvm 生成、但本次不再产生的旧文件会被删除；非 solouvm 生成的文件不动。

旧工程可用 <code>-o doc&#47;cases</code> 保持原输出路径，也可在项目配置中设置 `doc.out`。使用新默认目录时，已有 `doc/` 文件保留在原位。

### `solouvm progress`（M4）

终端版进度总览（M-20）：各 stage 的 case 数、最近一轮通过率、按 owner 统计的未解决 bug 与 todo、逾期 todo、状态不一致提示（M-22）。

## 7. 其他

### `solouvm cov`（M4）

| 用法 | 说明 |
|------|------|
| `solouvm cov merge [--run RUN_ID] [-o DIR]` | 在 B 上合并该轮通过 job 的覆盖率库（V-03） |
| `solouvm cov report [--run RUN_ID] [--merged-dir DIR]` | 在 B 上生成报告，A 只取回汇总数字并按 `METRIC / COVERAGE` 对齐展示（V-04） |

合并前会核对结果中记录的运行 ID、仿真器和任务归属。重复任务或计划外的任务会导致合并中止。合并优先采用 `chosen_try`。旧结果未记录该字段时，按判定规则选择首次通过的非波形尝试，若没有则选择最后一次非波形尝试。没有尝试记录时按目录查找覆盖率库，跳过带 `.wave` 标记的波形重跑。

### `solouvm bisect CASE`（待定）

在两个 git 提交之间二分，找出引入失败的提交（AI-17）。

| 参数 | 说明 |
|------|------|
| `--seed N` | 用于判断的种子 |
| `--good REV` / `--bad REV` | 默认为该 case 上次通过的提交与当前提交 |

### `solouvm clean`

| 参数 | 说明 |
|------|------|
| 无参数 | 删除 A 与 B 上超出保留策略的轮次，以及不再被任何保留轮次引用的编译目录 |
| `--run RUN_ID` | 只删除指定轮次；破坏性操作不接受 `latest` |
| `--all` | 删除整个 `.solouvm/`（A 与 B），保留用户文件 |
| `--locks` | 显式清除本机进程已退出的残留锁和 `.users` 租约，以及跨主机心跳超过 60 秒未刷新的残留锁和 `.users` 租约（旧格式跨主机 `.users` 记录按记录内过期时间判断）。运行期默认不做跨主机自动接管，跨主机宕机残留须在确认远端进程已结束后显式执行本命令清理 |
| `--passed-jobs` | 仅清理 `history.keep` 保留轮次中已完成且通过的非波形尝试，删除 `sim.log` 和已知仿真中间文件（`transcript`、`ucli.key`、`xrun.history`） |
| `--local-only` | 只清理 A |
| `--dry-run` | 预览本次清理的相对路径，不删除文件，跳过主命令钩子。可与任一清理模式组合，远端检查仍会连接执行机 |

普通 `clean` 从扫描历史到回收缓存期间对本地项目根目录持有排他 `flock`。并发清理历史或登记新运行遇到锁冲突会立即报错，请稍后重试。预览不加锁。其他清理模式、直接修改缓存引用的脚本及从不同本地项目访问同一远端目录的操作仍需自行错开。若删除本地运行中途失败且已丢失 `plan.json`，重试可能保留无法归属的远端缓存。

共享编译库由普通 `clean` 按保留和活动轮次的引用回收，持锁或使用中的目录会保留。`clean --run` 保留共享库，库模式下同时清理该轮独占的主构建目录。预览和删除结果只列出实际存在的构建目录。

`clean --all` 按各轮计划记录的 provider 检查运行和构建活动，同时检查当前远端工作目录中没有本地记录的运行。若记录的 provider 已从配置中移除，预览和清理都会中止。远端进程探测遇到 SSH 连接失败、主机名不匹配或未完成运行的 `launch.pid` 记录不完整时会报错，不能据此判定任务已结束。

`--local-only` 跳过远端检查，只清理本地文件，可能删除仍在远端运行的任务的本地管理记录。本地清理仍会检查 `launch.pid` 记录的本机进程组，即使后台运行尚未产生首个任务的 `job.facts`。

普通 `clean` 按运行计划中记录的 provider 清理远端运行目录、主构建和共享编译库，包括仅存在于远端的缓存。找不到对应运行计划的普通构建只在本地回收。历史目录或构建目录经过符号链接时，自动清理会跳过相应目录。

普通 `clean` 和 `clean --run` 按 SSH 主机、`ssh_opts` 中显式指定的端口（`-p` 或 `-o Port`）和工作目录区分远端缓存。未显式指定端口时，清理不会解析 SSH 配置文件中的默认值。保留轮次会保护本地副本和同一远端工作目录中的缓存，其他执行机的同名缓存仍可回收。普通清理先检查主构建，再检查共享库。预览只忽略同一执行机上预计删除的主构建引用。保留的远端主构建仍引用共享库时，清理会保留该库及其本地副本。内置 UVM 缓存由各执行机独立检查本机引用、锁和租约。

`solouvm clean --dry-run --json` 在 `data.would_remove` 中列出候选路径，`data.removed` 为空。预览反映检查时的状态，实际清理会重新检查活动运行和锁。远端运行删除失败时会保留对应的本地运行记录，连接恢复后可以重试。已经清理的其他目录不会回滚。

`clean --passed-jobs` 保留判定结果、运行事实、失败尝试日志、波形和覆盖率。已删除的原始日志将无法查看或用于重新判定。

### `solouvm help TOPIC`（M4）

输出内置的离线文档（Z-12），内容与 `docs/` 一致，例如 `solouvm help verdict`。不带参数时列出主题。

### `solouvm update`

联网从 Git 仓库更新当前 `solouvm` CLI 安装（调用仓库根目录的 `install.sh`；离线场景请直接获取新版目录后执行 `./install.sh`）。受 `--role triage` 禁止。

| 参数 | 说明 |
|------|------|
| `--repo URL` | Git 仓库地址（默认：`https://github.com/zhangwwpeng/solouvm`） |
| `--ref REF` | 指定分支、标签或完整的 Git 提交哈希 |
| `--user` / `--system` | 指定更新为用户级（`~/.local`）或系统级（`/usr/local`）；不传时优先沿用 `.install-meta` 记录 |
| `--prefix DIR` | 安装或更新到自定义前缀目录 |
| `--python PATH` | 指定目标 Python >= 3.10 解释器路径 |
| `--dry-run` | 只打印计划执行的 git 与安装命令，不实际下载或修改安装 |

### `solouvm completion SHELL`

输出静态命令行补全脚本（支持 `bash` 或 `zsh`），从 CLI 解析器定义直接生成、零外部运行时依赖。只读命令，允许在 `--role triage` 下执行。

- 执行 `./install.sh`（以及 `solouvm update`）时，会自动生成并安装到 `<prefix>/share/zsh/site-functions/_solouvm` 与 `<prefix>/share/bash-completion/completions/solouvm`（`--uninstall` 时同步清理）。
- 也可在当前会话中手动临时启用：

```bash
source <(solouvm completion zsh)        # zsh
eval "$(solouvm completion bash)"       # bash
```

### `solouvm pkg list | sync | update`

管理默认仿真器实例在 `use` 中选择的包，声明放在 `pkgs`。三个子命令均接受 `--sim NAME` 选择实例，或 `--all` 操作全部实例用到的包。

| 子命令 | 说明 | `--role triage` |
|--------|------|------------------|
| `solouvm pkg list` | 只读检查包状态、优先级、依赖、`filelist.py` 和本地 commit。`SIMULATORS` 列列出引用该包的实例。 | 允许 |
| `solouvm pkg sync [NAME...]` | 克隆缺失的 git 包（已有目录直接跳过），并校验 `PRIORITY` 与 `DEPENDS` 顺序 | 禁止 |
| `solouvm pkg update [NAME...]` | 重新克隆并原子替换指定或全部 git 包（跳过本地 `path` 包） | 禁止 |

## 8. 手动模式

不经 solouvm 执行时，生成物可以直接用 `make`（N-03）。手动入口 `.solouvm/Makefile` 指向最近一次 `gen` 的轮次（`latest`）：

```bash
solouvm gen --tag nightly                     # A
# 把项目同步到 B，在 B 的项目根：
make build
make -j16 regress                             # 或 make run/burst__4417
make TRY=r1 WAVE=1 run/burst__4417            # 带波形复现，写到新目录，不覆盖原始结果
make -f .solouvm/runs/<run_id>/run.mk TRY=r2 run/burst__4417   # 复现指定轮次
# 回到 A（结果文件需能被 A 读到，例如共享盘，或配置了 provider）：
solouvm judge
```

编译失败时 `make build` 返回非 0，`make build && make regress` 会在编译失败处停下（D-07）。

## CI

The Gitea Actions job installs nothing system-wide: `zsh`, `shellcheck` and
`python3-venv` are pre-installed on the runner, and the suite runs in a throwaway venv.
