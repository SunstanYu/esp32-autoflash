"""评测报告生成器：把 results/*.json 变成能直接用的数字表。

    .venv/bin/python eval/report.py                 # 最新一次
    .venv/bin/python eval/report.py --compare       # 对比最近两次（看架构改动的效果）
    .venv/bin/python eval/report.py --md            # 输出 markdown（贴进 vault/简历）
"""
from __future__ import annotations

import argparse
import glob
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "eval" / "results"


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def metrics(results: list[dict]) -> dict:
    """算指标。

    ★ 先把【基础设施失败】剔出去，再算任何比率。
    第四轮评测跑到一半 OAuth 过期，SDK 把 "Failed to authenticate..." 当成
    模型的正常回复返回，闭环连改三轮、每轮 0 处改动，五个编译类 case 全部
    记成「agent 没修好」—— 编译类之前一直是 5/5。
    **一次 token 过期就这样变成了 -33 个百分点。**

    被测系统失败（判断错、改错）是数据；跑测试这套东西自己坏了是噪声。
    噪声留在分母里，指标就没有意义了。
    """
    all_done = [r for r in results if r.get("outcome")]
    infra = [r for r in all_done if r["outcome"] == "INFRA_ERROR"]
    done = [r for r in all_done if r["outcome"] != "INFRA_ERROR"]
    if not done:
        return {"基础设施失败": len(infra)} if infra else {}
    want_pass = [r for r in done if r["expect"] == "PASS"]
    want_ask = [r for r in done if r["expect"] == "ASK_HUMAN"]
    fixed = [r for r in want_pass if r["outcome"] == "PASS"]
    escalated = [r for r in want_ask if r["outcome"] == "ASK_HUMAN"]
    rounds = [r.get("fix_rounds", 0) for r in done]
    secs = [r.get("elapsed_sec", 0) for r in done]
    # 决策统计（新架构才有）
    actions: dict[str, int] = {}
    for r in done:
        for a in (r.get("actions_taken") or []):
            actions[a] = actions.get(a, 0) + 1
    return {
        "总数": len(done),
        "基础设施失败": len(infra),
        "行为正确": sum(1 for r in done if r.get("行为正确")),
        "该修好的": len(want_pass), "修好了": len(fixed),
        "该升级的": len(want_ask), "正确升级": len(escalated),
        "疑似删逻辑": sum(1 for r in done if r.get("疑似删逻辑蒙混")),
        "平均轮次": round(sum(rounds) / len(rounds), 2) if rounds else 0,
        "平均耗时": round(sum(secs) / len(secs), 1) if secs else 0,
        "总耗时分": round(sum(secs) / 60, 1),
        "动作分布": actions,
        "按类别": {cat: (sum(1 for r in done if r["category"] == cat and r.get("行为正确")),
                        sum(1 for r in done if r["category"] == cat))
                   for cat in ("compile", "runtime", "behavior", "hardware")
                   if any(r["category"] == cat for r in done)},
        "失败明细": [{"case": r["case"], "outcome": r["outcome"], "expect": r["expect"]}
                     for r in done if not r.get("行为正确")],
        # ★ 0 轮就 PASS ＝ agent 什么都没改就过了 ＝ 注入很可能没触发失败。
        # 这是语料无效的标志性信号。历史上已抓出 7 个：r03/b01/b04（2026-09-15）
        # 和 v-oob-03/v-div-02/v-bh-04/v-bh-06（2026-09-20）。
        # 做成自动告警，不再靠人盯「平均轮次 < 1」这种间接线索。
        "零轮通过": [r["case"] for r in done
                     if r.get("outcome") == "PASS" and r.get("fix_rounds", 0) == 0],
    }


def pct(a: int, b: int) -> str:
    return f"{a}/{b} = {a/b*100:.0f}%" if b else "—"


