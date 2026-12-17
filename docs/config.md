# 配置参考

本文涵盖项目配置 `solouvm.conf.py`、本地覆盖、文件清单 `filelist.py` 和 case 定义 `case.py`。需求编号见 [requirements.md](requirements.md)。

> 本文描述配置键、类型及默认值。

## 1. 文件与查找

| 文件 | 导出 | 是否入库 | 作用 |
|------|------|----------|------|
| `solouvm.conf.py` | `CFG = {...}` | 入库 | 项目配置；它所在的目录即项目根 |
| `solouvm.local.<user>.py` | `LOCAL = {...}` | 可入库 | 按用户名加载的团队成员配置 |
| `solouvm.local.py` | `LOCAL = {...}` | 不入库 | 个人覆盖：用哪个 provider、主机、远端目录、并行数 |
| `filelist.py` | `FILES = {...}` 或 `files()` | 入库 | 编译文件，分组 |
| `case.py` | `CASES = [...]` 或 `cases()` | 入库 | case 定义及其记录 |
| `cases/*.py` | 每个文件 `CASE = Case(...)` | 入库 | 可选：一个 case 一个文件（M-15） |
| `tbspec.py` | `ENVS = [...]` | 入库 | UVM 环境描述，供 `solouvm new` / `uvm sync` 生成组件（U-02），见 §6 |
| `pre_hook_<阶段>.py` / `post_hook_<阶段>.py` | `hook(ctx)` | 入库 | A 端 hook，可放项目根目录或 `hooks/` 下；支持 `main`/`gen`/`push`/`build`/`run`/`judge`，可用 `--no-hooks` 跳过；`ctx.log()` / `print()` 归入阶段视口随成功收起，`ctx.echo()` / `solouvm.echo()` 永久显示在终端（W-01..W-03） |

规则：

- solouvm 从当前目录逐级向上查找 `solouvm.conf.py`；`-c PATH` 可指定文件或其所在目录（C-01）。
- 项目根出现 `solouvm.py` 时直接报错：它会遮蔽 solouvm 库本身（C-05）。
- 所有配置文件都是普通 Python 模块，可以 import 项目里的其他模块、读环境变量、做计算。solouvm 只看最终导出的值。
- 配置里的相对路径一律相对项目根。

## 2. `solouvm.conf.py`

### 2.1 完整示例

```python
from solouvm import Waiver

CFG = {
    "project": "axi_vip",
    "default_simulator": "vcs",
    "simulators": [
        {"name": "vcs", "builtin": "vcs", "setup": "module load vcs/2025.06", "provider": "farm"},
        {"name": "fake", "builtin": "fake", "provider": "local"},
    ],
    "top": "tb_top",
    "uvm_test": None,
    "incdirs": ["ip/common/include"],
    "defines": ["SIM"],

    "builds": {
        "default": {},
        "gate": {"defines": ["GATE_SIM"], "compile_opts": ["+delay_mode_zero"]},
        "cov":  {"coverage": True},
    },

    "regress": {
        "seeds": "random:1",
        "jobs": 16,
        "retry": 1,
        "wave_on_fail": "per_signature",
        "max_fail": None,
        "budget": None,
    },

    "run": {
        "timeout": "30m",
        "hang": "10m",
        "opts": ["+UVM_VERBOSITY=UVM_LOW"],
        "env": {"AXI_VIP_DATA": "${PROJ_DATA}/axi"},     # 写进生成物，在 B 上展开
    },

    "checks": {
        "max_uvm_error": 0,
        "max_uvm_fatal": 0,
        "max_uvm_warning": None,
        "fail_regex": ["TEST FAILED"],
        "pass_regex": [],
        "env_fail_regex": ["Failed to obtain license"],
        "waivers": [
            Waiver(id="AXI/OUTSTANDING", reason="vendor VIP 已知告警，见 JIRA-88"),
        ],
    },

    "job": {
        "pre": "ulimit -c 0",
        "post": "",
    },

    "providers": {
        "farm": {
            "launcher": {"kind": "lsf", "queue": "normal", "resources": "rusage[mem=8000]"},
        },
    },

    "check": {"slang": "slang", "uvm_src": "${UVM_HOME}/src", "exclude": ["ip/encrypted/**"]},
    "case_dirs": ["cases"],
    "pkgs": {"project": {"path": "."}},
    "use": [use("project")],
    "system_doc": ["docs/verif/system.md"],
    "triage": {"pass_policy": "changed", "packet_limit": 20000, "debug_dir": "docs/debug"},
    "doc": {"lang": "zh", "out": "docs/cases"},
    "history": {"keep": 50},
    "limits": {"max_jobs": 2000},
    "plugins": [],
}
```

### 2.2 顶层键

| 键 | 类型 | 默认值 | 说明 | 需求 |
|----|------|--------|------|------|
| `project` | str | 项目根目录名 | 出现在报告与导出文档中 | |
| `gates` | dict | `{}` | 命名 CI 门禁策略（`report --gate`），见 2.12 | |
| `simulators` | list[dict] | 必填 | 仿真器实例列表，见 §2.7 | S |
| `default_simulator` | str | 单条目时取其名称 | 两个及以上条目时必填，值须为已声明的实例名 | S |
| `top` | str | 必填 | 顶层模块名，`{top}` 占位符取此值 | |
| `uvm_test` | str \| None | `None` | case 未写 `uvm_test` 时的默认值 | |
| `incdirs` | list[str] | `[]` | 全局 `+incdir+`，作用于所有分组 | |
| `defines` | list[str] | `[]` | 全局 `+define+`，写法 `"NAME"` 或 `"NAME=VALUE"` | |
| `builds` | dict | `{"default": {}}` | 编译配置，见 2.3 | D-02 |
| `regress` | dict | 见 2.4 | 回归参数 | |
| `run` | dict | 见 2.5 | 单个 job 的运行参数 | X |
| `checks` | dict | 见 2.6 | 判定参数 | J |
| `job` | dict | `{}` | B 端 hook：`pre` / `post` shell 片段 | W-04 |
| `hooks` | dict | `{"pre_build": {"trust_no_output": False}}` | A 端 hook 行为配置，见 2.13 | |
| `providers` | dict | `{}` | 命名 provider，见 2.8 | H-01a |
| `provider` | str | `"local"` | 默认使用哪个 provider；通常留给 `solouvm.local.py` 设置 | |
| `check` | dict | 见 2.9 | fast compile 参数 | E |
| `fmt` | dict | 见 2.14 | `solouvm fmt` 的文件排除规则和格式化工具配置 | |
| `case_dirs` | list[str] | `[]` | 自动收集 `cases/*.py` 的目录 | M-15 |
| `pkgs` | dict | 隐式 `project` | 包声明，见 §2.6 | |
| `use` | list | `[use("project")]`（省略 `pkgs` 时） | 生效包列表，显式声明 `pkgs` 时在全局或每个实例提供 | |
| `system_doc` | list[str] | `[]` | 项目级验证说明文档，附在每个分诊上下文包中 | AI-03 |
| `triage` | dict | 见 2.10 | 分诊策略 | AI-05 |
| `doc` | dict | `{"lang": "zh", "out": "docs/cases"}` | 导出文档的语言与默认输出目录 | M-08 |
| `history` | dict | `{"keep": 50}` | A 端保留最近多少轮结果 | Y-06 |
| `limits` | dict | `{"max_jobs": 2000}` | 单条命令最多派发的 job 数，超出需加 `--force` | T-18 |
| `plugins` | list[str] | `[]` | 第三方 provider / 后端的导入路径，如 `"myflow.SlurmLauncher"` | H-15 |
| `uvm` | dict | `{"templates": None}` | 项目覆盖的 UVM 模板目录；整个项目只能有一套（U-06） | U-06 |

未知键直接报错，并提示最接近的合法键（C-04）。

### 2.3 `builds`

每项是一套独立的编译配置，编译产物放在 `.solouvm/build/<模式>/<实例>/<编译键>/`（D-05）。编译键相同且已编译成功时直接复用（D-06）。

| 键 | 类型 | 默认值 | 说明 |
|----|------|--------|------|
| `defines` | list[str] | `[]` | 追加到全局 `defines` |
| `incdirs` | list[str] | `[]` | 追加到全局 `incdirs` |
| `compile_opts` | list[str] | `[]` | 追加到后端编译命令 |
| `run_opts` | list[str] | `[]` | 用这套编译的 job 运行时追加的参数 |
| `coverage` | bool | `False` | 打开后端定义的覆盖率编译、运行参数（V-01） |
| `timeout` | str | `"2h"` | 编译超时 |
| `reuse` | bool | `False` | 允许跨轮次复用指纹不完整的构建产物 |
| `incremental` | bool | `False` | 启用 VCS、Questa qrun、xezim 或 Verilator 的原生构建复用 |

`default` 总是存在；case 不写 `build` 时使用它。

用 `"builds": {"default": {"reuse": True}}` 为 `default` 模式显式启用复用。B 端检查成功标记和所需产物。命中时跳过编译，指纹变化或产物缺失时重新编译。包级库键还记录库包的 Git commit 和目录文件内容。

指纹不完整时仍使用可计算部分生成跨轮次稳定的键。命中时会输出包含原因的警告，`results.json` 和报告会标记 `build_reused_unverified=true`。例如，宏展开的 include 或无法探测的工具版本可能导致部分改动无法触发重编。开启复用时，`--rebuild` 等待消费者释放缓存并在稳定键目录重编，后续普通运行可直接复用新产物。关闭复用时，`--rebuild` 使用新目录。

设置 `builds.<模式>.incremental = True` 即启用复用。B 端按编译单元记录上次成功构建的输入路径、SHA-256、整秒 mtime 和 B 时钟水位。已声明的项目 `.sv` 和 `.v` 内容变化时，推进变更文件的 mtime 后在原目录增量编译。源文件清单或头文件解析结果变化时，冷编受影响的单元和依赖它的产物。构建失败后，下次编译会清理该单元的残留状态。

