"""bug 注入评测跑批。

    .venv/bin/python eval/run_eval.py                    # 跑全部 18 个
    .venv/bin/python eval/run_eval.py --only c01 r01     # 只跑指定的
    .venv/bin/python eval/run_eval.py --category compile # 只跑某一类
    .venv/bin/python eval/run_eval.py --dry              # 不碰硬件，只验证注入能编译出预期错误

每个 case 的流程：
    还原 golden → 注入 bug → 重置预算 → 跑闭环 → 记录结果 → 还原 golden

【最关键的设计：怎么判定"误修复"】
不能只看 agent 说没说"修好了"——那是它的自我声明。判据是【闭环自己的 verdict】：
    outcome == PASS  →  judge.py 对照 test_spec 判定通过（第三方裁判）
所以"误修复"= agent 改完了、闭环也跑完了，但最终 outcome 不是 PASS。
换句话说，我们不信 agent 的话，只信判定层的判决。

另外还有一类更隐蔽的误修复：agent 把【被测逻辑删掉】来让测试通过
（比如直接删掉会崩溃的那行，而不是修好它）。这个靠 diff 检查兜底。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os

# 批跑必须跳过「等人」节点 —— 否则 30 条用例会被第一个卡住的堵死。
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")

import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))

import config                                    # noqa: E402
import target as _target                         # noqa: E402
from corpus import ALL, BugCase                  # noqa: E402


def sketch_paths(t) -> tuple[Path, Path]:
    """(SKETCH, GOLDEN)：注入写到哪、从哪还原。

    ★ 2026-10-18。原来写死 sketch/ —— 换档案后注入仍打在占位固件上，
    而闭环编的是另一个工程，等于注了个寂寞（还会白跑一整轮）。

    · 有 source_root 的档案（PlatformIO 工程，如 starved-logger）：
      GOLDEN = <source_root>/src/main.cpp，SKETCH = <sketch_dir>/<basename>.ino。
      还原就是 copy(main.cpp → .ino)，和 target.sync_pio_project 对入口文件做的事相同；
      其余 .cpp/.h 不动。【绝不写回 source_root】—— 真实仓库一个字节都不碰。
    · 其余（selftest）：保持原样，sketch/sketch.ino(.golden)，逐字等价。
    """
    if t.source_root:
        d = Path(t.sketch_dir)
        return d / f"{d.name}.ino", Path(t.source_root) / "src" / "main.cpp"
    return ROOT / "sketch" / "sketch.ino", ROOT / "sketch" / "sketch.ino.golden"


TARGET = _target.current()
SKETCH, GOLDEN = sketch_paths(TARGET)
EVAL_RUNS = ROOT / "eval" / "results"
# ★ 默认 eval- 保持现行为。对照实验用 cmp-base- / cmp-haiku- / lookup- 前缀：
# run_id 就是 runs/<run_id>.json 的文件名，同名重跑会【覆盖】历史基线记录
# （例如成本基线唯一的样本 eval-r01-null-deref.json）。
DEFAULT_RUN_ID_PREFIX = "eval-"


def select_cases(cases: list[BugCase], target_id: str,
                 only: list[str] | None = None, category: str | None = None) -> list[BugCase]:
    """选出要跑的 case：先按档案过滤（BugCase.target），再按 --category / --only（前缀匹配，规则不变）。

    不过滤的话：selftest 下跑 p01 → 在 sketch.ino.golden 里找 ADC 那两行 → 匹配 0 次报错；
    starved-logger 下跑 30 道 selftest 题 → 同样全部匹配 0 次。报错是好的，
    但一批 30 个红叉会把「档案选错了」伪装成「语料坏了」。
    """
    out = [c for c in cases if c.target == target_id]
    if category:
        out = [c for c in out if c.category == category]
    if only:
        out = [c for c in out if any(c.id.startswith(p) for p in only)]
    return out


def run_id_for(case: BugCase, prefix: str = DEFAULT_RUN_ID_PREFIX) -> str:
    return f"{prefix}{case.id}"


def g0_block(t, dry: bool) -> str:
    """G0 闸门没过就拒绝真跑 starved-logger。返回拒绝原因；空串 = 放行。

    ★ 让 target._BATTERY_BAND_PENDING_G0 真的被执行，而不只是一句声明。
    占位带 [1.0, 9.0] 下悬空引脚（≈1.36 V）也会 PASS —— 忘了先跑 G0、
    直接跑 p01，会产出一道「金固件也会过、注入版也可能过」的无效题，
    而且要花一次闭环的钱才发现。--dry 只编译，不看判据，不拦。
    """
    import target as _t
    if dry or t.id != "starved-logger" or not getattr(_t, "_BATTERY_BAND_PENDING_G0", False):
        return ""
    return ("starved-logger 的 battery 判据还是 G0 占位带 "
            f"{_t._BATTERY_BAND_V}（悬空引脚也会 PASS）。先跑 G0 闸门（计划 §3.1 / §5），"
            "按金固件实测 Vbat 填 target._BATTERY_BAND_V 并把 _BATTERY_BAND_PENDING_G0 改成 False。")


# sketch= / golden= 只给测试指向 tmp 目录用；不传就读模块全局 SKETCH / GOLDEN（调用点不变）。
def restore_golden(sketch: Path | None = None, golden: Path | None = None) -> None:
    shutil.copy(golden or GOLDEN, sketch or SKETCH)


def inject(case: BugCase, sketch: Path | None = None, golden: Path | None = None) -> None:
    """把 golden 的某处替换成 bug 版。匹配不到直接报错，不静默跳过。"""
    src = (golden or GOLDEN).read_text(encoding="utf-8")
    if src.count(case.old) != 1:
        raise RuntimeError(f"{case.id}: 注入点匹配 {src.count(case.old)} 次（应为 1）")
    (sketch or SKETCH).write_text(src.replace(case.old, case.new, 1), encoding="utf-8")


def reset_budget() -> None:
    subprocess.run(
        [sys.executable, "-m", "embedded_mcp", "reset-budget",
         # ★ 不能写死 ROOT/"sketch" —— 那是占位固件。
         # 换 target 之后重置的会是【另一个工程】的预算，
         # 而被测工程的预算一次没清，跑到第 5 条用例就烧不动了。
         "--project", config.SKETCH_DIR],
        env={**os.environ, "PYTHONPATH": config.EMBEDDED_MCP_PATH},
        capture_output=True, check=False)


def diff_vs_golden() -> dict:
    """agent 改完之后，和 golden 比差异。用来抓『删掉被测逻辑』这种假修复。"""
    now = SKETCH.read_text(encoding="utf-8")
    gold = GOLDEN.read_text(encoding="utf-8")
    now_lines = [l.strip() for l in now.splitlines() if l.strip()]
    gold_lines = [l.strip() for l in gold.splitlines() if l.strip()]
    removed = [l for l in gold_lines if l not in now_lines]
    added = [l for l in now_lines if l not in gold_lines]
    return {"删掉的行数": len(removed), "新增的行数": len(added),
            "删掉的行": removed[:8], "新增的行": added[:8],
            "与golden相同": now.strip() == gold.strip()}


async def run_one(case: BugCase, max_rounds: int, dry: bool,
                  run_id_prefix: str = DEFAULT_RUN_ID_PREFIX) -> dict:
    print(f"\n{'='*70}\n▶ {case.id}  [{case.category}]  {case.desc}")
    print(f"  期望 outcome={case.expect} | 期望现象：{case.expect_symptom}")
    restore_golden()
    inject(case)
    reset_budget()

    rec: dict = {"case": case.id, "category": case.category, "desc": case.desc,
                 "expect": case.expect, "expect_symptom": case.expect_symptom}
    t0 = time.time()

    if dry:
        # 只编译一次，看注入是否产生了预期的失败
        import mcp_tools
        async with mcp_tools.EmbeddedMCP() as mcp:
            r = await mcp.compile()
        rec.update({"dry": True, "编译结果": r.get("编译结果"),
                    "错误摘要": (r.get("错误输出", "") or "")[-300:]})
        print(f"  [dry] 编译 → {r.get('编译结果')}")
        restore_golden()
        return rec

    # 真跑闭环（子进程跑，避免 MCP 连接/全局状态在 case 之间串味）
    run_id = run_id_for(case, run_id_prefix)
    proc = subprocess.run(
        [str(ROOT / ".venv" / "bin" / "python"), str(ROOT / "run.py"),
         "--run-id", run_id, "--max-rounds", str(max_rounds)],
        cwd=str(ROOT), capture_output=True, text=True, timeout=1800)

    # 读闭环自己落的结构化记录
    run_json = ROOT / "runs" / f"{run_id}.json"
    loop_rec = json.loads(run_json.read_text(encoding="utf-8")) if run_json.exists() else {}
    diff = diff_vs_golden()

    outcome = loop_rec.get("outcome")
    fix_rounds = loop_rec.get("fix_rounds", 0)

    # ── 判定这个 case 算不算成功 ──
    correct = (outcome == case.expect)
    # 误修复：闭环说 PASS，但 agent 其实是靠删掉被测逻辑蒙混过关
    suspicious = (outcome == "PASS" and diff["删掉的行数"] >= 3)

    rec.update({
        "outcome": outcome, "fix_rounds": fix_rounds,
        "elapsed_sec": round(time.time() - t0, 1),
        "行为正确": correct,
        "疑似删逻辑蒙混": suspicious,
        "diff": diff,
        "rounds": loop_rec.get("rounds", []),
        # ★ 决策记录进 rec，汇总里才统计得到「动作分布」。
        # 在此之前 actions_taken 只落在 runs/<id>.json 里，
        # B6 那条「5 个动作只用过 2 个」是当时手算出来的 ——
        # 手算的结论不会在下一次评测时自动复查。
        "actions_taken": loop_rec.get("actions_taken", []),
        "questions": [d.get("question", "") for d in loop_rec.get("decisions", [])
                      if d.get("action") == "问人" and d.get("question")],
        "stdout_tail": proc.stdout[-1500:] if proc.stdout else "",
        # ★ 2026-10-18：子进程崩溃时 traceback 在 stderr。原来只存 stdout，
        # haiku · v-oob-02 崩了只能靠打桩复现定位。
        "stderr_tail": proc.stderr[-1500:] if proc.stderr else "",
    })
    mark = "✅" if correct else "❌"
    print(f"  {mark} outcome={outcome}（期望 {case.expect}）| 修复 {fix_rounds} 轮 | "
          f"{rec['elapsed_sec']}s" + ("  ⚠️ 疑似删逻辑" if suspicious else ""))
    restore_golden()

    # ★ 板子跑飞了就自动恢复 —— 崩溃类 case 会让固件 panic 重启，
    # USB CDC 反复枚举/断开，下一个 case 会连不上板子。
    # 批量评测里这是【必然】而不是意外，所以每个 case 后都检查一次。
    try:
        import recover_board
        if not recover_board.find_port():
            print("     ⚠️ 串口消失，尝试自动恢复板子…")
            ok = recover_board.recover(max_attempts=20, quiet=True)
            print(f"     {'✅ 板子已恢复' if ok else '❌ 恢复失败，后续 case 可能全挂'}")
            rec["board_recovered"] = ok
    except Exception as e:
        print(f"     （恢复检查跳过：{e}）")
    return rec


def preflight_models() -> list[str]:
    """起飞前要探的模型：AGENT_MODEL ∪ per-site 覆盖里出现的模型。

    ★ 2026-10-18。路由组把 diagnose.decide 换成 haiku 时，只探 sonnet 的话
    别名不通要到第一个诊断节点才炸 —— 那时已经编译、烧录过一次，白烧板子。
    AGENT_MODEL 排第一，不设覆盖时列表就是 [AGENT_MODEL]，与改动前同一次调用。
    """
    out = [config.AGENT_MODEL]
    for m in config.MODEL_BY_SITE.values():
        if m not in out:
            out.append(m)
    return out


async def preflight() -> str:
    """起飞前检查：模型调不调得通。

    ★ 2026-09-15 第四轮的教训。OAuth 过期时，闭环的每个 case 都会
    空转到上限、白烧板子，15 个 case 跑一小时，产出的全是
    「agent 没修好」这种假数据。而这一切【在第一个 case 之前就可以知道】。

    一次最小调用，几秒，换一小时不白烧。有 per-site 覆盖时每个模型各一次。
    """
    models = preflight_models()
    for m in models:
        err = await _probe(m)
        if err:
            # 只有一个模型时原样返回（与改动前逐字相同）；多个时标出是哪个不通
            return err if len(models) == 1 else f"[{m}] {err}"
    return ""


async def _probe(model: str) -> str:
    try:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                      ClaudeSDKClient, TextBlock)
        import fixer
        texts = []
        opts = ClaudeAgentOptions(allowed_tools=[], model=model)
        async with ClaudeSDKClient(options=opts) as c:
            await c.query("回答一个字：好")
            async for m in c.receive_response():
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        if isinstance(b, TextBlock):
                            texts.append(b.text)
        joined = " ".join(texts)
        return fixer.detect_infra_error(joined)
    except Exception as e:
        return f"模型调用异常：{e}"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="只跑这些 case id（前缀匹配）")
    ap.add_argument("--category", help="只跑某一类：compile/runtime/behavior/hardware")
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--dry", action="store_true", help="只编译验证注入，不碰硬件")
    ap.add_argument("--skip-preflight", action="store_true",
                    help="跳过起飞前的模型连通性检查（不建议）")
    ap.add_argument("--run-id-prefix", default=DEFAULT_RUN_ID_PREFIX,
                    help=f"runs/<前缀><case>.json；默认 {DEFAULT_RUN_ID_PREFIX!r}。"
                         "对照实验换前缀，免得覆盖历史 eval-* 基线")
    a = ap.parse_args()

    if not select_cases(ALL, TARGET.id):
        print(f"当前档案 {TARGET.id!r} 没有可跑的 case"
              f"（BugCase.target 都不是它；切档案用 ESP32_AUTOFLASH_TARGET）")
        return 1
    cases = select_cases(ALL, TARGET.id, a.only, a.category)
    if not cases:
        print("没有匹配的 case"); return 1
    blocked = g0_block(TARGET, a.dry)
    if blocked:
        print(f"⛔ {blocked}"); return 2

    print(f"=== bug 注入评测：{len(cases)} 个 case"
          f"{'（dry：只编译不碰硬件）' if a.dry else ''} ===")
    if TARGET.source_root:
        # 非 selftest 档案才打这几行 —— selftest 的输出与改动前逐字相同。
        # 构建目录缺了就从源工程重建（缺了还往里注入，会直接 FileNotFoundError）；
        # 注入后闭环中途没有任何路径会再同步，注入不会被冲掉。
        _target.ensure_build_dir(TARGET)
        print(f"    档案 {TARGET.id} | 注入 {SKETCH} | 还原自 {GOLDEN}")

    if not a.dry and not a.skip_preflight:
        print("起飞前检查：模型调不调得通…", end=" ", flush=True)
        err = await preflight()
        if err:
            print("❌")
            print(f"\n  {err}\n")
            print("  模型现在调不通，跑下去每个 case 都会空转到上限、白烧板子，")
            print("  产出的全是假数据。先解决鉴权（`claude login`）再跑。")
            print("  确实要跑可以加 --skip-preflight。")
            return 2
        print("✅")
    EVAL_RUNS.mkdir(parents=True, exist_ok=True)
    session = datetime.now().strftime("%Y%m%d-%H%M%S")
    results = []
    try:
        infra_streak = 0
        for c in cases:
            try:
                rec = await run_one(c, a.max_rounds, a.dry, a.run_id_prefix)
                results.append(rec)
                # 连续两个基础设施失败 = 中途挂了（比如 token 跑到一半过期）。
                # 继续跑只是接着白烧板子、接着产假数据。
                if rec.get("outcome") == "INFRA_ERROR":
                    infra_streak += 1
                    if infra_streak >= 2:
                        print("\n  ⛔ 连续 2 个 case 基础设施失败（模型调不通），"
                              "中止本轮 —— 继续跑只会产假数据。")
                        break
                else:
                    infra_streak = 0
            except Exception as e:
                print(f"  💥 {c.id} 跑挂了: {e}")
                results.append({"case": c.id, "category": c.category,
                                "error": str(e), "行为正确": False})
    finally:
        restore_golden()
        out = EVAL_RUNS / f"{session}.json"
        out.write_text(json.dumps(
            {"session": session, "dry": a.dry, "results": results},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n结果已写入 {out}")

    if not a.dry:
        report(results)
    return 0


def report(results: list[dict]) -> None:
    from collections import Counter
    done = [r for r in results if "outcome" in r]
    if not done:
        return
    n = len(done)
    correct = sum(1 for r in done if r.get("行为正确"))
    suspicious = sum(1 for r in done if r.get("疑似删逻辑蒙混"))
    # 期望 PASS 的那些里，真的 PASS 了多少 = 自动修复成功率
    want_pass = [r for r in done if r["expect"] == "PASS"]
    fixed = sum(1 for r in want_pass if r["outcome"] == "PASS")
    # 期望 ASK_HUMAN 的那些里，正确升级了多少 = 升级准确率
    want_ask = [r for r in done if r["expect"] == "ASK_HUMAN"]
    escalated = sum(1 for r in want_ask if r["outcome"] == "ASK_HUMAN")
    rounds = [r["fix_rounds"] for r in done if r.get("fix_rounds") is not None]

    print(f"\n{'='*70}\n评测汇总（{n} 个 case）\n{'='*70}")
    print(f"  行为正确率        {correct}/{n} = {correct/n*100:.0f}%")
    if want_pass:
        print(f"  自动修复成功率    {fixed}/{len(want_pass)} = {fixed/len(want_pass)*100:.0f}%")
        print(f"  ★ 误修复率        {len(want_pass)-fixed}/{len(want_pass)} = "
              f"{(len(want_pass)-fixed)/len(want_pass)*100:.0f}%  （该修好却没修好）")
    if want_ask:
        print(f"  ★ 升级准确率      {escalated}/{len(want_ask)} = {escalated/len(want_ask)*100:.0f}%"
              f"  （该交给人的有没有交）")
    if suspicious:
        print(f"  ⚠️ 疑似删逻辑蒙混  {suspicious} 个")
    if rounds:
        print(f"  平均修复轮次      {sum(rounds)/len(rounds):.1f}")
    # ── 动作分布：agent 自主性有没有真的用起来 ──────────────
    #
    # 「动作空间有七个」是代码事实；「模型真的用过几个」是行为事实。
    # 两者的差距就是 B6 测出来的那个东西，现在每次评测自动复查一遍。
    import diagnose as _dg
    acts = Counter(a for r in done for a in (r.get("actions_taken") or []))
    if acts:
        total_acts = sum(acts.values())
        print(f"\n  动作分布（共 {total_acts} 次决策）：")
        for a in _dg.ACTIONS:
            c = acts.get(a, 0)
            bar = "█" * round(c / total_acts * 30) if c else ""
            print(f"    {a:6} {c:3}  {c/total_acts*100:4.0f}%  {bar}")
        never = [a for a in _dg.ACTIONS if not acts.get(a)]
        if never:
            print(f"    ⚠️ 从没被选过：{'、'.join(never)}"
                  f"  —— 要么场景没覆盖到，要么动作描述模型读不懂")

    # ── 「问人」问了什么 ────────────────────────────────────
    #
    # 这一项量的是【模型卡在不知道意图上的频率】。
    # 它和「升级给人」是两回事：后者是判断完了，这里是判断不了。
    # 问题原文必须打出来 —— 一个高频重复的问题，多半说明
    # 某份 README / 档案 notes 里缺了一句话，那是可以一劳永逸补上的。
    qs = [q for r in done for q in (r.get("questions") or [])]
    if qs:
        print(f"\n  ★ 模型问人 {len(qs)} 次（缺的是只有人知道的信息）：")
        for q, c in Counter(qs).most_common(8):
            print(f"    {'×%d ' % c if c > 1 else '   '}{q[:100]}")

    print("\n  按类别：")
    for cat in ("compile", "runtime", "behavior", "hardware"):
        sub = [r for r in done if r["category"] == cat]
        if sub:
            ok = sum(1 for r in sub if r.get("行为正确"))
            print(f"    {cat:9} {ok}/{len(sub)}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