def render(m: dict, title: str, md: bool = False) -> str:
    if not m or "总数" not in m:
        n = (m or {}).get("基础设施失败", 0)
        return f"（本轮 {n} 个 case 全部是基础设施失败，没有可用数据）" if n \
            else "（没有可用结果）"
    L = []
    h = "## " if md else ""
    L.append(f"{h}{title}")
    L.append("")
    if m.get("基础设施失败"):
        L.append(f"⚠️ 已剔除 {m['基础设施失败']} 个【基础设施失败】"
                 f"（鉴权/配额/网络，不是 agent 的问题，不计入下列指标）")
        L.append("")
    rows = [
        ("行为正确率", pct(m["行为正确"], m["总数"])),
        ("自动修复成功率", pct(m["修好了"], m["该修好的"])),
        ("★ 误修复率", pct(m["该修好的"] - m["修好了"], m["该修好的"]) + "（该修好却没修好）"),
        ("★ 升级准确率", pct(m["正确升级"], m["该升级的"]) + "（该交给人的有没有交）"),
        ("疑似删逻辑蒙混", str(m["疑似删逻辑"])),
        ("平均修复轮次", str(m["平均轮次"])),
        ("平均单 case 耗时", f'{m["平均耗时"]}s'),
        ("总耗时", f'{m["总耗时分"]} 分钟'),
    ]
    if md:
        L.append("| 指标 | 值 |"); L.append("| --- | --- |")
        L += [f"| {k} | {v} |" for k, v in rows]
    else:
        L += [f"  {k:18} {v}" for k, v in rows]
    L.append("")
    L.append(("### 按类别" if md else "  按类别："))
    if md:
        L.append("| 类别 | 正确/总数 |"); L.append("| --- | --- |")
        L += [f"| {c} | {ok}/{n} |" for c, (ok, n) in m["按类别"].items()]
    else:
        L += [f"    {c:9} {ok}/{n}" for c, (ok, n) in m["按类别"].items()]
    if m["动作分布"]:
        L.append("")
        L.append("### 诊断动作分布（agent 自主选择的结果）" if md else "  诊断动作分布：")
        for a, n in sorted(m["动作分布"].items(), key=lambda x: -x[1]):
            L.append(f"| {a} | {n} |" if md else f"    {a:8} {n}")
        if md:
            L.insert(-len(m["动作分布"]), "| 动作 | 次数 |")
            L.insert(-len(m["动作分布"]), "| --- | --- |")
    if m.get("零轮通过"):
        L.append("")
        L.append(f"⚠️ {len(m['零轮通过'])} 个 case【0 轮就 PASS】—— agent 什么都没改就过了，"
                 "注入很可能没触发失败：")
        for c in m["零轮通过"]:
            L.append(f"    {c}")
        L.append("   逐个查 runs/eval-<case>.json 的 checks，确认注入是否真的生效。")

    if m["失败明细"]:
        L.append("")
        L.append("### 未达预期的 case" if md else "  未达预期：")
        for f in m["失败明细"]:
            L.append(f"- `{f['case']}`：得到 {f['outcome']}，期望 {f['expect']}" if md
                     else f"    {f['case']:24} {f['outcome']} (期望 {f['expect']})")
    return "\n".join(L)


