# ESP32 自动烧录调试闭环

让 agent 无人值守地跑完 **编译 → 烧录 → 抓串口 → 判定 → 改代码 → 重来**,
动作作用在**真实硬件**上,且不可撤销。

架构:**LangGraph 状态机**(控制流) + **embedded-mcp**(硬件工具与护栏)
+ **Claude Agent SDK**(仅用于"改代码"这一个节点)。

> 2026-09-14 从 Claude Agent SDK 单循环重写为 LangGraph 状态机。
> 旧架构存档见 [docs/history-AgentSDK方案.md](docs/history-AgentSDK方案.md)。

---

## 快速开始

```bash
# 依赖（langgraph 需要 py3.10+，系统 python 是 3.9，所以用独立 venv）
/opt/homebrew/bin/python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 板子插上 USB 后，跑一轮闭环
.venv/bin/python run.py
```

跑完在 `runs/<run_id>.json` 落一份结构化记录。

```bash
.venv/bin/python run.py --max-rounds 5      # 放宽修复轮次上限
.venv/bin/python run.py --run-id my-test    # 指定记录名
```

### 前置条件

- **硬件**:Adafruit ESP32-S3 Feather 8MB No PSRAM(板型写在 `config.py`)
- **arduino-cli** 已装,且装了 `esp32:esp32` core
- **[embedded-mcp](https://github.com/SunstanYu/embedded-mcp)** 在 `~/code/embedded-mcp`
  (路径可用 `EMBEDDED_MCP_PATH` 覆盖)

---

## 架构:两层嵌套

最容易误解的一点——**同时用了 LangGraph 和 Agent SDK,但管的层次完全不同**:

```
run.py
   ↓
┌─ LangGraph 状态机（graph.py，11 节点）─────────────────────────┐
│                                                                 │
│  [状态] → [编译] → [烧录] → [读串口]      ← 普通 Python 代码     │
│              ↓        ↓         ↓            直调 MCP 工具       │
│           (判定)   (判定)    (判定)                             │
│              └────────┴─────────┘                              │
│                       ↓ 失败                                    │
│                  ★ [诊断] ← 模型在七个动作里选（agent 自主性）   │
│                       │                                         │
│   ┌──────┬──────┬─────┼─────┬──────┬──────┐                   │
│   ↓      ↓      ↓     ↓     ↓      ↓      ↓                    │
│ [修复][再采数据][查文档][烧录][取证][等人][升级给人]              │
│      │                  │                                       │
│      │              (RAG 检索 TRM)                              │
│      └──────────────────┴→ 回到 [编译]                         │
└─────────────────────────────────────────────────────────────────┘
```

> **LangGraph 决定「下一步做什么」;Agent SDK 只在「改代码」那一步被调用一次。**

| 框架 | 出现在 | 管什么 |
| --- | --- | --- |
| LangGraph | 只有 `graph.py` | 控制流、终止条件 |
| Agent SDK | 只有 `fixer.py` | 「根据报错改代码」这一个决策 |

### 从工作流到 agent

重写成 LangGraph 后一度走向另一个极端：`judge.py` 的 9 个失败出口**全汇流到
「修复」一条路**——不管串口全空、崩溃还是数值异常，反应永远是「改代码重来」。
那是 workflow，不是 agent。

加了**诊断决策节点**后，失败有七条出路，由模型自己选：

| 动作 | 什么时候用 |
| --- | --- |
| 改代码 | 原因明确（编译错、backtrace 清楚指向某行） |
| 再采数据 | 信息不足（疑似复位环但只看到片段） |
| **查文档** | 涉及寄存器/API 用法 → 触发 RAG 检索 TRM |
| 重烧一次 | 怀疑上次烧录没生效 |
| **查板子** | 不确定板上跑的是不是刚烧的那份 → 申请取证 |
| **问人** | **判断不了**：缺一个只有人知道的信息（这块板接了什么、某常量的物理含义） |
| 升级给人 | **判断完了**：结论是这不是代码能修的 |

> 最后两个是**两件事**，所以是两个动作。合并成一个的后果实测见过：
> 模型没有「我不知道」这条正规出路时，会把不知道**包装成**一个硬件结论 ——
> 有一次它声称 `board_identity` 显示了某个结果，而那个工具一次都没被调用。

**但它只做决策，不执行**——执行由对应节点完成。所以：

| | 谁说了算 |
| --- | --- |
| 下一步做什么 | **模型**（七选一）← agent 的自主性 |
| 动作空间有哪些 | 代码（它编不出新动作） |
| 什么时候必须停 | **代码**（轮次上限在进诊断【之前】检查） |

> **自主性在诊断策略层，确定性在安全边界层。**

### 为什么重写

旧架构是 `while True` + 模型自己输出 `AGENT_DONE: PASS` 才停。三个问题:

1. **终止条件交给了模型** —— `test_spec` 的"连续 3 轮不过就停"是确定性规则,
   却靠模型自觉。它忘了吐标记就失控。
2. **判定不确定** —— 模型读 `test_spec` 自己判,同样的串口输出可能判出不同结果。
3. **评测拿不到数据** —— 每轮发生了什么埋在对话文本里,只能抠字符串。

新架构把这三样都变成代码:终止写死在条件边 + `recursion_limit` 兜底;
判定是纯函数(`judge.py`,可单测);每轮结构化记录进 State 的累积字段。

### 护栏:从「拦截」变成「不授予」

旧架构给模型 `Bash` + 全部 MCP 工具,靠 hooks 逐个拦(黑名单,写法一变就漏:
`cd /tmp && arduino-cli`、绝对路径、`;` 拼接都能绕过)。

新架构**硬件操作由节点直接做,模型碰不到**:

```python
# fixer.py —— 修复节点的全部能力
tools=["Read", "Edit", "Glob", "Grep"]     # 没有 Bash、没有 MCP 工具
```

于是 `guard_bash` / `guard_mcp_tool` 两道护栏**不再需要**——你无法绕过一个
你没有的能力。`mcp_tools.py` 里连 `erase_flash` 都不封装,节点里物理不可达。

---

## 文件结构

```
run.py         入口：建 MCP 连接 → 跑图 → 落 runs/<id>.json
graph.py       ★ LangGraph 状态机（11 节点 + 条件边 + 终止条件）
diagnose.py    ★ 诊断决策节点（agent 自主性所在：七个动作里选一个）
docs_rag.py    ESP32-S3 TRM/datasheet 检索（「查文档」动作的后端）
backtrace.py   ★ backtrace 十六进制地址 → 源码文件:行号
recover_board.py  板子跑飞时的自动恢复
judge.py       ★ test_spec.md 判定规则的纯代码实现
mcp_tools.py   embedded-mcp 封装（把 MCP 协议隔离在这一层）
fixer.py       ★ 唯一调模型处，能力削到 Read/Edit
config.py      配置（板型 / 预算 / 模型 / 路径）
test_spec.md   判定规则（人读版；judge.py 是它的代码实现，改一处要同步另一处）
sketch/
  sketch.ino          被测固件
  sketch.ino.golden   正确版备份（注入 bug 后用于还原对照）
runs/          每次运行的结构化记录（评测数据源，已 gitignore）
eval/
  corpus.py         bug 注入语料（31 个有效 + 9 个已停用）
  run_eval.py       跑批：还原 → 注入 → 重置预算 → 跑闭环 → 记录 → 还原
  report.py         结果 → 数字表（支持 --compare / --md）
  results/          评测结果（已 gitignore）
tools/
  build_dashboard.py  读 runs/*.json → 内联进模板 → dashboard.html
  dashboard_template.html  单页看板（无依赖，产物已 gitignore）
tests/
  test_judge.py     判定逻辑 20 项
  test_graph.py     状态机结构 79 项
  test_backtrace.py backtrace 解析 13 项
  test_mcp_contract.py 跨仓库契约 13 项
  test_rag.py       检索层 16 项
  test_coredump.py  崩溃现场取证 16 项
  test_graph_e2e.py 端到端（假硬件+假模型）29 项
docs/          历史存档
docs_cache/    RAG 索引缓存（已 gitignore）
```

### 状态机

**9 个节点**:`状态 / 编译 / 烧录 / 读串口 / 诊断 / 查文档 / 再采数据 / 修复 / 结束`

```
START → 状态 → 编译 ──成功──→ 烧录 ──成功──→ 读串口 ──PASS──→ 结束
                 │              │               │
                 │失败          │连接类失败      │可自动修复
                 └──────────────┴───────────────┴──→ 【诊断】★ 模型在这里选路
                                                          │
           ┌────────┬────────┬────────┼────────┬────────┬────────┐
         改代码    再采数据   查文档   重烧一次   查板子    问人   升级给人
           ↓         ↓        ↓        ↓        ↓        ↓        ↓
         修复→编译  读串口    修复     烧录      取证     等人     结束
                                                  ↓        ↓
                                                 诊断   （人答了）
                                                        → 读串口
```

**★ 诊断节点是 agent 自主性的唯一落点。** 失败不再只有"改代码"一条路——
真实调试里，看到板子反复重启，工程师第一反应是先看清完整启动日志，
而不是立刻动代码。

**三道代码强制的终止条件**（模型一个都绕不过）：

| 预算 | 上限 | 数什么 |
| --- | --- | --- |
| `MAX_FIX_ROUNDS` | 3 | 改代码的轮次 |
| `MAX_FLASH_RETRY` | 2 | 连接类烧录**失败**次数（= 3 次尝试） |
| `MAX_DECISIONS` | 8 | 诊断决策**总**次数，不管选哪个动作 |

第三道是端到端测试抓出来的：前两道只数「改代码」和「烧录失败」，
而「重烧一次」在烧录**成功**时既不增加修复轮次也不增加失败次数——
一个总选「重烧一次」的模型可以无限空转，只能靠 `recursion_limit` 兜底。
看门狗是最后一道防线，不该拿它当终止条件（而且它只会报「递归超限」，
完全看不出发生了什么）。

**烧录失败分三岔**(第三轮评测改出来的):

| 情况 | 去向 | 为什么 |
| --- | --- | --- |
| 成功 | 读串口 | — |
| 被拒绝(预算耗尽/串口被占/需人工进下载模式) | 问人 | 重试没有意义 |
| 连接类失败(esptool 连不上) | **诊断** | 瞬态，重试前先 `nudge()` 把板子拽回可连状态 |

重试上限 `MAX_FLASH_RETRY=2` 由代码强制，模型绕不过。
原来这里是一刀切"烧录失败→问人"，导致两个**代码已经改对**的 case
被板子抖动判成失败——指标测到的不是 agent 的判断力。

**State 两类字段**:

```python
class S(TypedDict, total=False):
    compile_result: dict                       # 快照型：后写覆盖
    verdict: str
    fix_round: int
    rounds: Annotated[list, operator.add]      # 累积型：跨轮追加 ← 评测数据源
```

### 判定规则

`judge.py` 实现 `test_spec.md` 的 PASS 四条件,三种结果:

| 结果 | 含义 | 去向 |
| --- | --- | --- |
| `PASS` | 四条件全满足 | 结束 |
| `AUTO_FIX` | 可自动修复(编译错/崩溃/缺关键字/数值异常) | 修复节点(带 `fix_hint`) |
| `ASK_HUMAN` | 必须问人(烧录被拒绝/读串口失败/轮次超限/烧录重试到顶) | 结束 |
| `INFRA_ERROR` | **跑测试这套东西自己坏了**(鉴权过期/配额耗尽/连不上模型) | 结束，且评测统计时整体剔除 |

`fix_hint` 由判定层生成——修复节点拿到的是**已定位的问题 + 相关上下文**,
而不是"你自己看看哪出错了"。判定层懂 `test_spec`,修复层只管改代码。

---

## 被测固件

`sketch/sketch.ino`:片上温度传感器 + 滑动窗口统计(`WINDOW=8`),**不接任何外设**。

**输出契约**(`test_spec.md` 依赖,改动要同步):

```
BOOT_OK                                   启动完成，恰好一次
STATS n=<N> avg=<F> min=<F> max=<F>       每秒一次的窗口统计
```

为什么这样设计:

- **有真实计算逻辑** → 有地方注入空指针/越界/栈溢出(占位固件注入不了运行时崩溃)
- **输出可判定数值** → `test_spec` 的数值范围判定能真正生效
- **不接外设** → 读数稳定可复现。接传感器会引入环境噪声,同一 bug 跑两次结果不同,
  评测数字就不可信;而核心卖点(崩溃 → backtrace → 定位源码)根本不需要外设

---

## Backtrace 解析（诊断的关键一环）

固件崩溃时串口吐出的是一串十六进制地址：

```
Guru Meditation Error: Core 1 panic'ed (StoreProhibited)
Backtrace: 0x420015a3:0x3fceb2f0 0x42001621:0x3fceb310 ...
```

**对模型来说这是无意义的。** 多数人做到「把串口日志喂给模型」就停了，
而模型看着这串地址只能瞎猜。

`backtrace.py` 用 `addr2line` + 编译产物的 `.elf` 解析后：

```
Backtrace（已解析为源码位置）:
  ★ #0  stats() at sketch.ino:47
  ★ #1  loop() at sketch.ino:72
    #2  panic_print_registers at panic_arch.c:38
★ 标记的是你的代码，优先看这几帧。
```

> **诊断准确率差两个量级**——模型从"猜哪里崩了"变成"知道崩在第 47 行"。

自动发现工具链（Xtensa / RISC-V 都覆盖）、自动定位 `.elf`、
标出属于用户代码的帧。解析失败返回可读原因而非抛异常——它是诊断辅助，
不该让闭环崩掉。

---

## 板子自动恢复

```bash
.venv/bin/python recover_board.py --check    # 看状态
.venv/bin/python recover_board.py            # 救板子
```

**为什么需要**：ESP32-S3 的 USB CDC 由**固件自己实现**。固件 panic 反复重启时，
CDC 不断枚举/断开，`/dev/cu.*` 时有时无，esptool 报 `Device not configured`。
批量评测注入崩溃类 bug 时，**这是必然而非意外**。

**策略不是"等它稳定"，而是高频重试抓瞬间窗口**——CDC 每次重新枚举都有
几百毫秒可用。关键是先用 `esptool --before default-reset` 把板子从崩溃循环里
按出来，arduino-cli 才接得上。

已接进 `eval/run_eval.py`：每个 case 跑完检查串口，没了就自动恢复。

---

## 文档检索（RAG）

`docs_rag.py` 是「查文档」动作的后端，检索 ESP32-S3 技术手册。

**为什么需要 RAG 而不是直接读**——判据只有一条：文档塞不塞得进上下文窗口。

| 文档 | 规模 | 能塞进 200K 窗口？ |
| --- | --- | --- |
| datasheet | 87 页 ≈ 42K tokens | 能 → **不需要 RAG** |
| **TRM** | **1531 页 ≈ 578K tokens** | **2.9 倍窗口 → 需要** |

agent 问「这个寄存器怎么配」，答案在 TRM 里。

**三个坑（练习阶段撞出来的，这里都规避了）**：

1. 关键词检索会被**目录页**骗（目录里标题词频极高）→ 用向量检索
2. 每 500 字硬切会把表格切碎 → 按章节号做**结构感知分块**
3. ★ **目录页是万恶之源**：骗过关键词、向量甩不掉、分块时被切成几百个碎块
   还产生 NaN——同一个东西在三个环节各坑一次
   → **在最上游整段剔除**，一次清理三个问题全消失

实测：剔除 974 行目录，2154 个块。

### 第四个坑（检索评测撞出来的）：PDF 把空格吃掉了

建完索引不能算完，得量化检索质量。`eval/run_rag_eval.py` 用 18 条
真实调试问题测 Hit@k——**判据是客观的**：命中块里必须出现该问题的
事实串（寄存器名这类唯一且不会同义改写的东西），不让模型当裁判。

第一版跑出来 `gpio-interrupt` 一条 top-5 全军覆没，但真值块明明在库里：

```
GPIO_PINn_INT_TYPE Interrupttypeselection. 0: GPIOinterruptdisabled
                   ^^^^^^^^^^^^^^^^^^^^^^      ^^^^^^^^^^^^^^^^^^^
```

**PDF 抽取丢空格**，分词器把 `Interrupttypeselection` 当成一个没见过的词，
query 里的 "interrupt type" 就对不上。量化下来：**TRM 里 23% 的块有这毛病**。

修法：**混合检索**（语义 × 0.8 + 关键词子串命中率 × 0.2）。
关键词用**子串**匹配，粘连对它完全无害——`interrupt` 就是
`Interrupttypeselection` 的子串；而寄存器名带下划线，本来就不会被粘连破坏。

### 权重是怎么定的 —— 以及我怎么发现第一版过拟合了

第一版在 18 条调参集上扫 0.0→1.0，挑了 Hit@1 最高的 `0.2`，报了 78%→94%。
**但在同一套题上调参、又在同一套题上报成绩，是教科书级的过拟合。**

于是补了一套 **held-out（15 条，主题与调参集零重叠**：UART 分频 / GDMA /
AES / eFuse / ULP / 触摸 / SAR ADC / DAC / PCNT / SYSTIMER / I2S /
LCD_CAM / 电源域 / 时钟毛刺 / RTC_CNTL**）。一验就露馅：

| | 纯向量 | 混合 0.2 | 混合 0.3 |
| --- | --- | --- | --- |
| 调参集 (18) | 14/18 | **17/18** | 16/18 |
| held-out (15) | 13/15 | **13/15** ← 零提升 | **14/15** |

> **混合检索在调参集上 +3 个 case，在 held-out 上 +0。**
> 0.2 这个值连同它带来的提升，很大一部分是调参集特有的。

按 33 条（18 + 15）合并重选，`0.25` 最优，且 0.20~0.35 之间都在 30~31，
仍是一段平台不是刀尖：

| 指标 | 纯向量 | **混合 0.25** |
| --- | --- | --- |
| Hit@1（合并 33 条） | 82% (27/33) | **94%** (31/33) |
| 调参集 / held-out 差距 | — | 94% vs 93%，**1pt** |

**改完之后两套集几乎一致**（第一版差 8pt）。对外报的是合并集的数字。

```bash
.venv/bin/python eval/run_rag_eval.py        # 调参集
.venv/bin/python eval/run_rag_holdout.py     # held-out + 与调参集对比
```

```bash
.venv/bin/python docs_rag.py --build          # 建索引（首次，几分钟）
.venv/bin/python docs_rag.py "GPIO output enable register"
.venv/bin/python eval/run_rag_eval.py         # 检索质量评测（秒级，不要板子）
```

---

## 评测

`eval/` 下是 bug 注入评测——**这是这个项目和「用 Claude Code 调板子」的
唯一实质差别**：没有数字，它就只是个复杂点的调试脚本。

**起飞前检查**：`run_eval.py` 会先做一次最小模型调用确认鉴权。
调不通就直接退出——2026-09-15 有一轮因为 OAuth 中途过期，
15 个 case 空转一小时、白烧板子，产出的全是「agent 没修好」这种假数据。
几秒的检查换一小时不白烧。中途连续 2 个 `INFRA_ERROR` 也会熔断。

```bash
.venv/bin/python eval/run_eval.py              # 跑全部
.venv/bin/python eval/run_eval.py --dry        # 只验证注入，不碰硬件
.venv/bin/python eval/report.py --compare      # 对比最近两次
.venv/bin/python eval/report.py --history      # 所有轮次一张表
```

**31 个有效 case**（另有 9 个评测发现无效已停用），三类（编译 11 / 运行时 12 / 行为 8）：

> 数字以 `.venv/bin/python eval/corpus.py` 的输出为准 —— README 里写死的
> case 数历史上错过三次（15 / 34 / 13 都出现过），别照抄这行。

其中 21 个是 2026-09-20 扩充的**变体**——同一根因换不同表层写法：

| 变体组 | 数量 | 例子 |
| --- | --- | --- |
| 空指针 | 4 | `nullptr` 字面 / `NULL` 宏强转 / 读而非写 / **先赋有效值再置空** |
| 数组越界 | 3 | 去掉取模 / **取模基数翻倍** / 循环上界用 WINDOW |
| 除零 | 2 | 表达式恒为 0 / **保护条件 `>` 写成 `>=`** |
| 编译错误 | 6 | 分号 / 括号 / 类型 / 拼错函数名 / 改 const / 缺右大括号 |
| 输出契约 | 6 | 标记拼错 / 字段名错 / **min-max 互换** / 除数错 / 计数不涨 / 读数写死 |

**为什么要变体而不只是加类型**：原来每类只有一个写法，
分不出 agent 是**真理解了这类缺陷**还是**记住了这一个写法**。
如果它在一组里对一半错一半，说明抓的是表层模式不是根因——
这个信息，单个 case 的语料永远给不出来。

加粗的那几个是刻意设计的「更隐蔽版」：取模基数翻倍比完全去掉取模难发现，
`>` 写成 `>=` 比删掉整段保护难发现。

**两道语料自检**（挡住「注入无效」那类错误，就是 r03/b01/b04 被证伪的形状）：
1. 注入点必须在 golden 里**唯一匹配** —— 匹配 0 次或多次直接报错，不静默跳过
2. `--dry` 校验**编译行为符合类别**：编译类必须编不过，运行时/行为类必须编得过

实测 34/34 通过。

原四类：
编译 5 / 运行时 5 / 行为 3。（硬件类 2 个已证伪停用，见下）

### 四轮对照

```bash
.venv/bin/python eval/report.py --history
```

| 轮次 | case | 行为正确率 | 自动修复成功率 | 误修复率 | 升级准确率 |
| --- | --- | --- | --- | --- | --- |
| R1 基线 workflow | 18 | 78% | 75% | 25% | 100% |
| R2 agent 架构 | 15 | 87% | 85% | 15% | 100% |
| R3 +backtrace | 15 | 80% | 77% | 23% | 100% |
| **R4 最终** | 15 | **87%** | **100%** | **0%** | 不可测 ⚠️ |
| **R4（13 个有效用例）** | 13 | **100%** | **100%** | **0%** | 不可测 ⚠️ |

R4 按类别：`compile 5/5` · **`runtime 5/5`**（前三轮最好 3/5）· `behavior 3/3`，
平均 **1.0 轮**修好。

**每一次架构改动都是评测驱动的，而且改完指标动了**：

| 改动 | 动因 | 效果 |
| --- | --- | --- |
| 判定层「归因不明」交给诊断 | R1 `r01` 被误判成硬件故障 | R2 +9pt |
| 补「窗口极差」判据 | R1 `r05` 越界读被 `[0,85]` 放过 | R2 抓住了 |
| 诊断层从盲判改可取证 | R3 归因：判据不在它能看到的数据里 | R4 `r01` 首次 PASS |
| 烧录失败三岔路 | R3 两个**已改对**的 case 被板子抖动判死 | R4 `r06` 走「重烧一次」PASS |

### ⚠️ 升级准确率现在不可测（诚实说明）

前三轮那个 100% 由 `h01`/`h02` 两个用例支撑：注入「传感器恒 0 / NaN」，
agent 0 轮修复直接升级给人。

**但这两个用例是靠改源码模拟硬件故障的**
（`return temperatureRead()` → `return 0.0f`）。
R4 把诊断层改成能读源码之后，模型说：

> 「readSample() 直接 return 0.0f 硬编码常量，未调用任何温度传感器 API，
> 属于返回值被写死的代码缺陷，**不是硬件问题**」

**它说得对，错的是用例。** 用被测系统的盲点构造用例，
测出来的是盲点不是能力。两个用例已按证据停用。

所以升级准确率不是"掉到 0%"，是**分母变成 0、不可测**。
要补回来必须注入源码里看不出来的真环境故障（拔线、断电、端口被占），
需要物理操作 —— **这是已知缺口，不是已解决问题**。

---

### 决策质量评测（`eval/decision_eval.py`）

最终结果（修好了没有）看不出**过程**：绕三圈才修好和一次就对，在「自动修复成功率」
里长得一模一样。而诊断节点是这个项目里唯一让模型自主决策的地方。

```bash
.venv/bin/python eval/decision_eval.py                      # 默认 eval-*.json
.venv/bin/python eval/decision_eval.py --glob 'cmp-haiku-*.json'
```

判据不设唯一答案，用两个集合：**可接受**（落进去就算合理）和**明显误选**
（对该现象是浪费或有害），其余落中间地带。按「判定层给出的现象」分类，不按 case id。

**2026-10-25 补了两个盲区** —— 它们是被模型路由对照实验撞出来的：

| 盲区 | 后果 | 修法 |
| --- | --- | --- |
| `ALL_ACTIONS` 停在 5 个，`diagnose.ACTIONS` 已有 7 个 | 「查板子」「问人」被静默丢弃；haiku 组 36 个决策里 6 个（17%）完全不可见 | 补齐到 7；表外动作改为计数并报警；加防漂移契约测试 |
| 指标全是 per-decision | 「再采数据 ×6」和「×1」同分 | 新增每 run 决策数、原地打转 |

修完之后，原来分不开的两组终于分得开：

| 指标 | base（sonnet） | haiku |
| --- | --- | --- |
| 决策合理率 | 100% | 100% ← **旧指标，看不出退化** |
| 决策数 / run | 1.42 | 1.89（最多 6） |
| 原地打转 | 1 处 | 4 处 |
| 动作空间利用 | 4/7 | 5/7 |

> 讽刺的地方：`decision_eval.py` 这个文件存在的理由就是「抓绕路」，
> 而它第一次遇到真实的绕路时，两组都报了 100%。

---

## 测试

```bash
# 全套（无硬件、无网络、无模型，秒级）
.venv/bin/python tests/run_all.py

# 需要板子 / 鉴权的那一层，单独跑
.venv/bin/python tests/run_all.py --live

# 单个文件
.venv/bin/python tests/test_backtrace.py       # 14 条
.venv/bin/python tests/test_bootinfo.py        # 14 条
.venv/bin/python tests/test_coredump.py        # 14 条
.venv/bin/python tests/test_corpus_contract.py # 85 条，语料冻结 39 道、p01 外设题、run_eval 过滤/路径/前缀
.venv/bin/python tests/test_cost.py            # 249 条，成本埋点：cost.py 提取/汇总、七个调用点上报、坏 rm 不影响主流程、去锁必红的多线程压测
.venv/bin/python tests/test_deglue.py          # 5 条
.venv/bin/python tests/test_eval_report.py     # 24 条
.venv/bin/python tests/test_graph.py           # 126 条
.venv/bin/python tests/test_graph_e2e.py       # 30 条
.venv/bin/python tests/test_graph_paths.py     # 41 条
.venv/bin/python tests/test_judge.py           # 38 条
.venv/bin/python tests/test_lookup_route.py    # 88 条，RULES 新旧口径、动作表防漂移、per-run 指标、--glob、采集时长
.venv/bin/python tests/test_mcp_contract.py    # 21 条
.venv/bin/python tests/test_memory.py          # 28 条
.venv/bin/python tests/test_model_routing.py   # 96 条，per-site 模型路由 7×7、site 字面量、环境变量、model_map
.venv/bin/python tests/test_multi_query_contract.py # 68 条
.venv/bin/python tests/test_nodes.py           # 144 条
.venv/bin/python tests/test_prompt_plumbing.py # 27 条
.venv/bin/python tests/test_rag.py             # 17 条
.venv/bin/python tests/test_route_contract.py  # 68 条，路由返回值 ∈ 边映射键、预算内问人端到端、崩溃落盘、stderr_tail
.venv/bin/python tests/test_snippet_contract.py # 56 条
.venv/bin/python tests/test_soak_judge.py      # 44 条
.venv/bin/python tests/test_soak_loop.py       # 71 条
.venv/bin/python tests/test_soak_report.py     # 34 条
.venv/bin/python tests/test_soak_shape.py      # 23 条
.venv/bin/python tests/test_soak_spec.py       # 38 条
.venv/bin/python tests/test_starved_criteria.py # 31 条，starved-logger 判据、raw_max 判别
.venv/bin/python tests/test_state_contract.py  # 9 条
.venv/bin/python tests/test_target.py          # 16 条
.venv/bin/python tests/test_target_criteria.py # 10 条
.venv/bin/python tests/test_target_switch.py   # 53 条
```

共 **1582 条 / 31 个文件**，全部秒级（条数每次提交都在变，以
`tests/run_all.py` 的输出为准）。真机评测要十几分钟，不可能每次改动都跑，
所以核心资产需要秒级测试兜底：

| 测什么 | 为什么值得测 |
| --- | --- |
| 判定确定性 | 判定层是纯代码，同样输入必须同样结论——这是评测可复现的前提 |
| 失败有多条出路 | 「从工作流到 agent」这一刀的本质，回归了就白改了 |
| backtrace 解析 | 不需要真崩溃就能测，用固定的 panic 文本当夹具 |
| 跨仓库契约 | 本仓库对 embedded-mcp 的假设（工具名、schema、授权边界）写死成断言 |
| 烧录失败的三岔路 | 最容易被硬件抖动污染的一条路，必须守住 |
| 诊断层的能力边界 | 「没给 Edit / 没给 Bash」写成断言，改坏了会立刻红 |
| 基础设施失败识别 | 四道：SDK 异常 / 结构化字段 / 特征串 / **存活探针** |
| 检索层 | 目录行识别、关键词子串打分（克 PDF 粘连词） |
| **端到端路由** | 真的跑 LangGraph，只把 MCP 和模型换成脚本化的假出口 |
| **状态契约** | AST 扫 graph.py：写进 State 但没在 `S` 里声明的键，langgraph 会**静默丢弃** |
| **档案可切换** | 同一组用例在两个档案下跑，结果必须**不同**（相同就说明写死了） |
| **prompt 管道** | 哨兵扫：每个入参给一个独特字串，看它到不到得了模型眼前 |
| **soak 的判据与报告** | 任务单加载时校验、四种返回形状、局限那一节不能省 |

---

## ⚠️ 「查文档」路径在真实闭环里一次都没被走过

`docs_rag.py`（776 行，全项目最大的模块）、`n_lookup_docs` 节点、`after_lookup`
的 ReAct 回边、`MAX_DOC_LOOKUPS` 上限 —— 这些都有单元测试（`test_lookup_route.py`
51 条、`test_rag.py` 17 条，全绿），但那是**打桩**的。

实测（2026-10-25）：

```
runs/ 里出现过「查文档」决策的记录：     0 / 97
runs/ 里 p01-adc-atten-0db 的记录：      0
cost 段里 docs_rag.translate_query：     从未上报
```

也就是说：**检索做了大半个项目，却从来没有在一次真实修复里被调用过。**
`decision_eval` 的动作空间利用率一直显示「查文档 ← 从未被选择」，
这不是指标坏了，是事实。

**为什么走不到**：selftest 档案里的 30 道题，答案全在源码里 ——
模型读一遍代码就能改，没有任何理由去翻手册。唯一一道「答案只在 TRM /
datasheet 里、源码里没有对照答案」的题是 `p01-adc-atten-0db`，
而它需要先把 ADC 引脚按分压接好（见 corpus.py 里该 case 的台面前提）。

**所以这条路径的真实表现目前是未知数**，包括：模型会不会主动选它、
`translate_query` 在真实链路上的成本占比、ReAct 回边会不会打转。
接线 → 跑 G0 闸门 → 跑 p01，是让这块从「写完了」变成「验过了」的唯一路径。

---

## ⚠️ backtrace 解析在当前硬件配置下从未被触发

`backtrace.py`（138 行 + 13 项单测全过）把 `Backtrace: 0x420015a3:...`
解析成 `sketch.ino:47`。**但硬件在环评测证明它在这块板子上拿不到输入。**

15 个 case 跑下来，**真实 panic 数 = 0**：

| case | 串口 | 现象 |
| --- | --- | --- |
| `r02` 越界写 / `r06` 野指针 | **None** | 端口直接消失 |
| `r04` 栈溢出 | 1 行 | 只吐了半行 |
| `r01` 空指针 / `r05` 越界读 | 12 行 | 根本没崩（数据被写坏而已） |

原因就写在 `config.py` 的注释里：ESP32-S3 用**原生 USB**，
`CDCOnBoot=cdc`，**CDC 由固件实现**。固件一 panic，CDC 栈跟着死；
而 panic 消息是崩溃**之后**才打印的 —— 它永远到不了主机。

单元测试全过，是因为夹具用的是**手写的 panic 文本**。夹具格式没错，
错的是「这块板子会产出这段文本」这个假设，**而这个假设不在任何断言里**。

### ✅ 2026-09-20 更新：有解了，而且不用接线

Arduino-ESP32 核心**默认就编译进了 core dump**
（`esp32s3-libs/3.3.11/sdkconfig` 里 `CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH=y`）。

> **core dump 写的是 flash 分区，不是串口。**
> panic handler 把寄存器 + 所有任务栈以 ELF 格式写进 flash；
> 重启之后 CDC 重新枚举，再用 `esp-coredump` 读回来。
> **串口日志丢了无所谓，现场在 flash 里。**

唯一的前提是分区表里要有 `coredump` 分区。`coredump.py` 已接进
`judge_serial` 的崩溃分支：**串口拿不到 backtrace 时自动改从 flash 取证**。

所以 backtrace 这条路不是走不通，是**输入来源要从串口换成 flash**。

---

## 硬件在环评测（不调模型）

鉴权挂掉时闭环跑不了，但闭环的**确定性半边**照样能测：

```bash
.venv/bin/python eval/run_hw_eval.py
```

编译 → 烧录 → 读串口 → 判定，一个模型都不用。
测的是**判定层准不准** —— 判定层是整个评测体系的量具，
量具不准，上面所有 agent 指标都不可信。

| 指标 | 结果（15 case，真板子） |
| --- | --- |
| **判定层准确率** | **12/12 = 100%** |
| 真实 panic 数 | 0（见上节） |
| `nudge()` 恢复成功率 | 1/3 |

⚠️ **不能替代** `run_eval.py` 的 agent 指标（自动修复成功率、升级准确率）——
那两个必须有模型才能测。

---

## 长时监视（soak）

```bash
# 先试水：2 个窗口、不烧录，看判据在真实输出下成不成立（约 2 分钟）
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml --calibrate

# 短跑一次看报告合不合理
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml --minutes 10

# 正式跑
.venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml
```

现成的两份任务单：

| 任务单 | 形态 | 查的是 |
| --- | --- | --- |
| `starved-tasks.yaml` | 常驻模式，串口连续 | 四任务的长期稳定性：堆不泄漏、没有任务悄悄停掉 |
| `starved-logger.yaml` | 采一轮睡 10s，串口**间歇** | 睡醒循环本身不退化（⚠️ 周期阈值未实测，**先 `--calibrate`**） |

> **`--calibrate` 不是可选步骤。** 它用真实输出验证判据成不成立，
> 而判据里最容易写错的两个数（`period` / `max_gap`）只能靠测量。
> 阈值宽了只漏「变慢一倍」，窄了在没测过的节奏上**必然误报** ——
> 一小时白跑比漏报更糟。

### 它解决的问题

闭环那张图每条路径最终都指向「改代码」。但这套工具真正发现 bug 的方式
几乎全是**观察**，不是修改 —— 板子从 USB 消失、实测 1404mV、
`task stalled` 每轮都报、读回镜像逐字节比对。

而且有个不对称：**改错代码的代价是改坏你的工程；报错测试报告的代价
只是你读完不同意。** 同样的可靠性水平下，当测试工具的价值/风险比高得多。

soak 瞄准的是**人不会去盯的那类失败**：跑一小时才出现的泄漏、
某个任务悄悄不再输出、缓慢漂移。

### 意图文件

`soak_specs/*.yaml` 是一份**测试任务单**，每次测之前改它。
所有「跑之前就能算出来必然不成立」的东西，**加载时就报错**，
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

深睡型任务单（`starved-logger.yaml`）多一条关键设置：

```yaml
fatal:
  reset:
    ignore_codes: ["DEEPSLEEP_RESET"]   # 每次唤醒都产生一次 rst:0x5
```

复位环判据按 **ROM 复位码分类**（`bootinfo.all_resets`），
`DEEPSLEEP_RESET` 本就归 `normal` 不进计数 —— 任务单里显式再写一遍，
是让读的人看得见这个决定，而不是靠去读 `bootinfo.py` 才知道。

每条规则强制写 `sample` 和 `why`：`sample` 让「匹配得上吗」在加载时可验，
`why` 逼作者写下理由，于是意图文件本身就是文档，报告里直接引用。

### 采样不是全程录制

三重损耗，都已核实：

- `read_serial` 的 `duration` 被 schema 和服务端**双重夹在 120 秒**
- 端口**每次调用开/关** → 窗口之间有空隙（实测 ≈0s，可忽略）
- 返回 `tail(text, 4000)`：**保留尾部丢头部**、按字符切、首行是残行

**每窗口只有四项是全量可信的**（服务端在截断前算）：
`行数` / `输出为空` / `崩溃关键字命中` / `复位标记出现次数`。
判据优先建在这四项上，正文只当补充证据，且结论要标注口径。

实测密度：60s 窗口 ≈ 1767 B，离 4000 上限还有一倍余量 ——
这就是 `window_s` 取 60 而不是 120 的理由。

### 三态而非二态

每条正文类判据在每个窗口的结果是**命中 / 未命中 / 不可判**。
「命中」永远可信（存在性单调，截断只会让你看漏）；
「未命中」在截断窗口里不可信。**把不可判当成未命中，
就会把「我这次没看清」报成「它停了」。**

报告里每条规则都写出「可判窗口 / 总窗口」。超过一半不可判的规则，
结论是**「未能判定」而不是「通过」**。

### 报告

`runs/soak-<id>.md`（人看）+ `runs/soak-<id>.json`（证据，可回溯重判）。

**一份只说「没问题」的报告和没有报告是一样的**，所以有几条结构性保证
（`tests/test_soak_report.py` 钉着）：

- 每条声明的判据都要出现在报告里 —— 没出现 = 这次没查
- 「通过」必须带**余量**数字，否则不知道离出事还有多远
- 「未能判定」不许混进「通过」
- 最后一节交代**本次观察的局限**，不能省

### 四条不变量

「为什么不塞进 `graph.py`」的可执行版本（`tests/test_soak_loop.py` 钉着）：

1. 窗口循环里**只调 `read_serial`**（烧录恰好一次，且在所有读串口之前）
2. 全程**不调 `diagnose` / `fixer`** —— soak 不改代码
3. 循环开始后**不调 `nudge` / `recover`** —— 它们会复位板子，
   一小时的观察对象当场归零
4. **破坏性取证只发生在停下之后**

---

## 可观测性：闭环看板

每次运行都往 `runs/<run_id>.json` 落一份结构化记录——逐轮判定、决策理由、
实际改动、三维成本，全在里面。问题是**一份能读，九十八份读不动**。

这不是假设。2026-11-22 为了回答「agent 在真实板子上效果怎么样」，
临时手写了三段一次性 Python 去解析 `runs/*.json`：统计 outcome 分布、
按 run_id 前缀分组对照、挖两次 bringup 的决策链。写完就扔，下次再问还得重写。

```bash
python3 tools/build_dashboard.py && open dashboard.html
```

读 `runs/*.json` → 剥掉大块 → 内联进模板 → 产出自包含单页。
**零新依赖、零改动现有代码，只读不写。**

### 页面构成

```
┌─ 覆盖率横幅（常驻，不随筛选变） ───────────────────────────────────────┐
│ 98 次闭环运行 │ 成本数据覆盖 44/98 │ 3 份 soak 异构 schema 已排除      │
└────────────────────────────────────────────────────────────────────────┘
┌─ 筛选：家族 / 结果 / 有无成本（一行，作用于所有标签页） ───────────────┐
└────────────────────────────────────────────────────────────────────────┘

  [动作追踪]                [成本收益]                [运行流程]
  ──────────                ──────────                ──────────
  运行列表                  KPI 行                    状态机框图
    │ 点一行                按家族：成本 × PASS 率      │ 高亮当前节点
    ↓                       19 对模型路由对照           │ 标访问次数
  逐轮展开                  按阶段 / 埋点 / 模型        │ 当前转移加粗
   ├ 判定 verdict + checks  token 构成                  ↓
   ├ 实际改了哪几行         记账质量位                卡片栈（倒序）
   ├ 查文档命中源 + 相关度                             ├ 最新在顶、高亮
   └ 模型选了什么 + 为什么                             └ 历史下沉、调暗
```

「运行流程」那一页是逐步回放：框图上高亮当前节点，右侧卡片栈新的插最上面、
历史往下沉并逐级调暗。

```
         状态机框图                 逐步记录（新 → 旧）
   ┌────────────────────────┐      ┌──────────────────────────────┐
   │  修复      状态        │      │7 诊断              ← 高亮    │
   │   │        │           │      │  选择：重烧一次              │
   │  查文档    编译 ×2     │      │  「端口 busy + USB 无枚举，  │
   │   │        │           │      │   符合原生 CDC 板反复枚举    │
   │ ▸诊断×2◂──烧录 ×1      │      │   的已知模式，连接类故障」   │
   │                        │ 当前 ├──────────────────────────────┤
   │  取证      读串口      │      │6 烧录  auto_fix     ← 调暗   │
   │  再采数据  结束        │      │  烧录失败（连接类，可重试）  │
   └────────────────────────┘      └──────────────────────────────┘
```

### 四个设计决定

**① 拓扑从 `graph.py` 的 AST 解析，不手抄。**
11 节点 / 31 条边都是读源码得来的。手抄的图以后往 `build()` 里加节点不会跟着变，
而**一张看起来对的错图比没有图更糟**——它不会报错。
（写这个解析器时正好撞出两处已经漂了的文档，见本节末尾。）

**② 路径是记下来的，不是反推的。**
`rounds` / `decisions` 记的是「发生了什么结果」，不是「走了哪条路」。
从前者反推必然带猜的成分：`读串口` 和 `再采数据` 在 `build()` 里是**同一个函数**
`n_read_serial`，结果里留不下区别；取证 / 等人 / 查文档的回边也没有痕迹。
所以给 `S` 加了累积字段 `trace`，在注册处统一包一层：

```python
# graph.py
trace: Annotated[list, operator.add]        # 每进一个节点追加一条

def _traced(name, fn):                       # 包在 build() 的注册处
    async def wrapper(s):                    # 11 个节点体一行不动
        t0 = time.time()
        out = await fn(s) or {}
        entry = {"node": name, "t0": round(t0, 3), "dt": round(time.time()-t0, 3)}
        for k in _TRACE_FIELDS:              # verdict/reason/action/action_why…
            if k in out: entry[k] = out[k]
        return {**out, "trace": [entry]}
    return wrapper
```

包在注册处而不是改 11 个节点体，还顺带解决了上面那个歧义——`name` 是在这里传进去的，
所以 trace 里 `读串口` 和 `再采数据` 可区分。

**③ 不在缺数据的地方算平均。**
成本埋点是 `257b780` 之后才加的，98 次运行里只有 44 份有 `cost` 段。
在 44 份上算平均再当成 98 份的结论是**假数据**，所以覆盖率横幅常驻不折叠，
按家族的表里「运行」和「有成本」两列并排——不让人把它们当成一个数。
效果立刻就看到了：`eval` 家族 40 次运行只有 1 份有成本，均价那一栏的分母是 1。

**④ 关联不上就承认关联不上。**
把 `decisions[]` 挂到轮次上用的 join key 是 `reason_seen == round.reason`，
全库 **103/114** 精确命中。剩下 11 条挂不上，页面**单独列出并写明原因**，
不硬配到某一轮——猜一个对应关系比承认挂不上更糟。

### 剥掉了什么

`runs/` 里有几 KB 级的大块：串口全文、查文档命中的 PDF 原文摘录（单条 8KB）。
98 份全量内联是几 MB，而页面要看的是**结构**。所以只留结构 + 指针：

| 字段 | 处理 |
| --- | --- |
| `serial` | 只留行数 + 前 400 字，标明截掉多少 |
| `查文档.摘要` | 剥掉原文，只留命中来源 + 相关度 + `疑似没有` |
| `fix.edits` | 保留 file + 新旧片段各 200 字 |
| `decisions[].why` | **全文保留**——这是全套数据里最有价值的字段 |
| soak-* | 异构 schema，单列展示但排除出所有统计 |

产物 `dashboard.html` 约 330 KB、`.gitignore`（每次重生成全量变化，进历史只会膨胀仓库）。

### ⚠️ 历史运行无法回放

`trace` 是 2026-11-22 才加的字段，**98 次历史运行里只有 2 次有路径记录**
（都是当天为验证 UI 跑的）。「运行流程」页面对其余运行只显示静态框图，
并明确写出「这次运行没有路径记录」，不画猜出来的高亮。

跑一次闭环就会有。

---

## 已知问题

- **板子 CDC 偶发不枚举**:ESP32-S3 用原生 USB,CDC 由固件实现。固件卡住时
  `/dev/cu.usbmodem*` 会消失,而 `ioreg` 里板子还在。按 RESET 或拔插可恢复。
  ⚠️ 批量评测需要自动恢复手段,否则中途卡死。
- **踩过的坑**:`.venv` 漏装 `pyserial` 会表现为「检测不到开发板」——
  embedded-mcp 以子进程方式继承本 venv,它靠 pyserial 检测串口。
  报错指向硬件,完全不指向依赖,排查极具误导性。

---

## 下一步

按「挡着别的事」排序：

1. **接 ADC 引脚 → 跑 G0 闸门 → 跑 `p01-adc-atten-0db`**
   这是唯一能让「查文档」路径第一次真正执行的题（见上面那节）。
   在它跑通之前，RAG 这半个项目的真实表现是未知数。
2. **批量评测的自动恢复**：板子 CDC 偶发不枚举，跑几十轮时会卡死
3. **更多运行时语料**：31 个有效 case 里真跑过对照的是 19 道，
   一道 ≈ 5.3 个百分点；且 `v-bh-03` 是弱题（cmp 两组都 0 决策 0 成本，
   注入没产生症状），该查或该停用

已做完（原「下一步」第一条）：诊断决策节点上线并跑了对照 ——
见 `docs/2026-10-18-诊断模型路由对照报告.md`。

## 相关

- [embedded-mcp](https://github.com/SunstanYu/embedded-mcp) —— 硬件工具与护栏
- [docs/history-AgentSDK方案.md](docs/history-AgentSDK方案.md) —— 旧架构存档
