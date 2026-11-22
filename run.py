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

import cost
import graph
import judge
from mcp_tools import EmbeddedMCP

RUNS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "runs")

# LangGraph 的看门狗：节点执行总步数上限，防任何意外的无限循环。
# 一轮闭环约 4 个节点（编译→烧录→读串口→修复），留足余量。
RECURSION_LIMIT = 60


async def run_graph(app, init: dict, config: dict) -> tuple[dict, dict]:
    """开成本 scope → ainvoke → 取账本快照。→ (final_state, cost 段)。

    抽成函数是为了可测：测试传一个 .ainvoke 里调 cost.record 的假 app，
    就能证明 scope 真的包住了节点 —— 只抽 build_record 抓不到「scope 被删」。

    ★ 一个 run 一本账。LangGraph 为节点创建的 task 复制当前 context，继承这个 scope，
    所以七个调用点的 record 自动落到本次 run 上，graph.py 不用改（见 cost.py 文件头）。
    """
    # leaked_to_default 直接数 cost.DEFAULT，【不经 cost.current()】：外层调用方若自己
    # 开了 scope 再调这里，current() 就不是默认账了，算出来是错的
    before = len(cost.DEFAULT.events)
    with cost.scope() as ledger:
        try:
            final = await app.ainvoke(init, config=config)
        except Exception as e:
            # ★ 2026-10-18：图抛异常也要落记录。原来异常直接冲出 main，runs/<id>.json
            # 不写、成本段一起丢（haiku · v-oob-02 的 KeyError 就这样只剩 stdout 尾巴）。
            # 成本和异常本身都是数据。代价：State 随异常丢失，decisions / rounds 为空 ——
            # 要保住部分状态得换 astream 取最后一帧，另议。
            # 只接 Exception：KeyboardInterrupt / CancelledError 仍照常中止。
            import traceback
            final = {"outcome": "CRASH",
                     "final_message": f"{type(e).__name__}: {e}",
                     "error_traceback": traceback.format_exc()[-3000:]}
    section = ledger.snapshot()
    # 非 0 = ContextVar 传播断了（例如模型调用被挪进 run_in_executor），成本没算进本 run
    section["leaked_to_default"] = len(cost.DEFAULT.events) - before
    return final, section


def build_record(final: dict, elapsed: float, run_id: str, cost_section: dict) -> dict:
    """runs/<run_id>.json 的内容。cost 段是 2026-10-16 新增的键，既有键一个不动。"""
    # 函数内 import 且换名：本文件的 run_graph 有个叫 config 的参数（LangGraph 配置 dict），
    # 顶层 import config 会和它同名、读起来像同一个东西；改动也只限 build_record 一处。
    import config as _cfg
    return {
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
        # ★ 2026-11-22：节点路径。看板的流程图靠它高亮当前节点。
        # 和 rounds/decisions 的区别：那两个记「发生了什么结果」，这个记「走了哪条路」。
        # 从前者反推后者必然有猜的成分（「读串口」和「再采数据」是同一个函数，
        # 取证/等人/查文档的回边也留不下痕迹），所以记下来、不反推。
        "trace": final.get("trace", []),
        # ★ 成本：只进 runs/，不进 State / rounds —— 不会被 memory 带进下一轮 prompt，
        # 也不会被 run_eval.py 抄进 eval 结果（eval/ 口径冻结）
        "cost": cost_section,
        # ★ 2026-10-18：本次 run 的 per-site 模型覆盖（ESP32_AUTOFLASH_MODEL_MAP 解析结果）。
        # 空 dict = 七处全走 AGENT_MODEL。让 run 自述属于哪个实验组，
        # 不必只靠 run_id 前缀 + cost.events 里的模型 id 反推。拷一份，不引用模块全局。
        "model_map": dict(_cfg.MODEL_BY_SITE),
        # 图抛异常时的 traceback（outcome == "CRASH"）；正常结束为 None
        "error_traceback": final.get("error_traceback"),
    }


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
        final, cost_section = await run_graph(
            app,
            # run_id 进 State：基线要记住自己是哪一跑留下的，
            # 否则「这基线哪来的」只能靠时间戳猜
            {"fix_round": 0, "rounds": [], "decisions": [], "run_id": run_id},
            {"recursion_limit": RECURSION_LIMIT})

    record = build_record(final, time.time() - t0, run_id, cost_section)
    os.makedirs(RUNS_DIR, exist_ok=True)
    path = os.path.join(RUNS_DIR, f"{run_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)

    print(f"\n结果：{record['outcome']} | 修复 {record['fix_rounds']} 轮 | "
          f"{record['elapsed_sec']}s")
    print(f"成本：${cost_section['total_usd']:.4f} | 调用 {cost_section['calls']} 次 | "
          f"缓存读 {cost_section['tokens']['cache_read']} tok | "
          f"usd 未上报 {cost_section['unreported_usd_calls']} 次")
    print(f"记录：{path}")
    return 0 if record["outcome"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
