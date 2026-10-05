"""闭环入口。替代旧的 agent.py。

    .venv/bin/python run.py                 # 跑一轮闭环
    .venv/bin/python run.py --max-rounds 5  # 放宽修复轮次上限
    .venv/bin/python run.py --dry           # 只跑到编译，不碰硬件

跑完在 runs/ 下落一份结构化记录（评测数据源）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from datetime import datetime

import graph
import judge
from mcp_tools import EmbeddedMCP

RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs")

# LangGraph 的看门狗：节点执行总步数上限，防任何意外的无限循环。
# 一轮闭环约 4 个节点（编译→烧录→读串口→修复），留足余量。
RECURSION_LIMIT = 60


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-rounds", type=int, default=judge.MAX_FIX_ROUNDS,
                    help=f"连续修复轮次上限，默认 {judge.MAX_FIX_ROUNDS}（test_spec 规则）")
    ap.add_argument("--run-id", default=None, help="本次运行标识，默认用时间戳")
    a = ap.parse_args()

    judge.MAX_FIX_ROUNDS = a.max_rounds     # 允许评测时按需放宽
    run_id = a.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")

    print(f"=== ESP32 调试闭环 (LangGraph) run_id={run_id} ===")
    print(f"    修复轮次上限 {judge.MAX_FIX_ROUNDS} | 烧录预算由 embedded-mcp 强制")

    # ★ 起飞前确保被测源码真的在：缺了就从源工程重建，重建不了【当场退出】。
    # 不做这一步的后果是静默降级 —— 诊断节点会去读 autoflash 自带的占位固件，
    # 修复节点够不着文件表现为「0 处改动」，而那和「模型判断这不是代码问题」
    # 这个合法结论长得一模一样。详见 target.ensure_build_dir 的注释。
    import target as _target
    _target.ensure_build_dir()

    t0 = time.time()
    app = graph.build()
    async with EmbeddedMCP() as mcp:
        graph.bind(mcp)
        final = await app.ainvoke(
            # run_id 进 State：基线要记住自己是哪一跑留下的，
            # 否则「这基线哪来的」只能靠时间戳猜
            {"fix_round": 0, "rounds": [], "decisions": [], "run_id": run_id},
            config={"recursion_limit": RECURSION_LIMIT})

    elapsed = time.time() - t0
    record = {
        "run_id": run_id,
        "outcome": final.get("outcome"),
        "final_message": final.get("final_message"),
        "fix_rounds": final.get("fix_round", 0),
        "elapsed_sec": round(elapsed, 1),
        "rounds": final.get("rounds", []),
        # ★ 诊断决策记录：评测「决策质量」的数据源
        # （agent 每次选了什么动作、为什么选它）
        "decisions": final.get("decisions", []),
        "actions_taken": [d.get("action") for d in final.get("decisions", [])],
    }
    os.makedirs(RUNS_DIR, exist_ok=True)
    path = os.path.join(RUNS_DIR, f"{run_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)

    print(f"\n结果：{record['outcome']} | 修复 {record['fix_rounds']} 轮 | "
          f"{record['elapsed_sec']}s")
    print(f"记录：{path}")
    return 0 if record["outcome"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