项目根包 `{"path": "."}` 的输入范围由文件清单、已知 include 目录及编译选项确定。普通复用和原生增量同时存在时，`--rebuild` 也将同一配置的另一类构建作废。温编和复用保留未经核验的警告，报告与 gate 读取运行结果中的同一事实。

- VCS 保留 `vlogan -incr_vlogan` 的分析状态以及 `vcs -Mdir=<构建目录>/csrc -Mupdate` 的对象。编译进程只收到工具、许可和系统所需的环境变量。站点专用变量可在 provider 的 `setup` 中通过 `SOLOUVM_VCS_ENV` 以空白分隔列出。`--rebuild` 清除旧 `csrc` 并使用 `-noIncrComp`，分析阶段也关闭增量。
- Questa qrun 使用稳定的 `qrun.out` 和默认增量。内置仿真命令在每次 job 尝试的目录中使用私有的 `qrun.out` 副本。`--rebuild` 使用 `-noincr`。上游库签名变化时，下游库和主快照也使用 `-noincr` 冷编。`-mfcu` 下单个文件变化可能触发整个编译单元的分析。
- xezim 的 `--compile` 只检查源码。带源码的仿真使用 `--cache --cache-dir`，每个 job 使用私有可写副本。共享缓存按工具版本、编译选项、覆盖率和 top 等构建条件隔离。在锁内校验和复制快照，成功的 job 在锁内合并新增和变化的条目，按发布时间保留最近的 32 个顶层条目。发布时用 `.dirty` 标记，成功后留下只读缓存文件和 `.ok` 校验清单。脏快照或校验失败的快照会自动丢弃，`--rebuild` 可主动清空。源码语义变化通常会生成新的条目并重新 elaboration。内置仿真命令在 job 目录用 `-F` 读取构建文件清单，波形和覆盖率也写入 job 目录。
- Verilator 保留稳定的 `--Mdir`，启用 `--output-split` 和 `--skip-identical`。未指定 `--output-split N` 或 `--output-split=N` 时，默认拆分阈值为 `20000`；传入 `--output-split=N` 时，会在调用 Verilator 前自动规范化为 `--output-split N`。源码变化时 Verilator 重新处理整套设计，增量发生在生成的 C++ 对象层。完全相同的输入可跳过 Verilation。B 端 `PATH` 中有 `ccache` 时，默认通过 `OBJCACHE=ccache` 跨构建复用 C++ 对象，已设置的 `OBJCACHE` 优先。`--rebuild` 设置 `CCACHE_RECACHE=1`，在使用可写 ccache 时强制重新编译并刷新缓存条目。删除源码触发冷编，修改 top 或编译选项使用新的 `--Mdir`。自定义 Verilator 构建命令应保留 `--Mdir {build_dir}`。

构建、共享库与增量会话使用 `.lock` 目录和 `.users` 租约保护并发访问，并每 5 秒刷新心跳。运行期仅对本机已退出进程（按启动标识、PID 与启动时间判定）自动回收残留锁与租约，默认**不做跨主机自动接管**；跨主机宕机导致的残留须在确认远端进程已结束后通过显式 `solouvm clean --locks` 清理（仅清理跨主机心跳超过 60 秒未刷新的记录）。

### 2.4 `regress`

| 键 | 类型 | 默认值 | 说明 | 需求 |
|----|------|--------|------|------|
| `seeds` | list \| str | `"random:1"` | 列表：固定种子；`"1-5,42"`：范围；`"random:N"`：随机 N 个。不接受裸整数，避免 `3` 与 `[3]` 混淆 | T-06 |
| `jobs` | int | `4` | 并行数（`make -j`） | X-08 |
| `retry` | int | `0` | 失败后最多重跑次数 | R-01 |
| `retry_on` | list[str] | `["error"]` | 哪些状态会触发 retry；默认只重试环境失败 | R-01 |
| `wave_on_fail` | `False` \| `"per_signature"` \| `"all"` | `False` | 失败 job 用相同种子加波形再跑一次；`per_signature` 每个签名只挑一个代表 job。以 AI 分诊为主时建议 `per_signature` | R-03 |
| `max_fail` | int \| None | `None` | 失败数达到后停止派发 | X-12 |
| `budget` | str \| None | `None` | 回归总时长上限，如 `"8h"` | X-19 |

retry 使用相同的种子。同种子下设计失败必然复现，所以 `retry_on` 默认只含 `error`（环境失败）；机器负载导致的超时可以加上 `"timeout"`。`--detach` 时不自动 retry（R-01）。

随机种子在 plan 阶段生成后写入 `plan.json`，同一份 plan 重跑种子不变（T-08）。

### 2.5 `run`

| 键 | 类型 | 默认值 | 说明 | 需求 |
|----|------|--------|------|------|
| `timeout` | str \| int | `"20m"` | 墙钟超时；`"90s"` / `"30m"` / `"2h"` / 秒数 | X-02 |
| `hang` | str \| None | `None` | 日志多久不增长视为挂死 | X-15 |
| `opts` | list[str] | `[]` | 所有 job 追加的运行参数 | |
| `env` | dict[str, str] | `{}` | 所有 job 的环境变量 | X-07 |
| `mem_limit` | str \| None | `None` | 单 job 内存上限，如 `"16G"` | X-18 |

### 2.6 `checks`

| 键 | 类型 | 默认值 | 说明 | 需求 |
|----|------|--------|------|------|
| `max_uvm_error` | int | `0` | UVM_ERROR 上限 | J-03 |
| `max_uvm_fatal` | int | `0` | UVM_FATAL 上限 | J-03 |
| `max_uvm_warning` | int \| None | `None` | UVM_WARNING 上限，`None` 表示不检查 | J-03 |
| `fail_regex` | list[str] | `[]` | 命中即失败 | J-01 |
| `pass_regex` | list[str] | `[]` | 只能挽回"缺 Report Summary" | J-04 |
| `env_fail_regex` | list[str] | 后端的 `license_regex` | 命中记为环境失败；在 A 上用 Python 正则匹配 | X-16 |
| `sim_errors` | bool | `True` | 是否把仿真器自身错误、SVA 失败计入判定 | J-15 |
| `waivers` | list[Waiver] | `[]` | 豁免规则，见 §5.4 | J-14 |

case 可以用 `Case(checks={...})` 覆盖其中任意键（T-05）；`waivers` 为追加，不是替换。

### `pkgs` 与 `use`

`files`、`validate`、`gen`、`build`、`run`、`regress` 和 `check` 使用以下统一包配置。

```python
from solouvm import use

CFG = {
    "top": "tb_top",
    "simulators": [{"name": "fake", "builtin": "fake"}],
    "pkgs": {
        "project": {"path": ".", "kind": "sim"},
        "rtl": {"dir": "rtl", "kind": "rtl"},
        "shared": {"path": "$LOCAL_IP", "b_path": "/farm/ip", "kind": "vip"},
        "legacy": {"dotf": "ip/legacy.f", "depends": ["rtl"]},
    },
    "use": [use("rtl", priority=10), use("legacy"), use("project")],
}
```

包来源可以是 Git URL 简写、`{"git": URL, "ref": REF}`、`path`（也可写 `dir`）或 `dotf`。Git 来源使用 `.solouvm/packages/<name>`，支持 `ref` 和检出内的相对 `subdir`。`solouvm pkg sync` 克隆缺失的 Git 包，`solouvm pkg update` 刷新现有检出。`path` 与 `dotf` 在 A 端展开环境变量。项目外的包须在 A 端可读，并声明字面绝对 `b_path` 供 B 使用。`kind` 可用任意非空字符串，只供展示和筛选。

显式 `pkgs` 的生效包由 `use` 决定。仿真器条目中的 `use` 整份替换全局列表。`DEPENDS` 要求被依赖的包排在前面，当前可排入的包按 `priority`、`use` 索引排序。优先级依次取 `use(priority=...)`、包声明值、默认 100。目录包在 `filelist.py` 声明 `PRIORITY`、`DEPENDS`、`LIB`，还可声明 `INCDIRS`、`DEFINES`、`PUBLIC_DEFINES`、`OPTIONS`。`dotf` 包在声明中使用 `priority`、`depends`、`lib`。`use(depends=[...])` 为当前选择追加按包名指定的依赖，适用于 Git、本地目录和 `dotf` 包。依赖仍须出现在当前生效的 `use` 中。`use(opts=...)` 为预留字段。

`use("vip", lib=True)` 将选中的具名包编成同名独立库。省略 `lib` 或填写 `None` 时，继承包自己的布尔 `LIB` 或 `lib` 声明，默认关闭。`use("vip", lib=False)` 为当前仿真器关闭该库。包名不符合库名规则时，可用 `use("uvm-1.2", lib="uvm12")` 指定别名。库名须匹配 `[A-Za-z_][A-Za-z0-9_]*`，`work`、`std`、`ieee` 及大小写重名不可用。`DEPENDS` 仍按包名声明，例如 `DEPENDS = ["uvm-1.2"]`。计划、构建目标、工具映射和构建日志使用库名。隐式 `project`、含 `top` 输入的包和空包启用库时会报 `CFG_INVALID`。

库单元按包解析顺序读取自身及所有传递依赖的 `INCDIRS` 和 `PUBLIC_DEFINES`，包括非库包及其依赖。库直接依赖另一个库时，后者须先就绪。主构建可见全部包的 `INCDIRS` 和 `PUBLIC_DEFINES`。库键追踪本单元实际引用的递归头文件。

库自身的 `DEFINES` 与分析用 `OPTIONS` 只用于本库。可用 `PUBLIC_DEFINES = ["UVM"]` 导出下游编译需要的宏。若同一单元内的包声明、项目 `defines` 或任一 `builds.<mode>.defines` 与导出宏同名且声明不同，配置会报 `CFG_INVALID`。独立编译进程各自处理源码中的宏定义。

