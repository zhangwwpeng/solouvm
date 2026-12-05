# Fast compile

`solouvm check` 的目标：改完代码后，在几秒到几十秒内知道"能不能编过"，而不必等一次几分钟到几十分钟的完整编译与 elab（E 区需求）。

> 标注“待验证”的地方需要在真实工程和工具版本上确认。

## 1. 单层检查

```text
solouvm check
  slang 全量检查        所有分组            几秒～几十秒   语法、语义、类型、宏、include
```

`check` 将文件清单和诊断日志写入 `.solouvm/check/<sim>/`，`<sim>` 为当前仿真器实例名。

## 2. slang 层

### 2.1 调用方式

solouvm 调用 `slang` 可执行文件（E-01），不使用 pyslang：它是编译型扩展，无法以 vendor 方式内置（N-02）。

```text
slang -f .solouvm/check/<sim>/check.f --lint-only --diag-json - [check.slang_args...]
```

`check.f` 由 `check` 生成，内容是合并的文件清单去掉 `check.exclude` 匹配的文件，加上全局与分组的 `+incdir+`、`+define+`，以及 UVM 源码（`check.uvm_src` 下的 `uvm_pkg.sv` 与对应的 `+incdir+`，E-11）。在 A 上运行时，其中的 `${VAR}` 由 solouvm 先用 A 的环境展开，再交给 slang。

待验证：

- `--lint-only` 与 `--diag-json` 等参数在所用 slang 版本中的确切名称与行为；没有 JSON 诊断输出时，退回解析文本诊断 `file:line:col: error: message`；
- UVM 库能否被 slang 完整解析，需实测各 UVM 版本；
- 只做 lint（不做完整 elab）时，未例化模块的参数相关错误能查到多少；
- 在 B 上运行时，slang 能否自己展开 `.f` 中的 `${VAR}`。

### 2.2 例外

slang 解析不了的内容必须能排除（E-03）：

| 情况 | 处理 |
|------|------|
| 加密 IP（`pragma protect`） | 加入 `check.exclude`；被排除文件中定义的模块，在其他文件中被例化时可能报"未知模块"，用 slang 的忽略未知模块选项消除 |
| 厂商私有系统任务（如 `$fsdbDumpvars`） | slang 默认会报未知系统任务，用对应的警告开关降级或关闭 |
| 厂商私有语法扩展 | 只能排除该文件；交给真实仿真器的完整编译 |

通过 `check.slang_args` 追加 Slang 选项。`init` 生成的项目会设置 `["--timescale", "1ns/1ps"]`，为未声明时间单位的 UVM 库和设计单元提供默认值。使用 Slang 检查 UVM 工程时，将 `check.uvm_src` 指向含 `uvm_pkg.sv` 的 UVM 源码目录。

用 Verilator 运行 `init` 生成的 AXI 样例时，将兼容的 UVM 库目录以 `+incdir+` 加入 `FILES["tb"]`，并把库的 `uvm_pkg.sv` 放在工程的 UVM package 之前。使用无 DPI 的 UVM 库时，在 `defines` 加上 `UVM_NO_DPI`，并在 `builds.default.compile_opts` 加上 `["--timescale", "1ns/1ps"]`。可通过 `solouvm run --case smoke --seed 1` 固定种子运行。样例向 RTL 发出一笔地址事务，scoreboard 检查 monitor 采到的地址与长度。

### 2.3 运行位置

`check.where`（E-09）：

| 值 | 行为 |
|----|------|
| `auto`（默认） | A 上能找到 slang 就在 A 跑；否则经 provider 在 B 上跑 |
| `local` | 必须在 A 上跑 |
| `remote` | 必须在 B 上跑；会先 push |

在 A 上跑时，文件清单里位于项目根之外的路径（F-07）可能在 A 上不存在，此时自动改为在 B 上跑，并给出提示。

### 2.4 输出

诊断统一整理成（E-02）：

```text
rtl/axi_slv.sv:120:14: error: use of undeclared identifier 'addr_nxt'
tb/pkg/axi_env_pkg.sv:45:3: warning: unused variable 'cnt'

slang: 1 error, 1 warning in 3.2s (412 files)
```

`--format gcc` 输出与上面相同，便于 VS Code 等编辑器的 problem matcher 识别；`--format json` 输出结构化结果。

### 2.5 检查范围

slang 每次解析完整的检查清单（Q4）。

## 3. 待验证事项汇总

- [ ] slang 的 lint-only、JSON 诊断、忽略未知模块、关闭未知系统任务告警等参数的确切名称（2.1、2.2）
- [ ] slang 能否展开 `.f` 中的 `${VAR}`（2.1）
- [ ] slang 对 UVM 1.2 / IEEE 1800.2 库的解析情况（2.1）
- [ ] 全量 slang 在实际工程上的耗时（2.5）

## 附录：实测记录

（实现 E-01 ~ E-03 后填写：工程规模、文件数、slang 版本、耗时。）