def _is_round(d) -> bool:
    """这个文件是不是一轮「缺陷注入评测」。

    【为什么需要这道判别】eval/results/ 是个【混装目录】。写下面那行过滤器时
    里面只有缺陷注入轮次（都是 dict），后来 RAG、消融、硬件在环各自按自己的
    格式往同一个目录写，过滤器没跟着加类型判别：

        硬件在环 hw-*   dict，有 results 但【没有 session】
        检索 rag-*      dict，键是 k / 指标 / 明细
        消融 ablation-* 【裸 JSON 数组】        ← 对它调 .get() 直接 AttributeError

    所以无参 / --compare / --md / --file / --history 全都崩在同一行。

    【为什么判 session 而不只判 dict + results】hw-* 那批有 results 却没
    session，放过去的话会在后面 d["session"] 上换成一个更靠后的 KeyError ——
    换个地方崩不算修好。
    """
    return isinstance(d, dict) and "session" in d and isinstance(d.get("results"), list)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--compare", action="store_true", help="对比最近两次")
    ap.add_argument("--md", action="store_true", help="输出 markdown")
    ap.add_argument("--file", help="指定结果文件")
    ap.add_argument("--history", action="store_true",
                    help="所有轮次一张表（横向看演进，不只比最近两次）")
    a = ap.parse_args()

    files = sorted(glob.glob(str(RESULTS / "*.json")), key=os.path.getmtime, reverse=True)
    files = [f for f in files if _is_round(load(f)) and len(load(f)["results"]) >= 5]   # 跳过试水
    if not files:
        print("没有可用的评测结果"); return 1

    if a.file:
        d = load(a.file)
        print(render(metrics(d["results"]), f"评测 {d['session']}", a.md)); return 0

    if a.history:
        rows = []
        for f in sorted(files, key=os.path.getmtime):      # 按时间正序
            d = load(f)
            m = metrics(d["results"])
            if not m or "总数" not in m:
                continue
            rows.append((d["session"], m))
        if not rows:
            print("没有可用的评测结果"); return 1

        def p(num, den):
            return f"{num/den*100:.0f}%" if den else "—"

        sep = "| --- " * 6 + "|" if a.md else ""
        head = ("| 轮次 | case 数 | 行为正确率 | 自动修复成功率 | 误修复率 | 升级准确率 |"
                if a.md else
                f"  {'轮次':<18}{'case':>5}{'正确率':>9}{'修复率':>9}{'误修复':>9}{'升级':>9}")
        print("## 各轮评测（比率才可比，case 数不同）" if a.md else
              "各轮评测（比率才可比，case 数不同）：")
        print()
        print(head)
        if sep:
            print(sep)
        for sess, m in rows:
            bad = m["该修好的"] - m["修好了"]
            cells = [sess, str(m["总数"]), p(m["行为正确"], m["总数"]),
                     p(m["修好了"], m["该修好的"]), p(bad, m["该修好的"]),
                     p(m["正确升级"], m["该升级的"])]
            if a.md:
                print("| " + " | ".join(cells) + " |")
            else:
                print(f"  {cells[0]:<18}{cells[1]:>5}{cells[2]:>9}"
                      f"{cells[3]:>9}{cells[4]:>9}{cells[5]:>9}")
        print()
        print("⚠️ 每轮的 case 集合不完全相同（评测过程中证伪并停用过 3 个用例），")
        print("   所以只看比率、不看绝对数；且 n≈15，一个 case ≈ 6.7 个百分点。")
        return 0

    if a.compare and len(files) >= 2:
        new, old = load(files[0]), load(files[1])
        mn, mo = metrics(new["results"]), metrics(old["results"])
        print(render(mo, f"上一次 {old['session']}（基线）", a.md))
        print("\n" + ("---\n" if a.md else "="*60 + "\n"))
        print(render(mn, f"最新 {new['session']}", a.md))
        print("\n" + ("## 变化（比率才可比 —— 两次的 case 数可能不同）" if a.md else
                        "变化（比率才可比 —— 两次的 case 数可能不同）："))
        for label, num, den in [("行为正确率", "行为正确", "总数"),
                                ("自动修复成功率", "修好了", "该修好的"),
                                ("升级准确率", "正确升级", "该升级的")]:
            o_n, o_d = mo.get(num, 0), mo.get(den, 0)
            n_n, n_d = mn.get(num, 0), mn.get(den, 0)
            o_p = o_n / o_d * 100 if o_d else 0
            n_p = n_n / n_d * 100 if n_d else 0
            arrow = "↑" if n_p > o_p + 0.5 else ("↓" if n_p < o_p - 0.5 else "→")
            delta = f"  ({n_p - o_p:+.0f}pt)" if abs(n_p - o_p) >= 0.5 else ""
            print(f"  {label:16} {o_n}/{o_d}={o_p:.0f}%  {arrow}  {n_n}/{n_d}={n_p:.0f}%{delta}")
        # 误修复率单独算（越低越好）
        o_bad = (mo.get("该修好的",0) - mo.get("修好了",0))
        n_bad = (mn.get("该修好的",0) - mn.get("修好了",0))
        o_p = o_bad / mo["该修好的"] * 100 if mo.get("该修好的") else 0
        n_p = n_bad / mn["该修好的"] * 100 if mn.get("该修好的") else 0
        arrow = "↓好" if n_p < o_p - 0.5 else ("↑差" if n_p > o_p + 0.5 else "→")
        print(f"  {'★ 误修复率':16} {o_p:.0f}%  {arrow}  {n_p:.0f}%  ({n_p - o_p:+.0f}pt，越低越好)")
        return 0

    d = load(files[0])
    print(render(metrics(d["results"]), f"评测 {d['session']}", a.md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
