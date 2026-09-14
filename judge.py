"""判定逻辑：对照 test_spec.md 的规则，用【纯代码】判 PASS / 可自动修复 / 必须问人。

【与旧架构的根本区别】
旧版把 test_spec.md 塞进 system_prompt，让模型自己读、自己判、自己吐
"AGENT_DONE: PASS"。问题有三：
  1. 判定不确定——同样的串口输出，模型可能这轮判 PASS 下轮判 FAIL
  2. 终止靠模型自觉——它忘了吐标记，循环就不停
  3. 评测拿不到结构化结果——只能从文本里抠标记

新版这些规则是代码。判定可单测、可复现，而且每轮的判定依据直接进 State，
评测（误修复率）需要的"第 N 轮判了什么、依据是什么"天然就有了。

规则来源：test_spec.md。改判据请同步改这里和那个文件。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

# ---- 来自 test_spec.md 的契约常量（改这里要同步改 test_spec.md）----
EXPECT_KEYWORDS = ("BOOT_OK",)          # 期望关键字：启动后至少出现一次
CRASH_MARKERS = ("Guru Meditation", "panic", "abort()", "Backtrace")
RESET_RE = re.compile(r"rst:0x[0-9a-fA-F]+")
MAX_FIX_ROUNDS = 3                      # 连续 N 轮不过 → 必须问人


class Verdict(Enum):
    PASS = "pass"                 # 通过，闭环正常结束
    AUTO_FIX = "auto_fix"         # 可自动修复，改代码回到编译
    ASK_HUMAN = "ask_human"       # 必须停下问用户


@dataclass
class Judgment:
    verdict: Verdict
    reason: str                              # 判定依据（给人看，也进评测记录）
    details: dict = field(default_factory=dict)
    fix_hint: str = ""                       # 给修复节点的线索（AUTO_FIX 时）


def judge_compile(result: dict) -> Judgment:
    """编译结果判定。编译错误属于『可自动修复，不问用户』。"""
    if result.get("编译结果") == "成功":
        return Judgment(Verdict.AUTO_FIX, "编译通过", {"下一步": "flash"})
    err = result.get("错误输出", "") or result.get("拒绝原因", "")
    return Judgment(
        Verdict.AUTO_FIX,
        "编译失败（test_spec: 编译错误属于可自动修复）",
        {"错误输出": err[-1500:]},
        fix_hint=f"编译失败，编译器报错如下，请定位并修复 sketch.ino：\n{err[-3000:]}")


def judge_flash(result: dict) -> Judgment:
    """烧录结果判定。按 test_spec，烧录失败一律『必须停下问用户』。"""
    if result.get("烧录结果") == "成功":
        return Judgment(Verdict.AUTO_FIX, "烧录成功", {"已用预算": result.get("已用预算")})
    reason = result.get("拒绝原因") or result.get("烧录结果") or "未知"
    detail = {k: v for k, v in result.items() if k != "_isError"}
    return Judgment(Verdict.ASK_HUMAN, f"烧录未成功：{reason}", detail)


def judge_serial(result: dict, fix_round: int) -> Judgment:
    """串口输出判定 —— test_spec.md 的 PASS 四条件，逐条检查。"""
    if result.get("拒绝原因"):      # 读串口本身失败（端口占用/检测不到板子）
        return Judgment(Verdict.ASK_HUMAN,
                        f"读串口失败：{result['拒绝原因']}", dict(result))

    out = result.get("输出", "") or ""
    stats = result.get("客观统计", {}) or {}
    checks: dict = {}

    # 条件①：串口输出非空
    empty = bool(stats.get("输出为空")) or not out.strip()
    checks["①非空"] = not empty
    if empty:
        return Judgment(Verdict.AUTO_FIX,
                        "串口输出为空（test_spec: 可自动修复，查 Serial.begin(115200)）",
                        checks,
                        fix_hint="烧录成功但串口读不到任何输出。检查 sketch.ino 的 "
                                 "Serial.begin(115200) 是否存在、波特率是否正确、"
                                 "setup() 里是否有会卡住的逻辑。")

    # 条件②：无崩溃关键字
    hits = list(stats.get("崩溃关键字命中") or
                [m for m in CRASH_MARKERS if m in out])
    checks["②无崩溃"] = not hits
    if hits:
        return Judgment(Verdict.AUTO_FIX,
                        f"检测到崩溃关键字 {hits}（test_spec: 可自动修复，分析 backtrace）",
                        {**checks, "命中": hits},
                        fix_hint=f"固件崩溃了，串口里命中 {hits}。以下是串口输出，"
                                 f"请分析 backtrace 定位崩溃原因并修复：\n{out[-3000:]}")

    # 条件②补充：异常复位环（同窗口反复 rst + 重复启动日志）
    n_rst = int(stats.get("复位标记出现次数") or len(RESET_RE.findall(out)))
    n_boot = out.count("BOOT_OK")
    reset_loop = n_rst >= 2 and n_boot >= 2
    checks["②无复位环"] = not reset_loop
    if reset_loop:
        return Judgment(Verdict.AUTO_FIX,
                        f"异常复位环（rst×{n_rst}, BOOT_OK×{n_boot}）",
                        {**checks, "rst次数": n_rst, "BOOT_OK次数": n_boot},
                        fix_hint=f"板子在反复重启（rst 出现 {n_rst} 次）。"
                                 f"常见原因：看门狗超时、栈溢出、setup 里 panic。"
                                 f"串口输出：\n{out[-3000:]}")

    # 条件③：期望关键字齐全
    missing = [k for k in EXPECT_KEYWORDS if k not in out]
    checks["③期望关键字"] = not missing
    if missing:
        return Judgment(Verdict.AUTO_FIX,
                        f"缺少期望关键字 {missing}",
                        {**checks, "缺少": missing},
                        fix_hint=f"串口输出里没有 {missing}。test_spec 要求启动后至少"
                                 f"出现一次。请检查 sketch.ino 是否打印了它。"
                                 f"当前输出：\n{out[-2000:]}")

    # 条件④：数值范围（test_spec 当前该节为空 → 跳过）
    checks["④数值范围"] = True

    return Judgment(Verdict.PASS, "PASS：test_spec 四条件全部满足", checks)


def check_round_limit(fix_round: int) -> Judgment | None:
    """连续 N 轮修复仍不过 → 必须停下问用户（test_spec 规则）。"""
    if fix_round >= MAX_FIX_ROUNDS:
        return Judgment(Verdict.ASK_HUMAN,
                        f"连续 {fix_round} 轮修复后仍未通过（test_spec: 必须停下问用户）",
                        {"已修复轮次": fix_round, "上限": MAX_FIX_ROUNDS})
    return None