VCS 将库的 `OPTIONS` 中的 C/C++ 源、对象文件、归档和共享库，以及 `-CFLAGS`、`-ccflags`、`-LDFLAGS`、`-ldflags` 转给主构建的 `vcs` 链接阶段。`{pkg_root}` 路径按主构建目录重新计算。主构建的 `-f`、`-F`、`-v`、`-y`、宏和包含目录等分析选项传给 `vlogan`，`-cm`、`-timescale` 等共用选项传给两个阶段。各阶段保持其参数的顺序和操作数。

Questa 为每个库单独运行 `qrun -compile -makelib`，库的 `OPTIONS` 传入 `-makelib` 块。`-vlog.ext=+.pkg` 等 qrun 文件类型选项通过 `builds.<模式>.compile_opts` 放在 `-makelib` 之前。`solouvm-modelsim.ini` 提供本库和可见依赖的映射，并继承厂商安装中的库映射。主构建通过 `-reflib` 引用已编译的库并生成优化快照。Questa 的 `others` 库名保留给映射文件。

库划分适合 RTL/IP 等自包含包。仿真器把每次编译调用视为独立编译单元：UVM/VIP 等 tb 侧包若依赖“同一次编译调用里定义的类型或宏”，拆成库前必须给每个使用方补显式 `import`，或把这些文件一起放进同一库；否则主构建会报类型/宏不可见。未完成迁移时，保持这些包在主构建中。

对于没有也不适合放置 `filelist.py` 的目录或 Git 包（如外部共享只读源码 `${UVM_HOME}`），可在 `pkgs.<name>` 中直接声明内联清单键。`files`、`incdirs`、`defines`、`public_defines`、`options` 分别对应 `filelist.py` 中的大写声明，类型均为 `list[str]`。`path` 允许在 A 端展开环境变量，`b_path` 必须是字面绝对路径。内联清单和 `filelist.py` 互斥，同时存在会报 `CFG_INVALID`。内联 `files` 和 `incdirs` 只接受包内相对路径，沿用 glob、`-f` 和 `-v` 展开及越界和重复校验。

包的 `OPTIONS` 和内联 `options` 支持 `{pkg_root}`，例如 `OPTIONS = ["-CFLAGS", "-I{pkg_root}/src", "{pkg_root}/dpi/x.cc"]`。每项使用声明该项的包根，生成编译命令时以 build 目录为基准。B 端执行使用外部包的 `b_path`，能确定 B 端执行目录时生成相对路径，否则使用绝对 `b_path`。其它 `{...}`、`${pkg_root}` 和 `{{pkg_root}}` 保留原样。

统一包构建仍需确认 B 端项目根。Build key 使用展开前的 option token。通过 option 引用文件不会自动将其加入内容跟踪，文件内容仍按已有的清单和目录规则纳入 build key。

新模型的清单只接受包内相对路径。`-f` 从包根解释清单内容，`-F` 从清单所在目录解释，`-v` 可引用单文件。启用编译库的包也可通过 `-y` 引用包内库搜索目录。绝对路径、变量、`~` 和越界会报错。父包的 glob 自动排除子包文件，显式引用子包文件会报错。项目 `filelist.py` 不得直接引用 `.solouvm/**`。复用公共头文件时，可在所属包声明包内 `INCDIRS`，由依赖方继承，或将公共头文件放到工程可见路径并配置项目或 `builds.<mode>.incdirs`。省略 `pkgs` 时，项目根 `filelist.py` 作为隐式 `project` 包读取并应用同一语法。使用编译库时须迁入具名包。迁移旧键见 §4.5。`doctor` 检查生效的外部包在 B 端的 `b_path`。

### 2.7 `simulators`

运行 `solouvm config --placeholders` 查看命令模板、参数列表、包选项和特殊占位符的字段清单。加 `--json` 可获取结构化清单。该命令可以在项目目录之外运行。

每条记录声明唯一的 `name`（小写字母开头，其余可含小写字母、数字、`_`、`-`，最多 64 字符）、可选 `builtin`、`overrides`、`setup` 和 `provider`。`builtin` 可取 `vcs`、`xrun`、`questa`、`xezim`、`verilator` 或 `fake`，实例名与内置名相同时仍须显式指定 `builtin`。例如 `{"name": "vcs", "builtin": "xrun"}` 使用 Xrun 工具链。

省略 `builtin` 时，`overrides` 必须提供 `build`、`run`、`simv`、`seed`、`wave`。覆盖率和波形可另填 `cov_merge`、`cov_report`、`wave_export`。配置在加载时验证全部条目的命令、占位符和正则。

实例可在 `overrides` 同级写下列项目配置。省略时继承全局配置，每次切换实例都从全局配置合并。

| 键 | 实例覆盖规则 |
|----|--------------|
| `use` | 整份替换全局 `use`，选择全局 `pkgs` 中声明的包。 |
| `top` | 用非空字符串替换全局顶层模块名。 |
| `defines` / `incdirs` | 全局列表在前，实例列表在后，按首次出现顺序去重。 |
| `builds` | 按编译模式递归合并，可追加模式或只改某个字段。 |
| `run` | 递归合并字典，列表和标量替换。例如 `env` 逐项合并，`opts` 整体替换。 |
| `checks` | 逐键覆盖，`waivers` 追加。`Case(checks=...)` 在实例之上应用同一规则，`max_uvm_warning=None` 解除限制。 |

生成、同步和运行使用选中实例的包。需要不同 Git URL、`ref` 或 `subdir` 时，分别声明包名并在实例中选择。`LOCAL["simulators"]` 按实例名合并，`LOCAL["pkgs"]` 按包名合并。切换来源类型时清理旧来源专用字段。

`defines`、`checks` 的字符串以及 `run.opts` 支持 `{pkg_commit:NAME}`。A 端用选中实例所引用包的克隆目录 `.solouvm/packages/NAME` 中的 Git HEAD 前 12 位替换，例如 `defines: ["VIP_REV={pkg_commit:vip}"]`。没有克隆时替换为 `absent`，名称不在实例生效包集合中时配置加载失败。

将旧 `simulator` 改为 `default_simulator`，并将旧 `sim` 搬到对应条目的 `overrides`。将 `module load` 等仿真器专用环境移到条目 `setup`。

| 键 | 说明 | 示例（VCS 内置值） |
|----|------|--------------------|
| `build` | 编译命令 | `vcs -full64 -sverilog {ntb_opts} -timescale=1ns/1ps -f {filelist} -top {top} -o {simv}` |
| `run` | 运行命令 | `{simv}` |
| `simv` | 编译产物文件名 | `simv` |
| `seed` | 种子参数 | `+ntb_random_seed={seed}` |
| `wave` | `WAVE=1` 时追加的运行参数 | `+fsdb+all=on` |
| `cov_build` / `cov_run` | 覆盖率编译、运行参数 | `-cm line+cond+fsm+tgl+branch` / `-cm line+cond+fsm+tgl+branch -cm_dir {job_dir}/cov.vdb` |
| `ntb_opts` | 内置 VCS 编译命令使用的选项字符串 | `-ntb_opts uvm-1.2` |
| `error_regex` | 仿真器自身错误模式 | `^Error-\[`、`^Fatal:`、`Offending '` |
| `license_regex` | license 失败模式，作为 `checks.env_fail_regex` 的默认值 | `Failed to obtain license` |
| `time_regex` | 从结束打印中取仿真结束时间，第 1 个分组为时间值（J-21） | 见 verdict.md §4.4 |
| `version` | 获取仿真器版本的命令，写入 `env.json` | `vcs -ID` |

命令可以写成字符串（按 shell 规则拆分）或列表（原样使用）。上表中的选项是初始值；不确定：各工具版本的确切选项需逐一核对（S-10）。

项目自行编译 UVM 源码时，可用 `{"name": "vcs", "builtin": "vcs", "overrides": {"ntb_opts": ""}}` 关闭内置 UVM 选项。也可将 `ntb_opts` 设为 `"-ntb_opts uvm-1.1d"`。命令模板中独立的 `{ntb_opts}` 按 shell 规则拆成参数，空字符串省略整个占位符。

VCS 库模式仅在 `ntb_opts` 选择 `uvm` 或 `uvm-*` 时预编译并映射仿真器自带的 UVM 库。项目使用 `-ntb_opts use_sigprop` 等其他选项时，可以通过 `use("uvm-1.2", lib="uvm12")` 显式编译外部 UVM，并用 `use("dvlib_core", lib=True, depends=["uvm-1.2"])` 建立库依赖。

路径占位符相对于该命令运行目录。编译命令在 `.solouvm/build/<mode>/<sim>/<key>/` 中运行，job 命令在本次尝试目录中运行（N-05）。

| 占位符 | 含义 |
|--------|------|
| `{root}` | 项目根 |
| `{filelist}` | 合并的 `filelist.f` 路径 |
| `{filelist_rtl}` / `{filelist_tb}` / `{filelist_top}` | 分组文件清单 |
| `{top}` | `CFG["top"]` |
| `{build_dir}` | 本次使用的编译目录 `.solouvm/build/<mode>/<sim>/<key>` |
| `{simv}` | `{build_dir}/{sim.simv}` |
| `{simv_name}` | 仿真产物文件名 |
| `{ntb_opts}` | 后端的 `ntb_opts` 字符串 |
| `{seed}` | 本 job 的种子 |
| `{job_dir}` | 本 job 本次尝试的运行目录 |
| `{job_id}` / `{case}` / `{uvm_test}` | 本 job 的标识 |

未知占位符直接报错，不原样保留。

下表按字段列出可用的占位符。

| 字段 | 可用占位符 |
|---|---|
| `overrides.build`、`overrides.cov_build`、`builds.<mode>.compile_opts` | `{root}`、`{filelist}`、`{filelist_rtl}`、`{filelist_tb}`、`{filelist_top}`、`{top}`、`{build_dir}`、`{simv}`、`{simv_name}`、`{ntb_opts}` |
| `overrides.run`、`overrides.seed`、`overrides.wave`、`overrides.cov_run`、`builds.<mode>.run_opts`、`run.opts`、`Case.opts` | 全部编译占位符，加上 `{seed}`、`{job_dir}`、`{job_id}`、`{case}`、`{uvm_test}` |
| 以上字段及生成阶段、`cov merge` / `cov report` 版本复核时的 `overrides.version` | 路径占位符可写成 `{abs:NAME}`，允许的 `NAME` 为 `root`、`filelist`、`filelist_rtl`、`filelist_tb`、`filelist_top`、`build_dir`、`simv`、`job_dir`，各字段沿用基础名的作用域。`overrides.version` 仅支持 `{abs:root}`。 |

