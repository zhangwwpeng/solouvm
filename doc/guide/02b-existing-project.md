# 02b 接入已有 RTL/UVM 工程

在已有工程根目录执行 `init --from-existing`。该命令生成 `solouvm.conf.py`、`filelist.py`、`case.py` 和空的 `tbspec.py`。现有 `Makefile`、`.gitignore`、RTL、测试平台和 `.f` 由原工程继续维护。任一生成目标已存在时，命令返回 `CFG_INVALID`。非交互调用须提供文件清单、顶层模块和 UVM test 名。

## 本地样例

以下布局用内置 `fake` 验证接入和回归流程。`sim/rtl.f` 引用 `-F nested.f`，`sim/nested.f` 列出 `$ONBOARD_RTL/design.sv`，`sim/top.f` 列出 `top.sv`。工程原有 `Makefile` 和两个 SV 文件。

```bash
export ONBOARD_RTL="$PWD/rtl"
solouvm init --from-existing --simulator fake --dotf-mode F \
  --dotf sim/rtl.f --top-dotf sim/top.f --top tb_top --uvm-test existing_smoke
solouvm doctor --probe-compile --json
solouvm validate
solouvm plan --seed 1
solouvm regress --case smoke --seed 1
```

实测生成四个文件，探针返回 `FAKE-SIM 1.0` 和执行目录，`validate` 成功，`plan` 生成 `smoke__1`，回归结果为 1 passed。`fake` 验证 CLI、生成和判定流程。实际 SV 编译与 UVM test 执行需要配置真实仿真器。

生成的 `solouvm.conf.py` 如下。`filelist.py` 的 `rtl` 组固化为 `["rtl/design.sv"]`，`top` 组保留 `["-F sim/top.f"]`。`case.py` 定义固定种子为 `[1]` 的 `smoke`，`tbspec.py` 为 `ENVS = []`。

```python
CFG = {
    "simulators": [{"name": "fake", "builtin": "fake"}],
    "top": "tb_top",
    "builds": {"default": {"compile_opts": []}},
    "run": {"opts": []},
    "pkgs": {"project": {"path": "."}},
    "use": [use("project")],
}
```

使用真实工具时可给命令增加 `--compile-opts='-sverilog -debug_access+all'` 或 `--sim-opts='+UVM_VERBOSITY=UVM_MEDIUM'`。两个选项分别通过 `shlex.split` 转成参数列表。以短横线开头的值用 `--compile-opts='…'` 绑定到选项。

## 文件清单的解析与分组

| 选项 | 相对路径的基准 |
| --- | --- |
| `--dotf-mode f`（默认）和嵌套 `-f` | pkg 根目录。生成配置中的 `project` pkg 根就是工程根 |
| `--dotf-mode F` 和嵌套 `-F` | 对应 `.f` 所在目录 |

`--dotf` 和 `--top-dotf` 的参数均从工程根定位，可多次传入。同组内按参数和文件中的顺序展开，子清单继承父条目组。生成的 `--dotf` 条目属于 `rtl`，`--top-dotf` 条目属于 `top`。收集顺序为 `rtl`、`tb`、`top`，同一个物理源文件第一次出现的位置生效。

只有一张混合清单时，可用 `--top-dotf sim/mixed.f` 将整张清单放入 `top`。把依赖的 package、模块、顶层和 bind 按编译顺序列在清单里。需要按组管理时，可另外准备 `rtl` 和 `top` 两张清单。

预检共用 pkg 的路径、嵌套和选项规则，错误会指出 `.f` 文件及行号。把仿真器开关移到 `--compile-opts`，把 `-y` 目录整理为显式文件清单或独立 pkg。普通 pkg 拒绝绝对路径、变量路径以及越出包根的路径。

接入时，`.f` 的路径参数可使用 `$VAR`、`${VAR}` 和 `${VAR:-default}`。在 A 侧调用前设置变量，预检输出变量展开的位置和值。展开后的路径须位于 pkg 内。包含展开的组会在 `filelist.py` 固化为包内字面路径，B 侧可直接使用同步后的相对路径。更新原 `.f` 后，需要同步更新已固化组。其余组继续引用原清单。

## SSH + LSF 样例

先以 `--simulator vcs` 生成基础文件，再在工程根添加 `solouvm.local.py`。将下列主机、执行目录、队列和 setup 换成现场值。该组合在本轮标记为 unverified。

```python
LOCAL = {
    "provider": "farm",
    "providers": {
        "farm": {
            "transport": {
                "kind": "ssh",
                "host": "user@eda-login",
                "workdir": "/shared/work/user/project",
            },
            "sync": {"kind": "rsync"},
            "launcher": {"kind": "lsf", "queue": "normal"},
            "setup": "source /shared/tools/eda-env.sh",
        },
    },
}
```

```bash
solouvm doctor --probe-compile --probe-timeout 60 --json
solouvm validate && solouvm plan --seed 1
solouvm regress --case smoke --seed 1
```

登录机和计算节点都要能访问相同的执行目录。`doctor` 报告 `transport` 的登录机，LSF 探针报告实际执行节点。`lsf_queue` 验证队列可查询以及指定队列的开放状态，提交能力由 `--probe-compile` 走同一组 `bsub -K` 参数验证。传输操作默认为 60 秒，提交耗时包含排队时间。客户端没有单独的排队时限。超时后按已知 job ID 或本次 job 名尽力取消。遇到断连或强制终止时，执行目录可能留下 `.solouvm-doctor-*`，后续 `doctor` 会清理归属匹配且过期的目录并给出 warning。

## Verified 工具矩阵

| 传输 / launcher | 后端 | 状态 | 验证范围 |
| --- | --- | --- | --- |
| 本地 / make | fake 1.0 | verified | 2026-12-05，macOS 本地临时工程。接入、探针、validate、plan 和一条回归 |
| 本地 / make | Verilator、Xezim、VCS、Xcelium、Questa | unverified | 命令模板具有最小探针输入，真实版本、工具链和 license 需现场验证 |
| SSH + rsync / LSF | VCS 或 Xcelium | unverified | 待验证登录机和计算节点、队列、共享执行目录以及 license |

探针使用单个 `solouvm_probe` SV 模块和合成的分组清单。VCS、Xcelium、Questa 和 Xezim 按各自后端模板执行最小构建。Verilator 的 `--binary` 路径需要可用的 C++ 工具链。`fake` 使用随 solouvm 分发的脚本。自定义后端需要能用标准 build 占位符和最小输入启动。探针验证工具链基线，工程的编译选项与完整 testbench 由 `regress` 验证。

相关页面见 [快速上手](02-quickstart.md)、[CLI 参考](10-cli-reference.md)、[常见问题与排错](11-troubleshooting.md) 和 [手册目录](README.md)。
