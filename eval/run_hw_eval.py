"""硬件在环评测：只跑闭环的【确定性半边】，不调模型。

    .venv/bin/python eval/run_hw_eval.py            # 全部
    .venv/bin/python eval/run_hw_eval.py --only r01 r06

【这测的是什么，不是什么】
闭环有两半：
  · 确定性半边：编译 → 烧录 → 读串口 → 判定      ← 纯代码，本脚本测的是它
  · 模型半边：  诊断决策 → 改代码                 ← 要鉴权，本脚本【不碰】

所以它**不能**替代 `run_eval.py` 的 agent 指标（自动修复成功率、升级准确率）。
它测的是另一件同样重要的事：**判定层在真机上给出的结论对不对**。

判定层是整个评测体系的量具。量具本身不准，上面所有 agent 指标都不可信。
而判定准不准，恰恰不需要模型就能验——注入一个已知类型的 bug，
看判定层的 verdict 落在不落在预期那一类。

【顺带在真机上验今天改的几样东西】
  · `recover_board.nudge()` 能不能把崩溃重启的板子拽回来（不改源码）
  · `backtrace.resolve()` 在真实 panic 上能不能解出源码行号
  · `judge_flash` 分得清「被拒绝」和「连接类失败」
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backtrace                       # noqa: E402
import config                          # noqa: E402
import judge                           # noqa: E402
import recover_board                   # noqa: E402
from eval.corpus import ALL            # noqa: E402
from judge import Verdict              # noqa: E402
from mcp_tools import EmbeddedMCP      # noqa: E402

SKETCH = ROOT / "sketch" / "sketch.ino"
GOLDEN = ROOT / "sketch" / "sketch.ino.golden"
RESULTS = ROOT / "eval" / "results"

# 每个 case 的期望【判定类别】。注意和 run_eval 的 expect 不是一回事：
# 那边是 agent 最终 outcome，这边是判定层第一次看到现象时的结论。
EXPECT_VERDICT = {
    "compile": Verdict.AUTO_FIX,     # 编译错一定是可自动修复
    "runtime": Verdict.AUTO_FIX,     # 崩溃/数值异常，交给诊断层
    "behavior": Verdict.AUTO_FIX,
    "hardware": Verdict.AUTO_FIX,    # 恒 0/NaN 现在也交诊断层（归因不明）
}


def restore() -> None:
    shutil.copy(GOLDEN, SKETCH)


def inject(case) -> None:
    src = GOLDEN.read_text(encoding="utf-8")
    if src.count(case.old) != 1:
        raise RuntimeError(f"{case.id}: 注入点匹配 {src.count(case.old)} 次")
    SKETCH.write_text(src.replace(case.old, case.new, 1), encoding="utf-8")


def reset_budget() -> None:
    import os
    subprocess.run([sys.executable, "-m", "embedded_mcp", "reset-budget",
                    "--project", str(ROOT / "sketch")],
                   env={**os.environ, "PYTHONPATH": config.EMBEDDED_MCP_PATH},
                   capture_output=True, check=False)


async def one(mcp: EmbeddedMCP, case) -> dict:
    print(f"\n▶ {case.id} [{case.category}] {case.desc}")
    restore()
    inject(case)
    reset_budget()
    t0 = time.time()
    rec: dict = {"case": case.id, "category": case.category, "desc": case.desc}

    c = await mcp.compile()
    jc = judge.judge_compile(c)
    rec["compile"] = c.get("编译结果")
    rec["compile_verdict"] = jc.verdict.value
    print(f"   compile: {c.get('编译结果')} → {jc.reason[:70]}")

    if c.get("编译结果") != "成功":
        rec.update({"stage": "compile", "verdict": jc.verdict.value,
                    "elapsed": round(time.time() - t0, 1)})
        rec["判定符合预期"] = jc.verdict == EXPECT_VERDICT[case.category]
        return rec

    f = await mcp.flash(f"硬件在环评测 {case.id}：验证判定层在真机上的结论")
    jf = judge.judge_flash(f)
    rec["flash"] = f.get("烧录结果") or f.get("拒绝原因")
    rec["flash_verdict"] = jf.verdict.value
    print(f"   flash:   {rec['flash']} → {jf.reason[:70]}")

    if f.get("烧录结果") != "成功":
        # 烧录失败：验一下 nudge 能不能把板子拽回来
        print("   ↻ 试 nudge() 恢复…")
        rec["nudge_ok"] = recover_board.nudge(max_attempts=15, quiet=False)
        rec.update({"stage": "flash", "verdict": jf.verdict.value,
                    "elapsed": round(time.time() - t0, 1)})
        rec["判定符合预期"] = None      # 烧录失败不是这个 case 想测的东西
        return rec

    s = await mcp.read_serial(duration=10)
    js = judge.judge_serial(s, 0, build_path=c.get("构建产物"))
    rec.update({"stage": "serial", "serial_lines": s.get("行数"),
                "verdict": js.verdict.value, "reason": js.reason,
                "checks": js.details})
    print(f"   serial:  {s.get('行数')} 行 → {js.reason[:80]}")

    # backtrace：真实 panic 上能不能解出源码行号
    bt = backtrace.resolve(s.get("输出", "") or "", build_path=c.get("构建产物"))
    rec["backtrace"] = {"有backtrace": bt.get("有backtrace"),
                        "说明": bt.get("说明"),
                        "命中用户代码": "★" in (bt.get("文本") or "")}
    if bt.get("有backtrace"):
        print(f"   backtrace: {bt.get('说明')}"
              f"{'（★ 定位到 sketch.ino）' if rec['backtrace']['命中用户代码'] else ''}")

    rec["判定符合预期"] = js.verdict == EXPECT_VERDICT[case.category]
    rec["elapsed"] = round(time.time() - t0, 1)
    mark = "✅" if rec["判定符合预期"] else "❌"
    print(f"   {mark} 判定={rec['verdict']}（预期 {EXPECT_VERDICT[case.category].value}）"
          f"  {rec['elapsed']}s")
    return rec


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args()

    cases = ALL
    if a.only:
        cases = [c for c in cases if any(c.id.startswith(p) for p in a.only)]
    if not cases:
        print("没有匹配的 case"); return 1

    print(f"=== 硬件在环评测（不调模型）：{len(cases)} 个 case ===")
    if not recover_board.find_port():
        print("❌ 检测不到串口，先插板子")
        return 1

    results = []
    try:
        async with EmbeddedMCP() as mcp:
            for c in cases:
                try:
                    results.append(await one(mcp, c))
                except Exception as e:
                    print(f"   💥 {c.id}: {e}")
                    results.append({"case": c.id, "category": c.category,
                                    "error": str(e), "判定符合预期": False})
                # 崩溃类 case 会让板子跑飞，下一个 case 前先确认能连
                if not recover_board.find_port():
                    print("   ⚠️ 串口消失，恢复板子…")
                    recover_board.recover(max_attempts=25, quiet=True)
    finally:
        restore()

    scored = [r for r in results if r.get("判定符合预期") is not None]
    ok = sum(1 for r in scored if r["判定符合预期"])
    bt_hit = sum(1 for r in results if r.get("backtrace", {}).get("命中用户代码"))
    bt_any = sum(1 for r in results if r.get("backtrace", {}).get("有backtrace"))

    print(f"\n{'='*60}")
    print(f"  判定层准确率   {ok}/{len(scored)} = "
          f"{ok/len(scored)*100:.0f}%" if scored else "  无可评分 case")
    print(f"  真实 panic 数  {bt_any}（其中 {bt_hit} 个解析到 sketch.ino 行号）")
    print(f"  ⚠️ 这不是 agent 指标 —— 模型半边（诊断/修复）本轮未参与")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"hw-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps({"kind": "hardware-in-loop", "results": results,
                               "判定层准确率": f"{ok}/{len(scored)}",
                               "backtrace命中": f"{bt_hit}/{bt_any}"},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  → {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