四个参数列表中的每个元素是一个 argv。生成 `run.mk` 时只替换元素里的占位符，元素内的空格和引号原样保留，无需为 shell 再包一层引号。例如 `compile_opts = ["-f", "{root}/cfg/build options.f"]`，或 `Case(name="smoke", opts=["+TRACE={job_dir}/trace log.txt", "+SEED={seed}"])`。`Suite.opts` 随用例参数一起展开。运行时以本次尝试目录为基准，`{job_dir}` 为 `.`。

参数列表用 `{{` 和 `}}` 输出字面的花括号。例如旧参数中的字面 `{root}` 或 Tcl 的 `{all}` 要改写为 `{{root}}` 或 `{{all}}`。未知名字和超出字段范围的占位符会报 `CFG_INVALID`。`{1,2}` 等非标识符内容以及 `${VAR}` 保持字面形式。`Case.params`、包的 `OPTIONS`、`run.env`、`Case.env` 和 `job.pre`、`job.post`、`setup` 沿用各自的规则。

例如 `compile_opts = ["-f", "{abs:root}/cfg/build.f"]` 使用 B 端项目根。`{abs:job_dir}` 指向本次尝试的绝对目录，例如 `…/try2`，普通 `{job_dir}` 仍为 `.`。本地 provider 和本地检查使用本机项目根，SSH 使用探测到的 B 根。无法确定 B 根、使用非路径名或超出字段作用域时会报 `CFG_INVALID`。B 根变化后须重新运行 `solouvm gen`。参数列表可用 `{{abs:root}}` 输出字面的 `{abs:root}`。包的 `OPTIONS` 和内联 `options` 仅展开 `{pkg_root}`。

编译键记录原始 `compile_opts`。`OPTIONS` 和 `compile_opts` 直接引用的 `.c`、`.cc`、`.cpp`、`.cxx`、`.c++`、`.o`、`.a`、`.so` 文件按内容计入主构建键。路径按实际执行目录解析，支持项目和声明的包目录。无法在 A 端核验的链接输入会让指纹标记为不完整，默认禁用主构建的跨轮次复用。C/C++ 源文件还会追踪相邻目录和 `-CFLAGS` 或 `-ccflags` 包含路径中解析到的递归头文件。其它清单外文件（例如额外 `-f` 的内容）可纳入受跟踪输入，或在修改后显式重编。

#### 复用项目参数

占位符采用固定白名单，只表达加载期未知的执行目录、job 标识与包状态，不支持自定义占位符名字。复用项目常量或按环境切换参数时，直接在 Python 配置里用变量与表达式求值：

```python
import os
from solouvm import use

UVM_VER = "uvm-1.2"
PROFILE_DIR = os.environ.get("PROFILE_DIR", "profiles/default")

CFG = {
    "simulators": [
        {
            "name": "vcs",
            "builtin": "vcs",
            "use": [use(UVM_VER), use("project")],
            "builds": {
                "default": {
                    "compile_opts": [
                        "-f", f"{{root}}/{PROFILE_DIR}/build options.f",
                        f"{{root}}/.solouvm/packages/{UVM_VER}/dpi/uvm_dpi.cc",
                    ],
                },
            },
        },
    ],
    # ...
}
```

- 在 Python f-string 中，用双花括号 `{{root}}` 产出字符串字面值 `{root}`，随后交由 solouvm 按运行目录展开。
- 路径含空格时（如上例 `build options.f`）仍作为列表中的单个 argv 元素传递，生成器会自动加 shell 引号保护，无需手动套引号。
- Python 求值后的最终字符串直接写入 `compile_opts`，识别到的 C/C++ 和链接输入按内容计入主构建键。

不同诉求按通道分工选用：

| 通道 | 适用场景 |
|------|----------|
| Python 表达式（顶层变量、f-string、共享模块） | 同文件或跨配置复用常量、版本号、路径片段，或在 `solouvm.conf.py` / `case.py` 中做条件拼接 |
| A 端环境变量（`os.environ.get` 或 §2.11 A 端字段 `${VAR}`） | 命令行或 CI 临时切换版本、配置目录、主机与本地工具路径 |
| `setup` / `run.env` / `Case.env` | 向 B 端工具、VIP、TB 传递运行期环境变量（`$VAR` / `${VAR}` 在 B 端展开，支持 `LOCAL` 按键合并） |
| `simulators[].overrides.*` | 替换整条编译、运行、覆盖率或波形命令模板（需要自定义命令结构或显式 `bash -c` 时） |
| wrapper 脚本（如 `scripts/vcs_build.sh`） | 需要多步构建逻辑或在 B 端现场检查环境后再拼装仿真器参数 |
| 包 `OPTIONS` / 内联 `options` 的 `{pkg_root}` | 包自身编译选项引用本包内 DPI、头文件或脚本，自动按执行目录算相对路径并兼容外部包 `b_path` |
| `job.pre` / `job.post` | B 端每个 job 运行前后的环境准备、生成或链接运行期配置文件及清理 |

### 2.8 `providers`

一个命名 provider 是 transport、launcher、sync 的组合，外加环境准备（见 [architecture.md](architecture.md) §6）。

```python
CFG = {
    "simulators": [{"name": "vcs", "builtin": "vcs", "setup": "module load vcs/2025.06"}],
    "top": "tb_top",
    "provider": "farm",
    "providers": {
        "farm": {
            "transport": {"kind": "local"},
            "launcher": {"kind": "lsf", "queue": "normal", "resources": "rusage[mem=8000]"},
            "sync": {"kind": "none"},
            "setup": "source /etc/profile.d/modules.sh",
        },
    },
}
```

| 部分 | `kind` | 其他键 |
|------|--------|--------|
| `transport` | `local` | — |
| | `ssh` | `host`（可用 `~/.ssh/config` 里的别名）、`workdir`（B 上的项目根）、`ssh_opts` |
| `launcher` | `make` | — |
| | `lsf` | `queue`、`resources`、`extra`（追加到 bsub 的参数） |
| `sync` | `none` | — |
| | `rsync` | `exclude`（追加的排除模式）、`delete`（是否删除 B 上多余文件，默认 `False`） |
| | `git` | `remote`、`branch`；B 上执行 `git fetch` + `checkout` |
| `setup` | — | 每个 job 前在 B 上 source 或执行的 shell 片段（H-12） |

内置的 `local` provider 永远存在，等于 `{transport: local, launcher: make, sync: none}`。

push 按显式清单进行（H-08、H-09）：

- `rsync`：先同步项目树（排除 `.git/` 与整个 `.solouvm/`，再加上 `exclude` 中的模式），再用 `--files-from` 传本轮生成物：`gen/bin/` 下的脚本、本轮用到的编译目录中的文件清单、本轮的 `run.mk`。
- `git`：要求 A 的工作区干净，否则报错并建议改用 `rsync`；代码经 git 传输，生成物经 transport 单独写入 B（不确定：逐个传输的性能，H-17）。
- `none`：共享盘，不传输。

### 2.9 `check`

| 键 | 默认值 | 说明 |
|----|--------|------|
| `enabled` | `True` | 是否运行 `solouvm check`。可在顶层或单个仿真器实例中设为 `False` 以跳过检查 |
| `reason` | `""` | `enabled=False` 时打印的跳过原因说明 |
| `slang` | `"slang"` | slang 可执行文件 |
| `slang_args` | `[]` | 追加参数，如 `["-Wno-unused"]` |
| `uvm_src` | `"${UVM_HOME}/src"` | UVM 源码目录，slang 解析 `uvm_pkg` 时需要（E-11） |
| `exclude` | `[]` | slang 和 linter 共用的文件排除 glob（加密 IP 等） |
| `where` | `"auto"` | slang 的运行位置 `local` / `remote` / `auto`（A 上有 slang 就本地跑） |
| `linters` | `[]` | 在 A 端额外运行的检查，可选 `verible`、`svlint`、`verilator` |
| `linter_args` | `{}` | 按工具指定完整参数列表，显式的空列表也会替换默认参数 |
| `svlint_config` | `None` | `.svlint.toml` 的项目根相对路径或绝对路径。`None` 时由 svlint 按自身规则查找配置 |
| `ignore` | `[]` | 按工具、文件、规则、行号和消息片段忽略已定位的 linter 诊断 |
| `spyglass` | `{"enabled": False}` | 可选的远端 RTL 检查 |

Verible 默认使用 `--parse_fatal=false --lint_fatal=false --rules=-always-comb,-parameter-name-style,-parameter-type-name-style,-line-length`。svlint 默认使用 `--oneline`。Verilator 默认使用 `-sv -Wall --bbox-sys --bbox-unsup --lint-only -Wno-MODMISSING -Wno-PROCASSINIT`。

检查目标来自展开的编译清单中项目自有的 `.sv` 和 `.v` 文件（包括 `-v` 指定的文件）。`check.exclude` 继续生效。`.svh` 和 `.vh` 通过 include 参与解析。没有项目目标时，可用工具报告 `ok`，计数为零。工具在本地 `PATH` 中查找。

Verilator 使用与 slang 同源的本地清单一次分析整个编译单元，获得完整的宏、包及接口上下文。依赖导致整个单元分析失败时，报告依赖阻塞并补查项目 `rtl` 组。svlint 通过 `-f` 一次检查清单中的所有项目源文件，使这些文件共享编译上下文，并继续使用配置和清单中的宏及 include 目录。Verible 优先检查原文件。原文件解析失败且本地有 Verilator 时，用编译顺序和 include 上下文预处理后重试，并把诊断位置映射回源码。预处理失败时保留原工具输出。

