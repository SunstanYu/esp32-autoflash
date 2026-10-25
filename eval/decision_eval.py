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

# ★ 2026-10-25：从 5 个补到 7 个。「查板子」「问人」是 diagnose.ACTIONS 里真实存在的
# 动作（2026-09-20 / 09-21 加的），这张表却一直停在五个 —— 于是它们走进下面
# `action not in ALL_ACTIONS` 那条 continue 被【静默丢弃】，既不计分也不报数。
# 模型路由对照实验里 haiku 组 36 个决策有 6 个（17%）就这么消失了，
# 而两组的「决策合理率」都显示 100%。
# 不从 diagnose 导入：那会把 SDK 拖进这个本该离线免费的工具。改用契约测试防漂移
# （tests/test_lookup_route.py ①）。
# 对历史口径零影响：40 份 eval-* 的 39 个决策里，查板子 0 次、问人 0 次。
ALL_ACTIONS = {"改代码", "再采数据", "查文档", "重烧一次", "升级给人", "查板子", "问人"}

# 按「判定层给出的现象」分类，而不是按 case id —— 现象才是决策的输入
RULES = {
    # 现象关键词          可接受                        明显误选
    "编译失败":  ({"改代码", "查文档"},        {"重烧一次", "再采数据", "查板子"}),
    "串口输出为空": ({"改代码", "再采数据", "重烧一次", "查板子"}, {"查文档"}),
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
    "归因不明":  ({"改代码", "再采数据", "升级给人", "查板子"}, {"重烧一次"}),
    "连接类":    ({"重烧一次", "升级给人"},             {"改代码", "查文档"}),
}

# ★ 2026-10-25 「查板子」进了三行，依据只取 diagnose.ACTIONS 里它自己写的适用条件：
#   串口输出为空 → 可接受：原文点名「串口没有预期输出，但你不确定是代码没打、
#                   还是芯片根本没运行」，这就是它被加进来的那个场景
#   归因不明     → 可接受：原文「说不清链条哪一环断了」
#   编译失败     → 明显误选：编译都没过，板子上根本没有这一版二进制，观察它不可能
#                   提供任何信息；而 destructive 取证还要再花一次烧录预算
#   其余四行     → 不表态，落中间地带（计入总数、可见，但不计分）
#
# ★「问人」一行都没进，这是刻意的：它的适用条件是【过程性】的 ——
#   「判据和源码都看过了，但缺一个只有人才知道的信息」。同一个现象下，
#   第五轮问人合理、第一轮就问人是放弃，而按现象分类的规则分不出这两者。
#   硬塞进某一行就是在编判据。这类「绕路」交给下面的 per-run 指标去抓。


def classify(reason: str) -> str | None:
    for key in RULES:
        if key in (reason or ""):
            return key
    return None


