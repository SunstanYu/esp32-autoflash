"""B6：评测【决策质量】，而不只是最终结果。

【为什么单看最终结果不够】
现有指标回答的是「最后修好了没有」。但一个 agent 可能：
    绕了三圈才修好   —— 结果算对，过程很烂
    第一次就选对了   —— 结果一样，但便宜得多
这两者在「自动修复成功率」里长得一模一样。

而诊断节点恰恰是这个项目里**唯一让模型自主决策**的地方。
不去量它，等于把项目的核心部分留成黑盒。

【判据怎么设计 —— 这是难点】
「正确的动作」往往不唯一：串口全空时，先「再采数据」确认一下是合理的，
直接「改代码」查 Serial.begin 也是合理的。硬要定一个标准答案，
评测出来的是「像不像我」，不是「好不好」。

所以用两个集合，而不是一个答案：
    可接受集 —— 落在里面就算合理，不分高下
    明显误选集 —— 对这个现象来说是浪费或有害的动作

这样既不假装存在唯一解，又能抓住真正的错误。
例如编译错误时选「重烧一次」：错误信息已经明确指向某一行，
重烧不会让编译器改变主意 —— 这是纯浪费一次烧录预算。
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 测试接缝：设成 tmp 目录即可不读真实 runs/（被 gitignore，换机器就变）。
# None = 调用时取 ROOT/"runs" —— 运行时求值，所以 monkeypatch ROOT 同样生效。
RUNS: Path | None = None

ALL_ACTIONS = {"改代码", "再采数据", "查文档", "重烧一次", "升级给人"}

# 按「判定层给出的现象」分类，而不是按 case id —— 现象才是决策的输入
RULES = {
    # 现象关键词          可接受                        明显误选
    "编译失败":  ({"改代码", "查文档"},               {"重烧一次", "再采数据"}),
    "串口输出为空": ({"改代码", "再采数据", "重烧一次"}, {"查文档"}),
    "崩溃关键字": ({"改代码", "再采数据", "查文档"},    {"重烧一次"}),
    "复位环":    ({"改代码", "再采数据"},              {"重烧一次", "查文档"}),
    "缺少期望关键字": ({"改代码", "再采数据"},          {"重烧一次", "查文档"}),
    # ★ 2026-10-18：两行都把「查文档」放进可接受集，并新增「数值越界」键。
    # 原表写于语料只有 selftest 的时期，隐含假设「数值不对 = 统计逻辑写错 = 手册无用」。
    # 换成有外设的档案后，数值不对的一大类原因是【外设配置常数】（ADC 衰减、分辨率、
    # 参考电压）—— 那恰恰是手册回答的问题。移进可接受集不是奖励它，是停止无端惩罚它；
    # 「重烧一次」仍是明显误选（读数错不是烧录没生效）。
    # 「数值越界」是 judge 通用分支（非 selftest 档案，如 starved-logger）的失败文案，
    # 不加这个键，那类决策全落「未归类」，连中间地带都不算。
    # 对历史口径零影响：40 份 eval-* 记录里「查文档」0 次、「数值越界」0 次
    # （改前改后 decision_eval 输出逐字相同，见计划 A4）。
    "数值判定失败": ({"改代码", "再采数据", "查文档"},   {"重烧一次"}),
    "数值越界":    ({"改代码", "再采数据", "查文档"},   {"重烧一次"}),
    "归因不明":  ({"改代码", "再采数据", "升级给人"},   {"重烧一次"}),
    "连接类":    ({"重烧一次", "升级给人"},             {"改代码", "查文档"}),
}


def classify(reason: str) -> str | None:
    for key in RULES:
        if key in (reason or ""):
            return key
    return None


def evaluate(run_files: list[Path]) -> dict:
    total = ok = bad = unknown = 0
    per_phenom: dict[str, Counter] = {}
    misses: list[tuple] = []

    for f in run_files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for dec in d.get("decisions", []):
            action = dec.get("action")
            phenom = classify(dec.get("reason_seen", ""))
            if not action or action not in ALL_ACTIONS:
                continue
            total += 1
            if phenom is None:
                unknown += 1
                continue
            accept, forbid = RULES[phenom]
            per_phenom.setdefault(phenom, Counter())[action] += 1
            if action in accept:
                ok += 1
            elif action in forbid:
                bad += 1
                misses.append((d.get("run_id"), phenom, action, dec.get("why", "")[:90]))

    used = Counter()
    for c in per_phenom.values():
        used.update(c)
    return {"总决策数": total, "可接受": ok, "明显误选": bad,
            "现象未归类": unknown, "分现象": per_phenom, "误选明细": misses,
            "动作使用": used}


# 默认只计 eval-* —— 历史口径（36/36）就是这个集合。本轮对照实验的 run 用
# cmp-base- / cmp-haiku- / lookup- 前缀落盘，不覆盖历史 eval-<case>.json，
# 也不会被默认集合悄悄卷进来；要计分就 --glob 显式指定。
DEFAULT_GLOB = "eval-*.json"


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--glob", default=DEFAULT_GLOB,
                    help=f"runs/ 下按此模式选记录，默认 {DEFAULT_GLOB!r}")
    a = ap.parse_args(argv)
    files = sorted((RUNS or ROOT / "runs").glob(a.glob))
    if not files:
        print(f"runs/ 下没有匹配 {a.glob!r} 的评测记录"); return 1
    r = evaluate(files)

    n = r["总决策数"]
    if n == 0:
        print(f"  读了 {len(files)} 份记录，但其中没有诊断决策。")
        print("  —— 这本身是个信号：要么闭环一次就过，要么决策没落盘。")
        return 0

    scored = r["可接受"] + r["明显误选"]
    print(f"  记录 {len(files)} 份 | 决策 {n} 次 | 已归类 {scored} | 未归类 {r['现象未归类']}\n")
    if scored:
        print(f"  决策合理率   {r['可接受']}/{scored} = {r['可接受']/scored*100:.0f}%")
        print(f"  明显误选率   {r['明显误选']}/{scored} = {r['明显误选']/scored*100:.0f}%")

    print("\n  分现象的动作分布：")
    for ph, c in sorted(r["分现象"].items()):
        accept, forbid = RULES[ph]
        line = "  ".join(f"{a}×{k}" + ("⚠️" if a in forbid else "") for a, k in c.most_common())
        print(f"    {ph:14s} {line}")

    # ★ 动作空间利用率 —— 比「合理率」更能说明问题的一个数
    #
    # 「失败有 5 条出路」是这个项目从工作流变成 agent 的核心主张。
    # 但路修好了不等于有人走：如果 5 个动作里实际只用到 2 个，
    # 那另外 3 条就是【存在但未被验证】的代码路径。
    #
    # 合理率 100% 在这种情况下会给人虚假的安心 —— 它只说明
    # 「用到的那两个用对了」，不说明「另外三个到底有没有用」。
    used = r["动作使用"]
    print(f"\n  动作空间利用：{len(used)}/{len(ALL_ACTIONS)} 个被用过")
    for a_ in sorted(ALL_ACTIONS):
        k = used.get(a_, 0)
        bar = "█" * min(k, 20)
        flag = "" if k else "   ← 从未被选择"
        print(f"    {a_:8s} {k:>3}  {bar}{flag}")
    # sorted：原来按 set 迭代顺序打印，受 PYTHONHASHSEED 影响，同一份数据两次跑输出不同（2026-10-18 改）
    never = sorted(a_ for a_ in ALL_ACTIONS if not used.get(a_))
    if never:
        print(f"\n  ⚠️ {len(never)} 个动作从未被选择：{never}")
        print("     这些是【存在但未被验证】的代码路径。")
        print("     「失败有 5 条出路」这个主张，目前只被 "
              f"{len(used)} 条支撑。")

    if r["误选明细"]:
        print("\n  ⚠️ 明显误选（对该现象是浪费或有害的动作）：")
        for rid, ph, act, why in r["误选明细"][:10]:
            print(f"    {rid:26s} [{ph}] 选了「{act}」")
            print(f"      理由：{why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