`check.ignore` 中每项需要 `linter`（`verible`、`svlint`、`verilator` 或 `spyglass`）、非空的 `reason`，以及 `file` 或 `message` 至少一个。`file` 是从项目根匹配的文件路径或 glob，`*`、`?` 和 `[]` 匹配单层路径，`**` 可匹配零层或多层目录；`message` 匹配诊断消息的子串（不区分大小写，省略即不限制消息）。可加 `rule` 精确匹配规则标识，`line` 匹配从 1 开始的行号。省略 `rule` 匹配该位置上的所有规则；省略 `line` 匹配整个文件，包括 `line = 0` 的文件级诊断（如 `Include error`）。

省略 `file` 而给出 `message` 时，匹配所有文件的诊断，包括 `file` 为空串、`line` 为 0 的工具级诊断（如 verilator 的 `Verilator could not check the full compilation unit`）。给出 `file` 时行为与以往一致：空 `file` 的诊断不会命中。既没有 `file` 也没有 `message` 的条目无法通过配置校验。

工具退出失败（如 `svlint exited with status 3`）和 slang 诊断不会被 `check.ignore` 隐藏。

```python
"check": {
    "ignore": [
        {"linter": "verilator", "file": "rtl/axi4_slave_fixture.sv",
         "rule": "UNUSED", "reason": "AXI 可选信号故意不用"},
        {"linter": "verible", "file": "verif/tb/*.sv",
         "rule": "always-ff-non-blocking", "reason": "有意保留局部阻塞赋值"},
        {"linter": "svlint", "file": "rtl/axi4_router_fixture.sv",
         "line": 123, "reason": "保留接口兼容写法"},
        {"linter": "svlint", "file": "verif/tests/axi4/gen_index.sv",
         "message": "Include error", "reason": "自动生成的索引文件，依赖缺失可忽略"},
        {"linter": "verilator", "message": "could not check the full compilation unit",
         "reason": "外部依赖缺失时的整单元阻塞，单独跟踪"},
    ],
}
```

Verible 使用输出末尾方括号内的标识，svlint 使用规则名（如 `blocking_assignment_in_always_ff`），Verilator 使用 `%Warning-` 或 `%Error-` 后的标识。Verilator 的 `UNUSED` 同时匹配 `UNUSEDSIGNAL`、`UNUSEDPARAM` 和 `UNUSEDGENVAR`，`WIDTH` 同时匹配 `WIDTHDIGITS`、`WIDTHEXPAND`、`WIDTHTRUNC` 和 `WIDTHXZEXPAND`。

忽略规则仅应用于带源码位置的 linter 诊断。slang 诊断和工具运行失败继续报告。多条规则命中同一诊断时只计一次。仿真器实例可通过 `simulators[].check.ignore` 覆盖整份列表。

#### `check.spyglass`

在 `CFG` 中设置 `"check": {"spyglass": {"enabled": True}}` 后执行 `solouvm check`。`check.spyglass` 也可按仿真器实例覆盖。

| 键 | 默认值 | 说明 |
|----|--------|------|
| `enabled` | `False` | 启用 SpyGlass |
| `host` | `"zhangwwpeng@192.168.3.25"` | SSH 目标，可填写 SSH 配置中的主机别名 |
| `home` | `"/data/eda_tools/synopsys/spyglass/X-2025.06-SP1/SPYGLASS_HOME"` | 远端安装的绝对路径 |
| `goal` | `"lint/lint_rtl"` | SpyGlass goal，格式 `a/b` |
| `scope` | `["rtl/**"]` | 非空的项目根相对 glob 列表，在 `rtl/` 内选择文件 |
| `args` | `[]` | 追加给 SpyGlass 的参数，每项是一个参数，保留 `-project`、`-goal`、`-batch` 给工具调用 |
| `top` | `None` | 可选的顶层模块标识，省略时由 SpyGlass 自动识别 |
| `timeout_s` | `300` | 远端 SpyGlass 进程的超时秒数，须为正整数 |

SpyGlass 的 sourcelist 从项目 `rtl/` 扫描 `.sv` 和 `.v`，应用 `scope` 和 `check.exclude`。选中的 RTL `.svh` 和 `.vh` 随源文件上传，供源码 include。`verif/`、`.solouvm/` 和指向 `rtl/` 外的链接不上传。没有匹配的 RTL 源文件时返回零诊断。

每次执行使用远端 `/tmp` 的独立目录，运行 `$SPYGLASS_HOME/bin/spyglass -project lint.prj -goal lint/lint_rtl -batch` 并在退出后清理。SSH 登录环境负责提供 Synopsys 许可证。发起端和远端账户各使用文件锁，冲突时报“另一个 SpyGlass 检查在跑”。SpyGlass 忽略项的 `rule` 精确匹配报告的 `Rule` 列，例如 `{"linter": "spyglass", "file": "rtl/**", "rule": "W415a", "reason": "已审查"}`。

`solouvm lsp` 同样复用 `check.slang_args`、`check.uvm_src` 与 `check.exclude` 生成 `.solouvm/lsp/filelist.f`、`.solouvm/lsp/filelist.rtl.f` 和 `.slang/server.json`。当生效包清单中已包含 `uvm_pkg.sv` 且 `check.uvm_src` 仍为默认值时，`solouvm lsp` 不会重复引入宿主 `UVM_HOME`；`check.slang_args` 会序列化为 `.slang/server.json` 的 `flags` 字符串。

### 2.10 `triage`

| 键 | 默认值 | 说明 |
|----|--------|------|
| `pass_policy` | `"changed"` | 哪些 pass 要分诊：`none` / `changed`（`wip` case，以及 `Case(...)` 定义或其 test 所在文件相对上一轮有改动的 case）/ `all` |
| `group_by` | `"signature"` | 失败如何合并为任务：`signature`（可跨 case）/ `case` / `job` |
| `packet_limit` | `20000` | 上下文包的长度上限（约等于 token 数） |
| `debug_dir` | `"docs/debug"` | 调试文档的存放目录（入库），文档路径为 `<debug_dir>/<run_id>/<序号>.md` |
| `weak_signals` | `True` | 是否把 J-19 的虚假 pass 弱信号纳入分诊 |

### 2.11 环境变量展开

字符串中可以写 `${VAR}`。按值在哪里使用，分两类处理（C-03）：

| 类别 | 字段 | 处理 |
|------|------|------|
| 只在 A 上使用 | `providers` 中的主机、远端目录、`ssh_opts`；`check` 的各项（`check.where=local` 时）；`system_doc`、`doc`、`triage` 中的路径 | 加载时在 A 上展开；可写 `${VAR:-默认值}`；未设置且无默认值时报错 |
| 写进生成物、在 B 上使用 | `incdirs`、`defines`、`builds.<mode>.incdirs`、`builds.<mode>.defines` | 传给 B 上的工具，具体解释由该工具决定 |
| B 端环境和 shell 片段 | `run.env`、`Case.env`、`job.pre` / `job.post`、`setup` | 环境值由运行器展开 `$VAR` / `${VAR}`，shell 片段按 shell 规则执行 |
| 作为仿真器 argv 传递 | `compile_opts`、`run_opts`、`run.opts`、`Case.opts` 及后端命令模板中的普通参数 | 生成器逐元素做 shell 引号保护，并将 `$` 写成 `$$` 交给 Make。B 端 shell 收到的是字面值，由仿真器自身或显式 `bash -c` 决定是否再展开 |

包声明的 `git`、`ref`、`path`、`dir` 和 `dotf` 在 A 端展开环境变量。`b_path` 写成 B 端的字面绝对路径。清单 `FILES`、清单 `INCDIRS` 和导入 `.f` 的路径均使用包内相对路径。

### 2.12 `gates`

以门禁名（须匹配 `[a-z][a-z0-9_-]{0,31}`）为键的 CI 门禁字典，供 `solouvm report --gate <name>` 评估。每个门禁支持以下字段：

| 键 | 默认值 | 说明 |
|----|--------|------|
| `compare_mode` | `"status"` | 使用最终状态 `"status"` 或机械判定 `"judged"` |
| `baseline` | `None` | 固定的基线 run ID；自动 `clean` 会保留此处引用的基线 |
| `on_missing_baseline` | `"error"` | 无基线时的行为：`"error"`（退出码 2，`BASELINE_MISSING`）、`"fail"`（门禁失败，退出码 1）、`"warn"`（记录警告，退出码 0） |
| `max_new_design_fail` | `0` | 允许的新增设计失败数（基线通过、当前为 `design`） |
| `max_unbaselined_design_fail` | `0` | 允许的无基线设计失败数 |
| `max_incomplete` | `None` | 允许的 `incomplete`（含 `timeout`/`killed`）数量上限，`None` 不限 |
| `max_env_fail` | `None` | 允许的环境失败（`error` 及其他）数量上限，`None` 不限 |
| `max_new_incomplete` | `None` | 允许的新增 `incomplete` 数量上限，`None` 不限 |
| `max_new_env_fail` | `None` | 允许的新增环境失败数量上限，`None` 不限 |
| `max_missing_baseline_jobs` | `None` | 允许基线中存在但当前轮次缺失的 job 数量上限，`None` 不限 |
| `max_xfail` | `None` | 允许的 `xfail` 数量上限，`None` 不限 |
| `max_unverified_build_reuse` | `None` | 当前轮发生未验证的构建复用时计为 `1` 并发出 `BUILD_REUSED_UNVERIFIED` 警告。设为 `0` 可让门禁失败 |

### 2.13 `hooks`

配置 A 端生命周期 hook 的行为，目前支持 `hooks.pre_build`：

```python
CFG = {
    # ...
    "hooks": {
        "pre_build": {
            "trust_no_output": True,
        },
    },
}
```

| 键 | 类型 | 默认值 | 说明 |
|----|------|--------|------|
| `pre_build.trust_no_output` | bool | `False` | `pre:build` hook 运行完成后若 B 端确认 `build/dw` 不存在，默认强制重编。显式设为 `True` 时信任 hook 未改变外部输入，改用绑定 hook 脚本内容摘要的稳定 `.build-hook-key`（`<sha256>:trust-no-output`），允许普通 `reuse` 构建与共享库命中缓存。探测或计算指纹失败时强制重编 |