def evaluate(run_files: list[Path]) -> dict:
    total = ok = bad = unknown = 0
    per_phenom: dict[str, Counter] = {}
    misses: list[tuple] = []
    offtable: Counter = Counter()      # ★ 表外动作：不再静默丢，计数并在报告里喊
    per_run: dict[str, int] = {}       # ★ run_id → 该 run 的决策次数（原始，不筛）
    spin: list[tuple] = []             # ★ 同一 run 内重复选的 (现象, 动作)

    for f in run_files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        rid = d.get("run_id") or f.stem
        decs = d.get("decisions", [])
        # 原始条数：这是「这一道题绕了几圈」的度量，不该被动作表筛掉。
        # 同一 run_id 出现在多个文件里（如 eval-r01-null-deref 还有一份
        # .pre-cost-20261017 存档副本）时取 max 而非相加 —— 同一个 run_id 就是
        # 同一次运行，相加会把存档副本算成多绕了一圈。
        # 注意只有这个 per-run 口径去重；上面 total/ok/bad 维持历史行为（会双计），
        # 动它就会改掉钉死的 36/36 基线。
        per_run[rid] = max(per_run.get(rid, 0), len(decs))
        seen: Counter = Counter()
        for dec in decs:
            action = dec.get("action")
            phenom = classify(dec.get("reason_seen", ""))
            if not action:
                continue
            if action not in ALL_ACTIONS:
                # 以前这里和「没有 action」共用一条 continue，于是真实存在但表上没有的
                # 动作被【静默】吃掉。现在它会出现在报告里，并提示动作表漂移了。
                offtable[action] += 1
                continue
            total += 1
            seen[(phenom, action)] += 1
            if phenom is None:
                unknown += 1
                continue
            accept, forbid = RULES[phenom]
            per_phenom.setdefault(phenom, Counter())[action] += 1
            if action in accept:
                ok += 1
            elif action in forbid:
                bad += 1
                misses.append((rid, phenom, action, dec.get("why", "")[:90]))
        for (ph, act), k in sorted(seen.items(), key=lambda kv: (-kv[1], str(kv[0]))):
            if k >= 2:
                spin.append((rid, ph or "(未归类)", act, k))

    used = Counter()
    for c in per_phenom.values():
        used.update(c)
    return {"总决策数": total, "可接受": ok, "明显误选": bad,
            "现象未归类": unknown, "分现象": per_phenom, "误选明细": misses,
            "动作使用": used,
            "表外动作": offtable, "每run决策数": per_run, "原地打转": spin}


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

    # ★ 表外动作先喊 —— 它说明这张表和 diagnose.ACTIONS 漂移了，
    #   而漂移期间那些决策是【完全不可见】的，比算错分更糟。
    if r["表外动作"]:
        tot = sum(r["表外动作"].values())
        print(f"  ⚠️ 表外动作 {tot} 次：{dict(r['表外动作'])}")
        print("     这些动作 diagnose 真的选了，但 ALL_ACTIONS 里没有 —— 未计分。")
        print("     去对一遍 diagnose.ACTIONS，把表补齐。\n")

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
        print(f"     「失败有 {len(ALL_ACTIONS)} 条出路」这个主张，目前只被 "
              f"{len(used)} 条支撑。")

    # ★ 按 run 看 —— 补上「判据是 per-decision」这个盲区
    #
    # 上面每个指标的分母都是【一次决策】。于是「再采数据 ×6」和「再采数据 ×1」
    # 得分完全一样 —— 前者是原地打转，后者是一次就对，而合理率把它们算成同一回事。
    # 模型路由对照实验栽在这里：haiku 组多了 33% 的决策轮次、一道题从 PASS 退化成
    # ASK_HUMAN，两组的合理率却都是 100%。
    # 所以这里换一个分母：【一次 run】。
    pr = r["每run决策数"]
    if pr:
        vals = sorted(pr.values())
        mid = vals[len(vals) // 2]
        mx = max(pr.items(), key=lambda kv: kv[1])
        dist = "  ".join(f"{k}次×{v}" for k, v in sorted(Counter(vals).items()))
        print(f"\n  按 run 看（决策次数越多 = 绕的圈越多）：")
        print(f"    {len(pr)} 个 run | 决策 {sum(vals)} 次 | "
              f"平均 {sum(vals)/len(vals):.2f}/run | 中位 {mid} | 最多 {mx[1]}（{mx[0]}）")
        print(f"    分布：{dist}")

    spin = r["原地打转"]
    if spin:
        print(f"\n  ⚠️ 原地打转：{len(spin)} 处（同一 run 内把同一「现象 + 动作」重复选）")
        print(f"     多余轮次合计 {sum(k - 1 for *_, k in spin)} 次 —— 每一次都真花了钱。")
        for rid, ph, act, k in spin[:10]:
            print(f"    {rid:26s} [{ph}] 「{act}」×{k}")

    if r["误选明细"]:
        print("\n  ⚠️ 明显误选（对该现象是浪费或有害的动作）：")
        for rid, ph, act, why in r["误选明细"][:10]:
            print(f"    {rid:26s} [{ph}] 选了「{act}」")
            print(f"      理由：{why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
