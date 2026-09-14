"""ESP32 固件调试闭环的 LangGraph 状态机。

【这个文件是重写的核心：控制流从模型手里拿回到了代码里】

旧架构（Claude Agent SDK）：
    while True:
        done = await run_turn(...)       # 模型自己决定调什么、循环几次
        if done: break                   # 靠模型吐 "AGENT_DONE: PASS" 才停
    问题：终止条件交给了模型。它忘了吐标记 / 判断错了，循环就失控。
         每轮发生了什么埋在对话文本里，评测只能靠抠字符串。

新架构：
    status → compile →(判定)→ flash →(判定)→ read_serial →(判定)→ 修复 → 回 compile
                                                            ↘ PASS → END
                                                            ↘ 问人 → END
    · 每个节点是确定性代码，只有【修复】节点调模型
    · 终止条件写死在条件边里：PASS / 必须问人 / 轮次上限 / 预算上限
    · recursion_limit 是最后的看门狗
    · 每轮的结构化记录累积进 State → 评测直接读，不用解析文本
"""
from __future__ import annotations

import operator
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

import judge
from judge import Verdict
from mcp_tools import EmbeddedMCP


class S(TypedDict, total=False):
    """闭环状态。

    两类字段，区别很重要：
      · 快照型（后写覆盖）：当前这一轮的结果
      · 累积型（Annotated[list, operator.add]）：跨轮历史，评测要的就是它
    """
    # --- 快照型：当前轮 ---
    status: dict                 # status 工具返回
    compile_result: dict
    flash_result: dict
    serial_result: dict
    verdict: str                 # 当前判定 Verdict.value
    reason: str                  # 判定依据
    fix_hint: str                # 给修复节点的线索
    fix_round: int               # 已修复轮次

    # --- 累积型：跨轮历史（评测的数据源）---
    rounds: Annotated[list, operator.add]     # 每轮一条结构化记录

    # --- 终态 ---
    outcome: str                 # PASS / ASK_HUMAN / LIMIT
    final_message: str


# mcp 连接由 run.py 建好后注入（整个闭环共用一条，预算/串口锁是 server 侧状态）
_mcp: EmbeddedMCP | None = None


def bind(mcp: EmbeddedMCP) -> None:
    global _mcp
    _mcp = mcp


def _log(msg: str) -> None:
    print(msg, flush=True)


# ─────────────────────────────── 节点
async def n_status(s: S) -> dict:
    _log("\n[status] 看板子和预算…")
    r = await _mcp.status()
    _log(f"   预算 {r.get('烧录预算')} | 串口 {r.get('串口占用')} | "
         f"需人工下载模式={r.get('需要人工进下载模式')}")
    return {"status": r}


async def n_compile(s: S) -> dict:
    _log(f"\n[compile] 第 {s.get('fix_round', 0)} 轮…")
    r = await _mcp.compile()
    j = judge.judge_compile(r)
    _log(f"   {j.reason}")
    return {"compile_result": r, "verdict": j.verdict.value,
            "reason": j.reason, "fix_hint": j.fix_hint}


async def n_flash(s: S) -> dict:
    reason = f"第 {s.get('fix_round', 0)+1} 轮自动闭环：编译通过，烧录验证本轮改动"
    _log("\n[flash] 烧录…")
    r = await _mcp.flash(reason)
    j = judge.judge_flash(r)
    _log(f"   {j.reason}")
    return {"flash_result": r, "verdict": j.verdict.value, "reason": j.reason}


async def n_read_serial(s: S) -> dict:
    _log("\n[read_serial] 立刻读串口（抓启动日志）…")
    r = await _mcp.read_serial(duration=10)
    j = judge.judge_serial(r, s.get("fix_round", 0))
    _log(f"   行数={r.get('行数')} → {j.reason}")
    # 这一轮走完了，落一条结构化记录（评测数据源）
    record = {
        "round": s.get("fix_round", 0),
        "compile": s.get("compile_result", {}).get("编译结果"),
        "flash": s.get("flash_result", {}).get("烧录结果"),
        "serial_lines": r.get("行数"),
        "verdict": j.verdict.value,
        "reason": j.reason,
        "checks": j.details,
    }
    return {"serial_result": r, "verdict": j.verdict.value, "reason": j.reason,
            "fix_hint": j.fix_hint, "rounds": [record]}


async def n_fix(s: S) -> dict:
    """唯一调模型的节点。"""
    import fixer
    rnd = s.get("fix_round", 0)
    _log(f"\n[修复] 第 {rnd+1} 次改代码（模型只有 Read/Edit）…")
    out = await fixer.fix(s.get("fix_hint", ""), log=_log)
    _log(f"   改了 {len(out['edits'])} 处")
    return {"fix_round": rnd + 1, "rounds": [{"round": rnd, "fix": out}]}


async def n_done(s: S) -> dict:
    v = s.get("verdict")
    if v == Verdict.PASS.value:
        msg = f"✅ PASS —— {s.get('reason')}"
        outcome = "PASS"
    else:
        msg = f"⏸ 需要人工介入 —— {s.get('reason')}"
        outcome = "ASK_HUMAN"
    _log(f"\n=== 闭环结束：{msg} ===")
    return {"outcome": outcome, "final_message": msg}


# ─────────────────────────────── 条件边（终止条件全在这，写死）
def after_compile(s: S) -> str:
    if s.get("verdict") == Verdict.AUTO_FIX.value and \
            s.get("compile_result", {}).get("编译结果") == "成功":
        return "烧录"
    # 编译失败 → 先看轮次上限，再决定修还是问人
    if judge.check_round_limit(s.get("fix_round", 0)):
        return "问人"
    return "修复"


def after_flash(s: S) -> str:
    return "读串口" if s.get("flash_result", {}).get("烧录结果") == "成功" else "问人"


def after_serial(s: S) -> str:
    v = s.get("verdict")
    if v == Verdict.PASS.value:
        return "结束"
    if v == Verdict.ASK_HUMAN.value:
        return "问人"
    # AUTO_FIX：还能不能再修一轮？（终止条件写死，不问模型）
    limit = judge.check_round_limit(s.get("fix_round", 0))
    return "问人" if limit else "修复"


def build():
    g = StateGraph(S)
    g.add_node("状态", n_status)
    g.add_node("编译", n_compile)
    g.add_node("烧录", n_flash)
    g.add_node("读串口", n_read_serial)
    g.add_node("修复", n_fix)
    g.add_node("结束", n_done)

    g.add_edge(START, "状态")
    g.add_edge("状态", "编译")
    g.add_conditional_edges("编译", after_compile,
                            {"烧录": "烧录", "修复": "修复", "问人": "结束"})
    g.add_conditional_edges("烧录", after_flash,
                            {"读串口": "读串口", "问人": "结束"})
    g.add_conditional_edges("读串口", after_serial,
                            {"结束": "结束", "修复": "修复", "问人": "结束"})
    g.add_edge("修复", "编译")          # 修完回去重编 —— 这就是闭环
    g.add_edge("结束", END)
    return g.compile()