开启 `hooks.pre_build.trust_no_output = True` 后的注意事项：

- 在使用此声明的路径上，`pre:build` hook 每轮仍会执行。`trust_no_output` 只影响编译缓存的复用判定。
- 此声明仅适用于普通 `reuse`。`incremental = True` 的模式在这条路径上继续冷编，并会收到明确警告。
- 允许按此声明复用时，人类输出会打印一条带开关名与原因的警告，`--json` 模式输出结构化 `hook_trust_no_output` 事件。实际命中会标记为未经验证的编译复用，可由 `gates.<name>.max_unverified_build_reuse` 拦截。
- hook 脚本本身内容修改时，`.build-hook-key` 会随之变化并触发重编；但若 hook 外部生成的文件发生变化且未被文件清单追踪，构建缓存不会自动感知，需要时请显式传 `--rebuild`。
- `--rebuild` 仍强制重编；`--no-hooks` 行为不变。

### 2.14 `fmt`

| 键 | 类型 | 默认值 | 说明 |
|----|------|--------|------|
| `exclude` | list[str] | `[]` | `solouvm fmt` 的文件排除 glob |
| `svfmt.command` | str \| None | `None` | svfmt 可执行文件路径，`None` 启用自动查找 |
| `svfmt.args` | list[str] \| None | 团队参数，见 [CLI 参考](cli.md#solouvm-fmt) | 显式列表整体替换团队参数，`[]` 使用工具自身默认值，`None` 恢复团队参数 |
| `ruff.command` | str \| None | `None` | Ruff 可执行文件路径，`None` 启用自动查找 |
| `ruff.args` | list[str] | `[]` | 追加到 `ruff format` 调用的选项 |

`command` 接受绝对路径和项目根相对路径，支持 `~`。指定的路径必须可执行。自动模式下，svfmt 依次查找 `SOLOUVM_SVFMT` 和 `PATH`，Ruff 依次查找 `SOLOUVM_RUFF`、项目 `.venv/bin/ruff` 和 `PATH`。`args` 每项是一个独立参数，值含空格时仍放在一个字符串中。可用 `solouvm config fmt --json` 查询生效值及来源。

`exclude` 按大小写匹配完整的项目根相对路径，分隔符使用 `/`。Python（ruff）和 SystemVerilog（svfmt）共用这份列表。下面是一段可选配置。

```python
CFG = {
    # ...
    "fmt": {
        "exclude": ["**/generated_*.sv"],
        "svfmt": {"args": ["--column_limit", "80"]},
        "ruff": {"command": ".venv/bin/ruff", "args": ["--line-length", "120"]},
    },
}
```

- `*`、`?` 和 `[...]` 在单个路径片段内匹配。例如 `rtl/*.v` 只匹配 `rtl/` 的直属文件。
- 单独的 `**` 片段匹配零层或多层。例如 `rtl/**/*.v` 同时匹配 `rtl/top.v` 和 `rtl/ip/core.v`，`**/generated_*.sv` 同时匹配项目根和子目录中的生成文件。
- `verif/svt_tb/**` 排除该目录下所有层级的文件。

高优先级配置中的 `fmt.exclude` 整体替换低优先级的列表。设为 `[]` 可清空该配置项。显式传入被排除的文件或被 `/**` 整体排除的目录时，命令会给出跳过提示，详见 [cli.md](cli.md#solouvm-fmt)。

## 3. 本地配置覆盖

配置按优先级从低到高加载（H-01a）。

1. 内置默认值
2. 项目根目录的 `solouvm.conf.py`
3. 匹配用户名的 `solouvm.local.<user>.py`（可入库）
4. 项目根目录的 `solouvm.local.py`（应加入 `.gitignore`）
5. 命令行覆盖

默认通过 `getpass.getuser()` 获取用户名。设置 `SOLOUVM_USER=alice` 可改为加载 `solouvm.local.alice.py`，设置 `SOLOUVM_USER=""` 可跳过按用户加载。用户名只允许 ASCII 字母、数字、下划线、点和连字符，且不得包含 `..` 或路径分隔符。用户名不可用、非法或匹配文件不存在时，静默跳过该层。

两个本地文件都导出 `LOCAL`，写法相同。

```python
LOCAL = {
    "provider": "farm",
    "providers": {
        "farm": {
            "transport": {"kind": "ssh", "host": "simbox", "workdir": "/work/wp/axi_vip"},
            "sync": {"kind": "rsync"},
        },
    },
    "regress": {"jobs": 32},
}
```

字典递归合并，普通列表和标量整体替换。`LOCAL["simulators"]` 按 `name` 覆盖字段或追加条目，`overrides` 逐键合并。`LOCAL` 可以覆盖 `default_simulator`。新执行的 provider 依次取 `--provider`、实例 `provider`、合并后的顶层 `provider`、内置的 `local`。工具相关命令用 `&&` 顺序执行 provider `setup` 和实例 `setup`；slang 静态检查只使用 provider `setup`。

`solouvm config` 会打印合并后的结果及每个值的来源（C-08）。按用户文件的来源显示为 `local.<user>`，如 `local.alice`。

在 `files()`、`cases()` 和 A 端 hook 中调用 `solouvm.current_simulator()` 可读到已选实例。`solouvm.current_backend()` 返回对应后端。`CFG`、`LOCAL` 顶层尚在构造选择所需的数据，调用访问口会报 `CFG_INVALID`。

### 3.1 多人覆盖

配置合并采用 `deep_merge`：字典按 key 递归合并，**列表与标量整体替换**。由于 `solouvm.conf.py` 与 `LOCAL` 各自作为独立模块执行，`LOCAL` 无法反向修改 `solouvm.conf.py` 构造列表时用过的 Python 变量；若要覆盖 `compile_opts`、`run_opts` 或 `run.opts`，必须提供完整列表。

团队多人只需调整列表中的局部参数时，建议把列表构造抽成项目根目录的共享 Python helper（配置文件加载时项目根已加入 `sys.path`），在各层调用它生成完整列表，避免整份复制导致配置漂移：

```python
# sim_opts.py（入库）
def vcs_run_opts(cfg_file: str = "{root}/tb/env/axi_config.cfg") -> list[str]:
    return [
        "+UVM_VERBOSITY=UVM_LOW",
        f"+validation_cfg_filename={cfg_file}",
    ]
```

```python
# solouvm.conf.py（入库）
from sim_opts import vcs_run_opts

CFG = {
    "simulators": [
        {
            "name": "vcs",
            "builtin": "vcs",
            "builds": {"default": {"run_opts": vcs_run_opts()}},
        },
    ],
    # ...
}
```

```python
# solouvm.local.alice.py（可入库，按用户名自动加载）
from sim_opts import vcs_run_opts

LOCAL = {
    "simulators": [
        {
            "name": "vcs",
            "builds": {
                "default": {
                    "run_opts": vcs_run_opts("{root}/tb/env/axi_alice.cfg"),
                },
            },
        },
    ],
}
```

分层生效顺序固定为：内置默认值 → `solouvm.conf.py` → `solouvm.local.<user>.py`（团队成员按用户名共享，可用 `SOLOUVM_USER` 切换或置空跳过）→ `solouvm.local.py`（个人不入库覆盖）→ 命令行覆盖。若某个人只需临时再覆写一次，在 `solouvm.local.py` 中调用同一 helper 即可覆盖 `solouvm.local.<user>.py`。

## 4. `filelist.py`

### 4.1 分组

```python
FILES = {
    "rtl": [
        "rtl/pkg/axi_pkg.sv",
        "rtl/**/*.sv",
        "-f ip/vendor_ip.f",
    ],
    "tb": [
        "+incdir+verif",
        "verif/agents/*/*_if.sv",
        "verif/agents/*/*_pkg.sv",
        "verif/envs/*/*_env_pkg.sv",
        "verif/tests/*/*_test_pkg.sv",
    ],
    "top": [
        "verif/tb/tb_top.sv",
        "verif/tb/binds.sv",
    ],
}
```

目录布局与上面的 glob 写法见 uvm-style.md §2；`solouvm init` 生成的就是这份。

| 组 | 放什么 |
|----|--------|
| `rtl` | 设计代码、IP |
| `tb` | UVM 包、agent、sequence、interface |
| `top` | `tb_top`、`bind`、任何引用 DUT 层次路径的代码 |

- 三组都可省略，省略即为空。合并的 `filelist.f` 按包的拓扑顺序拼接，每个包内按 rtl → tb → top 展开。
- 生成目录中的 `filelist.f.README` 记录 solouvm 版本，并标明同目录的 `filelist*.f` 由工具生成、勿手改。`.f` 保持原有格式，供仿真器与逐行读取清单的工具使用。
- 也可以直接写列表 `FILES = [...]`，等同于全部放进 `rtl` 组。
- 同一文件出现多次时只保留第一次。
- 生成的文件清单中，路径都改写为相对于工具运行目录（编译目录、check 目录）的形式，项目可以整体搬移（N-05）。

### 4.2 条目语法

每个条目是一个字符串，语法与 `.f` 文件保持一致，方便直接从已有 `.f` 复制过来：

| 写法 | 含义 |
|------|------|
| `rtl/a.sv` | 单个文件 |
| `rtl/*.sv`、`rtl/**/*.sv` | glob，按文件名排序后展开 |
| `-f path.f` / `-F path.f` | 导入 `.f`，`-f` 的内容相对包根，`-F` 的内容相对该 `.f` 所在目录 |
| `+incdir+dir` | 全局 include 目录 |
| `+define+NAME=VALUE` | 全局宏 |
| `-v file` / `+libext+.v+.sv` | 单个库文件和库文件扩展名 |

导入的 `.f` 按同样规则递归解析。清单路径须解析到该包内，绝对路径、变量、`~`、越界或 `-y` 会触发 `CFG_INVALID`。未匹配到文件的条目会报告所在的包和清单。

### 4.3 函数形式

需要动态计算时，定义 `files()` 返回同样结构的值。

统一包在 A 端读取和计算输入指纹。外部包的 `b_path` 指向 B 端可读目录，B 端检查存在性和可读性。A 端镜像与 B 端的内容差异目前不检测。受管 Git 包通过显式清单同步，项目内其余包由源树同步。

### 4.4 包优先级与依赖声明（`PRIORITY` / `DEPENDS`）

每个目录包可以在 `filelist.py` 顶层声明优先级和依赖。

```python
PRIORITY = 50                 # 整数，默认 100；数字越小优先级越高（越先编译），数字越大越晚编译
DEPENDS = ["base_uvc"]        # 在本 filelist 之前必须已经加载完成的 package 名字列表

FILES = {
    "tb": ["+incdir+src", "src/apb_if.sv", "src/apb_pkg.sv"],
}
```

`DEPENDS` 引用当前生效 `use` 中的包，依赖方排在其依赖之后。同层按有效优先级及 `use` 顺序排序，`top` 组参与编译，可在接入第三方包时将其独立自测入口移出共享清单。

### 4.5 迁移对照

旧键出现在 `CFG`、`LOCAL` 或仿真器条目中会触发 `CFG_INVALID`。将以下片段放入配置字典，按项目实际目录与包名替换示例值。

| 旧写法 | 新写法 |
|--------|--------|
| `"packages": {"vip": "https://example.org/vip.git"}` | `"pkgs": {"vip": {"git": "https://example.org/vip.git"}}, "use": [use("vip")]` |
| `"packages": {"vip": {"path": "vip", "priority": 20}}` | `"pkgs": {"vip": {"path": "vip"}}, "use": [use("vip", priority=20)]` |
| `"rootdirs": {"rtl": "rtl"}` | `"pkgs": {"rtl": {"path": "rtl"}}, "use": [use("rtl")]` |
| `"filelist_dirs": ["rtl"]` | `"pkgs": {"rtl": {"path": "rtl"}, "project": {"path": "."}}, "use": [use("rtl"), use("project")]` |
| 仿真器条目 `"packages": ["vip"]` | 仿真器条目 `"use": [use("vip")]`，全局 `pkgs` 声明 `vip` |
| `FILES = ["$IP_ROOT/dut.sv"]` 或绝对路径 | `"pkgs": {"ip": {"path": "$IP_ROOT", "b_path": "/farm/ip"}}, "use": [use("ip")]`，在镜像目录 `filelist.py` 写 `FILES = ["dut.sv"]` |
| `FILES = ["-y vendor"]` | 给 `vendor/filelist.py` 写 `FILES = ["*.v"]`，声明 `"pkgs": {"vendor": {"path": "vendor"}}` 并加入 `use("vendor")` |

如果 RTL 位于项目根的同级目录，按外部包填写 `"path": "../rtl", "b_path": "/farm/rtl"`。新增显式 `pkgs` 时，如仍需使用项目根清单，声明并选择 `project`。

## 5. `case.py`

### 5.1 `Case`

```python
from solouvm import Case, Bug, Todo, Log, Note, Expect

CASES = [
    Case(name="smoke", uvm_test="axi_smoke_test", owner="wp"),     # 默认 stage="wip"
    Case(
        name="burst",
        alias="tb_000",
        uvm_test="axi_burst_test",
        params={"NUM": 32, "FAST": True},
        tags=("nightly", "axi"),
        seeds="random:20",
        timeout="1h",
        owner="wp",
        stage="ready",
        intent="验证 AXI burst 的地址计算与数据完整性，重点是 WRAP 跨 4K 边界",
        method="随机 INCR / WRAP / FIXED，长度 1–256；scoreboard 逐笔比对读回数据，SVA 检查地址回绕",
        spec_refs=["AXI4 A3.4.1", "design_spec 5.2"],
        expect=[
            Expect(scoreboard="AXI_SCB", min=100),
            Expect(sim_time_min="50us"),
        ],
        doc="""
        验证 AXI burst：INCR / WRAP / FIXED，长度 1–256。
        """,
        notes=[
            Bug(id=1, title="WRAP 跨 4K 边界地址回绕错误", status="open",
                seed=4417, found="2026-11-02", owner="hw-zhao"),
            Todo("补 narrow transfer 场景", due="2026-11-20"),
            Log("2026-11-02", "4417 必现；addr_q 第二拍回绕成 0"),
        ],
    ),
]
```

| 字段 | 类型 | 默认值 | 说明 | 需求 |
|------|------|--------|------|------|
| `name` | str | 必填 | 全局唯一；只允许字母、数字、`_`、`-`、`.`，且不得包含 `__` | T-02, N-12 |
| `uvm_test` | str \| None | `CFG["uvm_test"]` | 生成 `+UVM_TESTNAME` | |
| `params` | dict | `{}` | 运行期 plusarg：`{"N": 32}` → `+N=32`；`True` → `+FLAG`；`False` → 不输出 | T-03 |
| `opts` | list[str] | `[]` | 逐项追加的运行参数，支持 §2.7 的运行占位符 | |
| `env` | dict[str, str] | `{}` | 本 case 的环境变量 | X-07 |
| `build` | str | `"default"` | 使用哪套编译配置 | T-04 |
| `seeds` | list \| str \| None | `None` | 覆盖 `regress.seeds`，写法相同 | T-07 |
| `timeout` / `hang` | str \| None | 继承 `run` | | |
| `retry` | int \| None | 继承 `regress` | | |
| `checks` | dict | `{}` | 覆盖判定参数 | T-05 |
| `expect_fail` | bool \| str | `False` | 预期失败。写正则时，首条错误必须匹配它才算 xfail，否则判 fail；只写 `True` 时任何失败都算 xfail，`ready` 及以上会收到 `validate` 警告 | J-06, J-20 |
| `tags` | tuple[str, ...] | `()` | 标签 | T-10 |
| `owner` | str \| None | `None` | 负责人 | M-16 |
| `stage` | str | `"wip"` | `planned` / `wip` / `ready` / `signoff` / `deprecated` | M-17 |
| `intent` | str | `""` | 验证什么功能点；`ready` 及以上必填 | AI-02 |
| `method` | str | `""` | 激励怎么产生、结果怎么检查；`ready` 及以上必填 | AI-02 |
| `spec_refs` | list[str] | `[]` | 对应的规格章节；`ready` 及以上必填 | AI-02 |
| `expect` | list[Expect] | `[]` | 机械可查的通过条件，见 §5.5；`ready` 及以上必填 | J-18 |
| `doc` | str | `""` | 说明文档，markdown；首尾空白与公共缩进会被去掉 | M-01 |
| `notes` | list | `[]` | 记录；约定写在最后一个参数 | M-02 |
| `alias` | str \| None | `None` | 用于显示和 `--case` 选择的短别名，例如 `tb_000`。字符规则与 `name` 相同，且不得与任何 case 名或其它别名重复 | |
| `groups` | tuple[str, ...] | `()` | 用例所属的组。Suite 展开时加入套件名。`--group` 和 `--exclude-group` 精确匹配组名 | |
| `features` | list[str] \| tuple[str, ...] | `()` | 该 case 覆盖的功能点，名字须在 `testplan.py` 中声明；重复项去重。与 `Testpoint.tests` 一起决定覆盖，见 §5.6 | K-10 |
| `sims` | tuple[str, ...] | `()` | 适用的仿真器实例名，如 `("questa", "questa_debug")`。空元组表示适用所有实例。也接受列表，按首次出现顺序去重并转为元组 | |

job ID、产物目录和历史记录使用 `name`。Suite 展开时保留 case 的别名。

启用 `sims` 时，`list`、`plan`、`run` 和 `regress` 只选择当前实例适用的用例。`sims` 匹配 `simulators` 条目的 `name`，例如 `Case(name="debug_smoke", sims=("questa_debug",))` 只在 `--sim questa_debug` 下可见。`validate` 逐实例检查适用于该实例的用例及其构建模式。`cases()` 仍可按 `current_simulator()` 分支导出。

`stage` 与选择的关系（M-18、T-19）：

| stage | `regress` 默认 | `--stage` 显式包含它 | `--case NAME` 选中它 |
|-------|----------------|----------------------|----------------------|
| `planned` | 不跑 | 报错：case 尚未实现 | 报错：case 尚未实现 |
| `wip` | 跑 | 跑 | 跑 |
| `ready` / `signoff` | 跑 | 跑 | 跑 |
| `deprecated` | 不跑 | 跑，并给出警告 | 跑，并给出警告 |

CI 或夜间回归只想跑已就绪的 case 时，用 `regress --stage ready,signoff`。

`solouvm list` 的目录默认包含所有阶段，并显示用例分组及 `open`、`fixed` Bug 总数。`solouvm plan` 使用执行选择规则展开种子。

### 5.2 记录类型

| 类型 | 字段 | 说明 |
|------|------|------|
| `Bug` | `id`（必填，int）、`title`、`status`、`found`、`fixed`、`verified`、`seed`、`signature`、`run`、`job`、`reporter`、`owner`、`link`、`body` | 完整 ID 为 `<case>#<id>`（M-04）；`signature` 用于跨 case 判断"已知问题"与去重 |
| `Todo` | `title`、`owner`、`due`、`done`（默认 `False`）、`id`（可选） | |
| `Log` | `date`、`text` | 调试记录 |
| `Note` | `text`、`date`（可选） | 一般备注 |
| `Triage` | `task`、`verdict`、`confidence`、`summary`、`evidence`、`doc`、`bugs`、`judged_status`、`review` | 只由 `solouvm triage write` / `triage review` 写入（M-24）；`judged_status` 是分诊时的机械判定结果（`{job_id: status}` 映射），之后结果变化时该记录视为过期（AI-20） |

所有记录都有可选字段 `author` 与 `at`（写入时间）；经命令行写入时自动填写（M-25）。`Bug.reporter` 是发现问题的人，`author` 是写下这条记录的人或 agent，两者可以不同。

`Todo`、`Log`、`Note` 支持位置参数简写：`Todo("标题")`、`Log("日期", "内容")`、`Note("内容")`。

`Bug.status` 与日期字段的约束（M-03a、M-05）：

| status | 必须有 | 含义 |
|--------|--------|------|
| `open` | `found` | 未修 |
| `fixed` | `found`、`fixed` | 已修，待验证 |
| `verified` | `found`、`fixed`、`verified` | 已用复现种子验证 |
| `wontfix` | `found` | 是问题但不修，`body` 写理由 |
| `invalid` | `found` | 不是问题，例如分诊结论被驳回，`body` 写理由 |
| `duplicate` | `found`、`link` | 重复，`link` 指向原 bug，如 `"burst#1"` |

日期格式统一为 `YYYY-MM-DD`。`owner` 未写时继承 case 的 `owner`（M-16）。

### 5.3 一个 case 一个文件

配置 `CFG["case_dirs"] = ["cases"]` 后，solouvm 收集 `cases/` 下每个 `*.py` 导出的 `CASE`（单个）或 `CASES`（列表），再与 `case.py` 的结果合并。`case.py` 可以不存在。

```python
# cases/burst.py
from solouvm import Case, Bug

CASE = Case(
    name="burst",
    uvm_test="axi_burst_test",
    notes=[
        Bug(id=1, title="WRAP 跨 4K 边界地址回绕错误", status="open", seed=4417, found="2026-11-02"),
    ],
)
```

### 5.4 `Waiver`

```python
Waiver(id="AXI_SCB.LATE", reason="已知的响应延迟告警，见 JIRA-88")    # 按 UVM 消息 ID
Waiver(regex=r"\[AXI_SCB\] late response", reason="...", max=3)
Waiver(regex=r"Offending 'axi_wrap_chk'", severity=("SIM",), reason="...")  # 豁免仿真器报出的断言失败
Waiver(regex=r"...", reason="...", until="2026-12-31")                    # 到期后失效
```

| 字段 | 说明 |
|------|------|
| `id` | UVM 消息 ID，匹配 `UVM_ERROR <文件>(<行>) @ <时间>: <reporter> [ID] <消息>` 中的 `[ID]`，完全相等 |
| `regex` | 对整行匹配；`id` 与 `regex` 至少写一个 |
| `severity` | 作用于哪些级别，默认 `("ERROR", "WARNING")`；`FATAL` 与仿真器自身的错误 `SIM` 必须显式写出 |
| `reason` | 必填 |
| `max` | 每个 job 最多豁免多少行，超出部分照常计数；默认不限 |
| `until` | 失效日期，过期后不再生效并在报告中提示 |

详细语义见 [verdict.md](verdict.md) §5。

### 5.5 `Expect`

通过时一定能观察到的现象，由 judge 机械检查（J-18）。任一条不满足，job 判为 fail，原因写明是哪一条。

```python
Expect(scoreboard="AXI_SCB", min=100)                       # AXI_SCB 至少比对 100 笔（按 uvm-style.md §5.2 的打印格式）
Expect(regex=r"\[AXI_BURST_VSEQ\] start", count_min=1)    # 至少出现 1 次
Expect(regex=r"\[AXI_SCB\] .*mismatch", count_max=0)      # 一次都不能出现
Expect(sim_time_min="50us")                                 # 仿真结束时间不早于 50us
Expect(uvm_info_min=1, id="AXI_SCB")                        # 消息 ID 为 AXI_SCB 的 UVM_INFO 至少 1 条
```

| 字段 | 说明 |
|------|------|
| `scoreboard` | scoreboard 的消息 ID；按 uvm-style.md §5.2 的汇总打印 `[<ID>] compared=<N> ...` 取 `N`，配合 `min` 使用。推荐写法 |
| `regex` | 对日志逐行匹配 |
| `min` / `max` | 对比对笔数（`scoreboard`）或 `regex` 第 1 个捕获分组的数值做上下限检查，取最后一次匹配 |
| `count_min` / `count_max` | 对匹配行数做上下限检查 |
| `sim_time_min` | 仿真结束时间的下限；时间来源见 verdict.md §4.4 |
| `uvm_info_min` + `id` | 指定消息 ID 的 UVM_INFO 数量下限 |
| `reason` | 可选，失败时显示的说明 |

写 `expect` 的目的是拦截虚假 pass：scoreboard 一笔没比、sequence 没启动、objection 提前撤销、checker 被关闭。每个 `ready` 及以上的 case 至少应有一条 `scoreboard` 类的 expect；环境里有多个 scoreboard 时，每个都写一条，避免一个比了 0 笔却被另一个的打印掩盖。

### 5.6 `testplan.py`

项目根 `testplan.py` 声明功能点，`Case(features=[...])` 把 case 挂到功能点上。`solouvm plan` 显示功能点到用例的覆盖与缺口，`solouvm report` 显示功能点通过率。

```python
from solouvm import Testpoint

TESTPLAN = [
    Testpoint(name="fifo_basic", stage="V1", desc="基本收发", tests=["smoke", "burst"]),
    Testpoint(name="fifo_reset", stage="V1", desc="复位清空", tests=[]),   # 由 features 覆盖，否则为缺口
]
```

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `name` | str | 必填 | 功能点名，全局唯一；只允许字母、数字、`_`、`-`、`.` |
| `stage` | str | `""` | 功能点所处阶段，自由文本（如 `V1`、`V2`），只用于显示 |
| `desc` | str | `""` | 说明 |
| `tests` | list[str] | `[]` | 覆盖该功能点的 case 名（与 `Case.features` 合并）；引用不存在的 case 会报 `CFG_INVALID` |

规则：

- 功能点的覆盖来源是 `tests` 与 `Case(features=...)` 的并集：某个 case 在 `features` 里写了功能点名，即使该 testpoint 的 `tests=[]`，也算覆盖。`plan` 的 `CASES` 列显示合并去重后的 case。
- `gap` 只在两侧都没有映射时成立：`tests=[]` 且没有任何 case 的 `features` 引用该功能点。`tests=[]` 本身是合法写法。
- 同一个 case 可以出现在多个 testpoint 中；同一个 case 的 `features` 只是声明，不参与 case 选择。
- 同名 testpoint、case 声明了未在 `testplan.py` 出现的 feature，由 `solouvm validate` 报 `CFG_INVALID`；`plan` 遇到同样的悬空引用直接报错，`report` 按下面的快照/回退规则处理。
- `tests` 引用不存在的 case 时，校验使用配置中各仿真器实例的 case 名并集。项目级 `testplan.py` 可以引用由 `Case.sims` 限定或按 `current_simulator()` 分支导出的 case。每个实例的 `plan` / `report` 统计只算本实例的 job。
- 跨实例覆盖以 `Testpoint.tests` 为准：若某功能点只由另一实例专用 case 的 `Case(features=...)` 覆盖，当前实例的 `plan` / `report` 看不到那个 case，会显示 `CASES=-`、`gap`。需要每个实例都显示 `covered` 时，把这些 case 名写进 `Testpoint.tests`（`JOBS` 仍只计本实例）。
- case 目录完整（包括合法的 `CASES=[]`）时悬空引用照常报告；某个 case 文件加载失败时，`validate` 保留原始加载错误，并暂缓悬空引用判断，不产生"unknown case"噪声。
- 每次 `gen` 把当时解析出的功能点 → case 映射快照写入 run 目录的 `testplan.json`。`report` 优先读该快照，因此历史 run 的功能统计不受之后改名、删除用例或 case 文件暂时无法加载的影响；没有快照（旧 run）时回退到当前项目映射，映射不可用则省略功能统计并给出诊断，基础报告照常输出。JUnit 与 HTML 报告不带功能统计。
- 没有 `testplan.py` 时 `features` 不校验，`plan` / `report` 输出与之前完全一致。

## 6. `tbspec.py`

描述 UVM 环境，供 `solouvm new` 与 `solouvm uvm sync` 生成组件（U-02）。生成结果的结构与写法见 [uvm-style.md](uvm-style.md)。

```python
from solouvm.uvm import Env, Agent, Interface, Signal, Field

AXI = Interface(
    name="axi",
    clock="aclk",
    reset=("aresetn", "low"),
    signals=[
        Signal("awaddr", 32, "m2s"),
        Signal("awlen", 8, "m2s"),
        Signal("awvalid", 1, "m2s"),
        Signal("awready", 1, "s2m"),
    ],
)

ENVS = [
    Env(
        name="axi",
        agents=[
            Agent(
                name="axi_mst",
                interface=AXI,
                role="master",
                fields=[
                    Field("addr", 32),
                    Field("len", 8, constraint="len inside {[0:255]}"),
                    Field("burst", "axi_burst_e"),
                ],
                coverage=True,
            ),
            Agent(name="axi_slv_mon", interface=AXI, role="monitor", like="axi_mst"),
        ],
        scoreboard=True,
        ref_model=False,
    ),
]
```

| 类型 | 字段 | 说明 |
|------|------|------|
| `Interface` | `name`、`clock`、`reset`（信号名, `"low"` / `"high"`）、`signals`、`params` | 生成 `<name>_if.sv`；多个 agent 共用 |
| `Signal` | `name`、`width`、`dir` | `dir` 以接口协议的主从方向描述：`"m2s"` 由主方驱动，`"s2m"` 由从方驱动 |
| `Agent` | `name`、`interface`、`role`、`fields`、`coverage`、`like` | `role`：`master` 驱动 `m2s` 信号、`slave` 驱动 `s2m` 信号、`monitor` 只采样；`like` 复用另一个 agent 的 transaction 字段 |
| `Field` | `name`、`type`（位宽整数或类型名）、`rand`（默认 `True`）、`constraint` | |
| `Env` | `name`、`agents`、`scoreboard`（默认 `True`）、`ref_model`、`coverage` | |

规则：

- 名字遵守 uvm-style.md §3 的命名规则，加载时校验；
- 删除 `tbspec.py` 中的组件不会自动删除已生成的文件，`uvm sync` 只报告"多余的文件"；
- 模板版本记录在生成文件头部，`uvm sync` 按当前 solouvm 内置（或项目覆盖）的模板版本重新生成。
