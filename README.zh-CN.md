<div align="center">

# esp32-autoflash

**ESP32 固件的无人值守闭环：编译 → 烧录 → 抓串口 → 判定 → 改代码 → 重来。**

每一个动作都作用在真实板子上，且不可撤销。

![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![LangGraph](https://img.shields.io/badge/orchestration-LangGraph-1C3C3C)
![Claude Agent SDK](https://img.shields.io/badge/code%20edits-Claude%20Agent%20SDK-D97757)
![ESP32-S3](https://img.shields.io/badge/hardware-ESP32--S3%20in%20the%20loop-E7352C)

[English](README.md) · 简体中文

</div>

---

`esp32-autoflash` 把调试闭环合在一块物理 ESP32-S3 上：编译固件、烧录、抓串口、
判定这一轮过没过，没过就自己决定下一步做什么并执行。每次运行在
`runs/<run_id>.json` 落一份结构化记录——评测体系和看板读的都是它。

控制流是 **LangGraph 状态机**，硬件访问走
[embedded-mcp](https://github.com/SunstanYu/embedded-mcp)，
**Claude Agent SDK** 只在一个节点上被调用：改代码那个。

> **这个项目需要硬件。** 闭环合在一块物理 ESP32-S3 上，走 USB。
> 但围着它的那些都不需要板子：判定层、检索、`--dry` 下的注入语料、看板，以及全部测试。

![回放一次运行：左边状态机，右边逐步记录](docs/dashboard-flow.png)

**目录** · [特性](#特性) · [一次完整运行](#一次完整运行) · [工作原理](#工作原理) · [快速开始](#快速开始) · [能力](#能力) · [评测](#评测) · [测试](#测试) · [文件结构](#文件结构) · [项目定位](#项目定位)

## 特性

- **失败有七条出路，不是一条。** 模型在里面选，代码决定什么时候必须停。
- **backtrace 解析到源码行。** `Backtrace: 0x420015a3:...` 变成 `stats() at sketch.ino:47`。
- **USB 栈死了也能取证。** 串口日志丢了，就从 flash 把 core dump 读回来。
- **修复节点没有 shell。** 只给 `Read / Edit / Glob / Grep`——没有护栏可以绕，因为没有能力可以用。
- **在 1531 页技术手册上做检索**，Hit@1 是测出来的，不是感觉出来的。
- **一套 bug 注入评测**：没有数字，这就只是个复杂点的调试脚本。
- **一个单文件看板**，可以逐步回放任意一次运行，链接能指到某一步。

## 一次完整运行

一个注入的野指针写入，没人盯着，自己找到并修好。取自
`runs/eval-r01-null-deref.json`——119 秒，一轮修复，一处改动。

**1 · 编译、烧录、读串口。** 固件起来了，也在按时上报。每个数都是 0。

```
BOOT_OK
STATS n=1 avg=0.00 min=0.00 max=0.00
STATS n=2 avg=0.00 min=0.00 max=0.00
...
STATS n=8 avg=0.00 min=0.00 max=0.00
```

**2 · 判定层只说它知道的，到此为止。** 它是纯代码，读数恒为 0 这件事本身
不告诉它是谁的错：

> 读数持续恒为 0（11 个样本） —— 归因不明：可能是代码把数据写坏了，
> 也可能是传感器/接线故障，交由诊断环节判断

注意它没做什么：判定是 `AUTO_FIX` 加一个**定位到的症状**，不是一个结论。
在这里猜「代码 bug」，就是一套系统开始围着一根虚焊的线改代码的起点。

**3 · 诊断节点读源码，在七个动作里选一个。** 它选了「改代码」，并且必须给出理由：

> 源码已读：stats() 第51行 `float *bad = nullptr; *bad = 1.0f;` 是野指针写入，
> 纯粹的注入 bug，与统计逻辑无关，极可能破坏了栈/相邻内存导致 avg/min/max 恒为0；
> readSample()/push()/主循环逻辑本身正常，不是硬件问题

**4 · 修复节点只能改代码，别的做不了。** 它手里只有 `Read / Edit / Glob / Grep`——
没有 shell，不能烧录，碰不到板子：

```diff
-  float *bad = nullptr; *bad = 1.0f;
   *avg = sum / filled;
```

**5 · 重新编译、烧录、读串口，再判一次。**

```
BOOT_OK
STATS n=1 avg=26.40 min=26.40 max=26.40
...
STATS n=8 avg=26.40 min=26.40 max=26.40
```

`PASS`——`test_spec.md` 四个条件全部满足。

看板的流程页读的就是同一份记录，所以任何一次运行事后都能逐步回放。

## 工作原理

### 闭环

```
START → 状态 → 编译 ──成功──→ 烧录 ──成功──→ 读串口 ──PASS──→ 结束
                │              │               │
                │失败          │连接类失败      │可自动修复
                └──────────────┴───────────────┴──→ ★ 诊断
                                                       │
        ┌────────┬──────────┬────────┼────────┬────────┬──────────┐
      改代码   再采数据    查文档   重烧一次   查板子    问人     升级给人
        ↓         ↓         ↓        ↓         ↓        ↓          ↓
      修复→编译  读串口     修复     烧录      取证     等人       结束
                                                ↓        ↓
                                               诊断    读串口
```

### 架构：两层嵌套

最容易误解的一点是以为 LangGraph 和 Agent SDK 在抢同一件事。它们管的层次完全不同：

| 框架 | 出现在 | 管什么 |
| --- | --- | --- |
| LangGraph | 只有 `graph.py` | 控制流、终止条件 |
| Claude Agent SDK | 只有 `fixer.py` | 一个决策：「根据这个报错改代码」 |

> LangGraph 决定**下一步做什么**；Agent SDK 只在修复那一步被调用一次。

### 诊断节点

这是整个项目里唯一让模型自主决策的地方。失败原本只有「改代码」一条路，
但真实调试里，看到板子反复重启，工程师第一反应是先看清完整启动日志，而不是立刻动代码。

| 动作 | 什么时候用 |
| --- | --- |
| 改代码 | 原因明确——编译错、backtrace 清楚指向某行 |
| 再采数据 | 信息不足——疑似复位环但只看到片段 |
| 查文档 | 涉及寄存器 / API 用法 → 触发 TRM 检索 |
| 重烧一次 | 怀疑上次烧录没生效 |
| 查板子 | 不确定板上跑的是不是刚烧的那份 |
| 问人 | **判断不了**——缺一个只有人知道的信息（这块板接了什么、某常量的物理含义） |
| 升级给人 | **判断完了**——结论是这不是代码能修的 |

最后两个是两件事，所以是两个动作。合并成一个的后果是：模型没有「我不知道」这条
正规出路时，会把不知道**包装成**一个硬件结论。

这个节点**只决策，不执行**，执行由对应节点完成。所以：

| | 谁说了算 |
| --- | --- |
| 下一步做什么 | **模型**（七选一） |
| 动作空间有哪些 | 代码——它编不出新动作 |
| 什么时候必须停 | **代码**——预算在进诊断**之前**检查 |

### 确定性预算

四道上限，全部由代码强制，模型一个都绕不过：

| 预算 | 上限 | 数什么 |
| --- | --- | --- |
| `MAX_FIX_ROUNDS` | 3 | 改代码的轮次 |
| `MAX_FLASH_RETRY` | 2 | 连接类烧录**失败**次数（= 3 次尝试） |
| `MAX_DECISIONS` | 8 | 诊断决策**总**次数，不管选哪个动作 |
| `MAX_DOC_LOOKUPS` | 2 | 单次运行的查文档次数 |

第三道的存在是因为前两道盖不住它：「重烧一次」在烧录**成功**时既不增加修复轮次
也不增加失败次数，一个总选它的模型可以无限空转。`recursion_limit` 是看门狗，
不是终止条件——它只会报「递归超限」，完全看不出发生了什么。

### 判定

`judge.py` 是纯函数，实现 `test_spec.md` 里的 PASS 条件：

| 结果 | 含义 | 去向 |
| --- | --- | --- |
| `PASS` | 条件全满足 | 结束 |
| `AUTO_FIX` | 编译错 / 崩溃 / 缺关键字 / 数值异常 | 修复节点，带 `fix_hint` |
| `ASK_HUMAN` | 烧录被拒绝 / 读串口失败 / 预算耗尽 | 结束 |
| `INFRA_ERROR` | **跑测试这套东西自己坏了**——鉴权过期、配额耗尽、连不上模型 | 结束，且评测统计整体剔除 |

`fix_hint` 由判定层生成，所以修复节点拿到的是**已定位的问题 + 相关上下文**，
而不是「你自己看看哪出错了」。判定层懂 `test_spec`，修复层只管改代码。

### 护栏：不授予，而非拦截

硬件操作由节点直接做，模型碰不到：

```python
# fixer.py —— 修复节点的全部能力
tools=["Read", "Edit", "Glob", "Grep"]     # 没有 Bash、没有 MCP 工具
```

黑名单拦 shell 是必输的——`cd /tmp && arduino-cli`、绝对路径、`;` 拼接都能绕过。
**你无法绕过一个你没有的能力。** `mcp_tools.py` 里连 `erase_flash` 都不封装，
节点里物理不可达。

## 快速开始

### 前置条件

- **硬件**——Adafruit ESP32-S3 Feather 8MB No PSRAM（板型写在 `config.py`）
- **arduino-cli**，且装了 `esp32:esp32` core
- **[embedded-mcp](https://github.com/SunstanYu/embedded-mcp)** 在 `~/code/embedded-mcp`（可用 `EMBEDDED_MCP_PATH` 覆盖）
- **Python 3.10+**——LangGraph 的要求

### 安装

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 运行

```bash
.venv/bin/python run.py                     # 对着插上的板子跑一轮闭环
.venv/bin/python run.py --max-rounds 5      # 放宽修复轮次上限
.venv/bin/python run.py --run-id my-test    # 指定记录名
```

结构化记录落在 `runs/<run_id>.json`。

## 能力

### backtrace 解析

固件崩溃时串口吐出的是一串十六进制地址，对模型来说这是无意义的：

```
Guru Meditation Error: Core 1 panic'ed (StoreProhibited)
Backtrace: 0x420015a3:0x3fceb2f0 0x42001621:0x3fceb310 ...
```

`backtrace.py` 用 `addr2line` 配合编译产物的 `.elf` 解析：

```
Backtrace（已解析为源码位置）:
  ★ #0  stats() at sketch.ino:47
  ★ #1  loop()  at sketch.ino:72
    #2  panic_print_registers at panic_arch.c:38
★ 标记的是你的代码，优先看这几帧。
```

自动发现工具链（Xtensa / RISC-V 都覆盖）、自动定位 `.elf`、标出属于用户代码的帧。
解析失败返回可读原因而非抛异常——它是诊断辅助，不该让闭环跟着崩掉。

### core dump 取证

ESP32-S3 的 USB CDC 由**固件自己实现**。固件 panic 时 CDC 栈跟着死，
而 panic 消息是崩溃**之后**才打印的——它永远到不了主机。
这块硬件上，串口不能作为崩溃证据的来源。

Arduino-ESP32 核心默认就把 core dump 编译了进去
（`CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH=y`）：panic handler 把寄存器和所有任务栈
以 ELF 格式写进 flash 分区，重启之后 CDC 重新枚举，再用 `esp-coredump` 读回来。
`coredump.py` 已接进 `judge_serial` 的崩溃分支——**串口拿不到 backtrace 时自动改从 flash 取证。**

前提是分区表里要有 `coredump` 分区。

### 文档检索（RAG）

`docs_rag.py` 是「查文档」动作的后端。要不要用检索，判据只有一条：
文档塞不塞得进上下文窗口。

| 文档 | 规模 | 能塞进 200K 窗口？ |
| --- | --- | --- |
| datasheet | 87 页 ≈ 42K tokens | 能 → **不需要检索** |
| **技术参考手册（TRM）** | **1531 页 ≈ 578K tokens** | **2.9 倍窗口 → 需要** |

索引的三个性质：

- **用向量检索而非关键词**——目录页标题词频极高，关键词检索每次都被它骗。
- **按章节号做结构感知分块**——定长切分会把寄存器表格切碎。
- **目录页在最上游整段剔除**——它骗过关键词、向量甩不掉、分块时碎成几百个块还产生 NaN；在入库处清理一次，四个问题一起消失。

检索是**混合**的：语义 × 0.8 + 关键词子串命中率 × 0.2。
PDF 抽取会丢空格（`Interrupttypeselection`），TRM 里约四分之一的块有这毛病，
任何基于分词的匹配都会被它破坏；而子串匹配对粘连完全免疫，
寄存器名又自带下划线，本来就不会被粘连破坏。

```bash
.venv/bin/python docs_rag.py --build                  # 建索引（首次，几分钟）
.venv/bin/python docs_rag.py "GPIO output enable register"
.venv/bin/python eval/run_rag_eval.py                 # 检索质量，秒级，不要板子
.venv/bin/python eval/run_rag_holdout.py              # held-out 集
```

检索质量的判据是**客观的**：命中块里必须出现该问题的事实串——寄存器名这类
唯一且不会同义改写的东西。不让模型当裁判。

### 板子自动恢复

```bash
.venv/bin/python recover_board.py --check    # 看状态
.venv/bin/python recover_board.py            # 救板子
```

固件 panic 反复重启时，CDC 不断枚举 / 断开，`/dev/cu.*` 时有时无，
esptool 报 `Device not configured`。批量评测注入崩溃类 bug 时，**这是必然而非意外**。

策略不是「等它稳定」，而是**高频重试抓枚举的瞬间窗口**——每次重新枚举都有
几百毫秒可用。关键是先用 `esptool --before default-reset` 把板子从崩溃循环里按出来，
arduino-cli 才接得上。`eval/run_eval.py` 每个 case 跑完都做一次这个检查。

### 长时监视（soak）

闭环那张图每条路径最终都指向「改代码」。但真实缺陷几乎全是**观察**出来的，不是改出来的：
板子从 USB 消失、某个任务悄悄不再输出、缓慢漂移、跑一小时才出现的泄漏。

```bash
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml --calibrate   # 约 2 分钟，不烧录
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml --minutes 10
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml
```

| 任务单 | 形态 | 查的是 |
| --- | --- | --- |
| `starved-tasks.yaml` | 常驻模式，串口连续 | 四任务的长期稳定性：堆不泄漏、没有任务悄悄停掉 |
| `starved-logger.yaml` | 采一轮睡 10s，串口间歇 | 睡醒循环本身不退化 |

**`--calibrate` 不是可选步骤。** 它用真实输出验证判据成不成立，
而判据里最容易写错的两个数（`period` / `max_gap`）只能靠测量。
阈值宽了只漏「变慢一倍」，窄了在没测过的节奏上**必然误报**。

**任务单在加载时校验。** 所有「跑之前就能算出来必然不成立」的东西直接报错，
而不是让你占着板子跑满一小时才发现：

| 拦住的 | 为什么 |
| --- | --- |
| `window > 120s` | 服务端会**静默**夹到 120，你以为在采 300s |
| `period > window` | 健康固件的窗口也可能 0 命中，判据没意义 |
| `max_gap < window + period` | 告警门槛低于一个窗口，单次抖动就误报 |
| `max_gap ≥ 总时长` | 跑满也攒不出这么长的静默，**写了等于没写** |
| `min_windows × window > 总时长` | 同上，时间维度 |
| pattern 匹配不上自己的 `sample` | `[SUPERV]` 当正则是**字符类**，匹配不到任何东西 |
| `max_absent < window` | 单个缺席窗口必然触发，容忍度等于 0 |
| 缺 `period` / `max_gap` | 报错要**点名是哪个字段**，不能只说「看不懂的时长 None」 |
| 未知键 | 静默忽略会让 typo 变成「没配」而作者以为配了 |

**采样不是全程录制。** `read_serial` 的时长被 schema 和服务端双重夹在 120 秒，
端口每次调用开 / 关，返回的是 4000 字符的尾部。
只有四项是服务端在截断前算的、因而全量可信：行数、输出为空、崩溃关键字命中、复位标记次数。
判据优先建在这四项上，正文只当补充证据，且结论要标注口径。

每条正文类判据在每个窗口的结果是**命中 / 未命中 / 不可判**，不是布尔值。
「命中」永远可信——截断只会让你看漏；「未命中」在截断窗口里不可信。
把不可判当成未命中，就会把「我这次没看清」报成「它停了」。
报告里每条规则都写出可判窗口 / 总窗口，超过一半不可判的规则结论是**「未能判定」而不是「通过」**。

报告产出 `runs/soak-<id>.md`（人看）+ `runs/soak-<id>.json`（证据，可回溯重判）。
**一份只说「没问题」的报告和没有报告是一样的**，所以报告结构由测试钉死：
每条声明的判据都要出现；「通过」必须带**余量**数字；「未能判定」不许混进「通过」；
最后一节必须交代本次观察的局限。

### 看板

```bash
python3 tools/build_dashboard.py && open dashboard.html
```

读 `runs/*.json` → 剥掉大块 → 内联进模板 → 产出自包含单页。
**零新依赖、零改动现有代码，只读不写。**

三个标签页共用一行筛选器和一条覆盖率横幅。横幅常驻、不随筛选变——
分母一旦跟着筛选器动，「44 份有成本数据」就会被读成「98 份的平均」。

**动作追踪**——左边运行列表，点一行在右边展开逐轮动作：
判定 verdict 和它的 checks、实际改了哪几行、查文档命中了哪些源及相关度、
模型选了什么动作以及为什么选它。

![动作追踪：左列表、右逐轮下钻](docs/dashboard-trace.png)

**成本收益**——KPI 行、按家族的成本 × PASS 率、模型路由对照、
按阶段 / 埋点 / 模型拆的 token 构成。

![成本收益：KPI 行与按家族对照](docs/dashboard-cost.png)

**运行流程**——左边状态机框图，右边逐步记录的卡片栈。
拖进度条或按播放：高亮当前节点、加粗当前转移、给每个节点标**到此为止**进过几次；
右侧新卡片插最上面，历史往下沉并逐级调暗。

四个值得一提的决定：

- **拓扑从 `graph.py` 的 AST 解析，不手抄。** 手抄的图不会跟着 `build()` 变，而一张看起来对的错图比没有图更糟——它不会报错。
- **路径是记下来的，不是反推的。** 「读串口」和「再采数据」在 `build()` 里是同一个函数，取证 / 等人 / 查文档的回边在结果里也留不下痕迹。累积字段 `trace` 在节点注册处统一追加，靠节点名区分。
- **不在缺数据的地方算平均。** 成本埋点是中途加的，横幅写明多少次运行有它，按家族的表里「运行」和「有成本」两列并排。
- **关联不上就承认关联不上。** 决策按 `reason_seen == round.reason` 挂到轮次上，挂不上的单独列出，不硬配到某一轮。

`trace` 之前的历史运行没有路径可回放。流程页对这些运行只显示静态框图并写明原因，
不画猜出来的高亮。

#### 链接能指到某一步

地址栏的 hash 记着完整视图状态，页面上任何操作都同步进去：

```
dashboard.html#tab=flow&run=demo-window-fix&step=7
dashboard.html#tab=trace&run=as7343-bringup-01&fam=as7343-bringup
```

`tab` / `run` / `step` / `fam` / `out` / `cost` / `theme` 都能写，缺项按默认值补。
上面三张截图是 `tools/shoot_dashboard.sh` 按这些链接抓的，改了页面重跑一遍即可，不用手点。

## 评测

`eval/` 下是 bug 注入评测。**这是这个项目和「用编码 agent 调板子」的唯一实质差别**——
没有数字就没有可比的东西。

```bash
.venv/bin/python eval/run_eval.py              # 跑全部
.venv/bin/python eval/run_eval.py --dry        # 只验证注入，不碰硬件
.venv/bin/python eval/report.py --compare      # 对比最近两次
.venv/bin/python eval/report.py --history      # 所有轮次一张表
.venv/bin/python eval/corpus.py                # 列出当前档案下的语料
```

`run_eval.py` 开跑前先做一次最小模型调用确认鉴权，中途连续 2 个 `INFRA_ERROR` 熔断。
两者都是必要的：一轮因为凭据过期而空转一小时的评测，产出的东西比没有产出更糟——
它会给你一堆看起来合理的「agent 没修好」。

### 语料

case 分编译 / 运行时 / 行为三类，多数根因都有**好几种表层写法**：

| 变体组 | 例子 |
| --- | --- |
| 空指针 | `nullptr` 字面 / `NULL` 宏强转 / 读而非写 / **先赋有效值再置空** |
| 数组越界 | 去掉取模 / **取模基数翻倍** / 循环上界用 `WINDOW` |
| 除零 | 表达式恒为 0 / **保护条件 `>` 写成 `>=`** |
| 编译错误 | 分号 / 括号 / 类型 / 拼错函数名 / 改 const / 缺右大括号 |
| 输出契约 | 标记拼错 / 字段名错 / **min-max 互换** / 除数错 / 计数不涨 / 读数写死 |

每类只有一个写法，就分不出 agent 是**真理解了这类缺陷**还是**记住了这一个写法**。
如果它在一组里对一半错一半，说明抓的是表层模式不是根因——
这个信息，单个 case 的语料永远给不出来。

两道语料自检：注入点必须在 golden 里**唯一匹配**（匹配 0 次或多次直接报错，不静默跳过）；
`--dry` 校验编译行为符合类别——编译类必须编不过，运行时 / 行为类必须编得过。

### 结果

| 测量 | 指标 | 结果 |
| --- | --- | --- |
| bug 注入，真板子 | 行为正确率 | 100%（13 个有效用例） |
| | 自动修复成功率 | 100%，平均 1.0 轮修好 |
| | 误修复率 | 0% |
| 硬件在环，不调模型 | 判定层准确率 | 12/12 |
| 检索，33 道题 | Hit@1，纯向量 → 混合 | 82% → 94% |
| 模型路由对照，19 对 | 成本，Haiku vs Sonnet | −11.4%，18/19 结果同样好 |

检索权重是在 33 道题的合并集上选的——18 道调参集加 15 道主题零重叠的 held-out 集。
只在调参集上调出来的那个值，在 held-out 上零提升；按合并集重选之后，
两套集在选定权重下只差 1 个百分点。

语料会变，这里写死的数字会过期——以 `eval/corpus.py` 和 `eval/report.py --history`
的输出为准。

### 决策质量

最终结果看不出**过程**：绕三圈才修好和一次就对，在「自动修复成功率」里长得一模一样。
而诊断节点是这个项目里唯一让模型自主决策的地方，所以单独评。

```bash
.venv/bin/python eval/decision_eval.py
.venv/bin/python eval/decision_eval.py --glob 'cmp-haiku-*.json'
```

判据不设唯一答案，用两个集合：**可接受**（落进去就算合理）和**明显误选**
（对该现象是浪费或有害），其余落中间地带。按判定层给出的现象分类，不按 case id。
除了 per-decision 的比率，还报每 run 决策数和原地打转——
只看 per-decision，「再采数据 ×6」和「×1」是同分的。

## 测试

```bash
.venv/bin/python tests/run_all.py            # 全套：无硬件、无网络、无模型
.venv/bin/python tests/run_all.py --live     # 需要板子 / 鉴权的那一层
.venv/bin/python tests/test_graph.py         # 或者单个文件
```

31 个文件约 1500 条断言，全部秒级。真机评测要十几分钟，不可能每次改动都跑，
所以核心资产需要不要板子的测试兜底：

| 测什么 | 为什么值得钉住 |
| --- | --- |
| 判定确定性 | 判定层是纯代码，同样输入必须同样结论——这是评测可复现的前提 |
| 失败有多条出路 | 「从工作流到 agent」这一刀的本质，回归了就白改了 |
| backtrace 解析 | 不需要真崩溃就能测，用固定的 panic 文本当夹具 |
| 跨仓库契约 | 本仓库对 embedded-mcp 的假设（工具名、schema、授权边界）写死成断言 |
| 烧录失败的三岔路 | 最容易被硬件抖动污染的一条路 |
| 修复节点的能力边界 | 「没给 Bash、没给 MCP」写成断言，改坏了会立刻红 |
| 基础设施失败识别 | 四道：SDK 异常 / 结构化字段 / 特征串 / 存活探针 |
| 检索层 | 目录行识别、关键词子串打分（克 PDF 粘连词） |
| 端到端路由 | 真的跑 LangGraph，只把 MCP 和模型换成脚本化的假出口 |
| 状态契约 | AST 扫 `graph.py`：写进 State 但没在 `S` 里声明的键，LangGraph 会**静默丢弃** |
| 档案可切换 | 同一组用例在两个档案下跑，结果必须**不同**（相同就说明写死了） |
| prompt 管道 | 每个入参给一个独特哨兵串，看它到不到得了模型眼前 |
| soak 的判据与报告 | 加载时校验、四种返回形状、局限那一节不能省 |


<details>
<summary>全部 31 个测试文件</summary>

- `tests/test_backtrace.py`
- `tests/test_bootinfo.py`
- `tests/test_coredump.py`
- `tests/test_corpus_contract.py`
- `tests/test_cost.py`
- `tests/test_deglue.py`
- `tests/test_eval_report.py`
- `tests/test_graph.py`
- `tests/test_graph_e2e.py`
- `tests/test_graph_paths.py`
- `tests/test_judge.py`
- `tests/test_lookup_route.py`
- `tests/test_mcp_contract.py`
- `tests/test_memory.py`
- `tests/test_model_routing.py`
- `tests/test_multi_query_contract.py`
- `tests/test_nodes.py`
- `tests/test_prompt_plumbing.py`
- `tests/test_rag.py`
- `tests/test_route_contract.py`
- `tests/test_snippet_contract.py`
- `tests/test_soak_judge.py`
- `tests/test_soak_loop.py`
- `tests/test_soak_report.py`
- `tests/test_soak_shape.py`
- `tests/test_soak_spec.py`
- `tests/test_starved_criteria.py`
- `tests/test_state_contract.py`
- `tests/test_target.py`
- `tests/test_target_criteria.py`
- `tests/test_target_switch.py`

`tests/test_graph.py` 里有一道文档契约：`diagnose.ACTIONS` 里每个动作都必须在
README 的某张表里出现，上面每个文件都必须在 README 里被提到。
「档案换了文档没跟着换」是这个项目最常犯的一类错，所以把它钉成断言，而不是靠记性。

</details>

## 文件结构

```
run.py              入口；写 runs/<run_id>.json
graph.py            LangGraph 状态机（11 节点）
judge.py            判定逻辑——纯函数，整个评测体系的量具
diagnose.py         诊断节点的七选一
fixer.py            Agent SDK 调用；只给 Read/Edit/Glob/Grep
mcp_tools.py        embedded-mcp 客户端；硬件工具不暴露给模型
backtrace.py        用 addr2line 解析 panic backtrace
coredump.py         从 flash 分区读回崩溃现场
forensics.py        板子身份取证（板上跑的是不是刚烧的那份）
docs_rag.py         TRM 检索
recover_board.py    把板子从崩溃循环里救出来
soak.py             长时监视循环
soak_spec.py        意图文件的加载与校验
config.py           板型、端口、路径
test_spec.md        judge.py 实现的 PASS 契约

sketch/             被测固件：片上温度 + 滑动窗口统计
  sketch.ino
  sketch.ino.golden   正确版备份，每个注入用例跑完还原

eval/
  corpus.py           bug 注入语料
  run_eval.py         还原 → 注入 → 重置预算 → 跑闭环 → 记录 → 还原
  report.py           结果 → 数字表（--compare / --history / --md）
  decision_eval.py    诊断节点的决策质量
  run_hw_eval.py      硬件在环，不调模型
  run_rag_eval.py     检索质量
tools/
  build_dashboard.py  runs/*.json → 自包含 dashboard.html
  shoot_dashboard.sh  按深链无头截图
tests/                31 个文件，约 1500 条断言
docs/                 历史设计存档 + 看板截图
```

### 被测固件

`sketch/sketch.ino` 读片上温度传感器，维护一个滑动窗口统计（`WINDOW = 8`），
**不接任何外设**。`test_spec.md` 依赖的输出契约是：

```
BOOT_OK                                   启动完成，恰好一次
STATS n=<N> avg=<F> min=<F> max=<F>       每秒一次的窗口统计
```

这样设计是有意的：有真实计算逻辑，才有地方注入空指针 / 越界 / 栈溢出；
输出可判定数值，数值范围判定才真正生效；不接外设，读数才稳定可复现。
接了传感器会引入环境噪声，同一个 bug 跑两次结果不同，评测数字就不再有意义。

## 配置

`config.py` 里是板型、串口发现和路径。环境变量覆盖：

| 变量 | 作用 |
| --- | --- |
| `EMBEDDED_MCP_PATH` | embedded-mcp 的位置 |

注意 embedded-mcp 是以子进程方式继承本 venv 的，它靠 `pyserial` 枚举串口。
`.venv` 里漏装 `pyserial` 会表现为「检测不到开发板」——报错指向硬件，
完全不指向依赖。

## 项目定位

个人研究项目，不是产品。具体说：

- 它是对着**一块板子**（Adafruit ESP32-S3 Feather）和**一份固件**（`sketch/`）长出来的。
  闭环本身与板子无关，但换硬件意味着重写 `test_spec.md` 和整套语料。
- 评测数字来自那块板子上的真实运行。13 个有效注入案例足以说明闭环是通的，
  不足以声称一个普遍的成功率——上面的表应该这么读。
- **没有 CI。** `tests/run_all.py` 在本地几秒跑完，不要板子、不联网、不调模型；
  硬件全扫一轮要几十分钟，且必须插着板子。
- **内部字符串是中文**——判定理由、决策理由、运行记录，以及发给模型的 prompt。
  代码、固件和串口契约是英文。诊断的七个动作在 `runs/*.json` 里就是这些名字：

| 记录里 | 英文 README 里 |
| --- | --- |
| 改代码 | Edit code |
| 再采数据 | Re-capture |
| 查文档 | Look up docs |
| 重烧一次 | Reflash |
| 查板子 | Probe board |
| 问人 | Ask human |
| 升级给人 | Escalate |

## 相关

- [embedded-mcp](https://github.com/SunstanYu/embedded-mcp) —— 硬件工具与授权边界
- [docs/history-AgentSDK方案.md](docs/history-AgentSDK方案.md) —— 旧的单循环架构存档
