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
┌─ LangGraph 状态机（graph.py）─────────────────────────┐
│                                                        │
│  [状态] → [编译] →(条件边)→ [烧录] → [读串口]         │ ← 普通 Python 代码
│                   ↓                    ↓               │   直调 MCP 工具，无模型
│                (判定)               (判定)              │
│                   ↓                    ↓               │
│                ┌─[修复]──────────────┐                │ ← 唯一有模型的节点
│                │ Agent SDK 会话       │                │
│                │ 模型用 Read/Edit     │                │
│                │ 改 sketch.ino        │                │
│                └────↓─────────────────┘                │
│                  回到 [编译]                            │
└────────────────────────────────────────────────────────┘
```

> **LangGraph 决定「下一步做什么」;Agent SDK 只在「改代码」那一步被调用一次。**

| 框架 | 出现在 | 管什么 |
| --- | --- | --- |
| LangGraph | 只有 `graph.py` | 控制流、终止条件 |
| Agent SDK | 只有 `fixer.py` | 「根据报错改代码」这一个决策 |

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
graph.py       ★ LangGraph 状态机（六节点 + 条件边 + 终止条件）
judge.py       ★ test_spec.md 判定规则的纯代码实现
mcp_tools.py   embedded-mcp 封装（把 MCP 协议隔离在这一层）
fixer.py       ★ 唯一调模型处，能力削到 Read/Edit
config.py      配置（板型 / 预算 / 模型 / 路径）
test_spec.md   判定规则（人读版；judge.py 是它的代码实现，改一处要同步另一处）
sketch/
  sketch.ino          被测固件
  sketch.ino.golden   正确版备份（注入 bug 后用于还原对照）
runs/          每次运行的结构化记录（评测数据源，已 gitignore）
docs/          历史存档
```

### 状态机

**节点**:`状态 / 编译 / 烧录 / 读串口 / 修复 / 结束`

```
START → 状态 → 编译 ─(编译成功?)→ 烧录 ─(烧录成功?)→ 读串口 ─(判定)→ 结束
                 ↘(失败)→ 修复 ←──────────────────────────(可自动修复)
                            └→ 编译（闭环）
```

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
| `ASK_HUMAN` | 必须问人(烧录失败/读数 NaN 或恒 0/轮次超限) | 结束 |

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

## 已知问题

- **板子 CDC 偶发不枚举**:ESP32-S3 用原生 USB,CDC 由固件实现。固件卡住时
  `/dev/cu.usbmodem*` 会消失,而 `ioreg` 里板子还在。按 RESET 或拔插可恢复。
  ⚠️ 批量评测需要自动恢复手段,否则中途卡死。
- **踩过的坑**:`.venv` 漏装 `pyserial` 会表现为「检测不到开发板」——
  embedded-mcp 以子进程方式继承本 venv,它靠 pyserial 检测串口。
  报错指向硬件,完全不指向依赖,排查极具误导性。

---

## 下一步:bug 注入评测

核心指标(**误修复率**是最重要的那个——在硬件场景,一个自信的错误答案比
"我不知道"危险得多):

- 自动修复成功率
- **误修复率**(声称修好但实际没有)
- 升级准确率(该交给人的有没有正确交给人)
- 平均迭代轮次与单次修复成本

方法:注入已知 bug → 跑闭环 → 读 `runs/<id>.json` 统计。
结构化记录正是为此设计的。

---

## 相关

- [embedded-mcp](https://github.com/SunstanYu/embedded-mcp) —— 硬件工具与护栏
- [docs/history-AgentSDK方案.md](docs/history-AgentSDK方案.md) —— 旧架构存档
