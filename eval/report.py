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
    done = [r for r in results if r.get("outcome")]
    if not done:
        return {}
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
    }


def pct(a: int, b: int) -> str:
    return f"{a}/{b} = {a/b*100:.0f}%" if b else "—"


def render(m: dict, title: str, md: bool = False) -> str:
    if not m:
        return "（没有可用结果）"
    L = []
    h = "## " if md else ""
    L.append(f"{h}{title}")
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
    if m["失败明细"]:
        L.append("")
        L.append("### 未达预期的 case" if md else "  未达预期：")
        for f in m["失败明细"]:
            L.append(f"- `{f['case']}`：得到 {f['outcome']}，期望 {f['expect']}" if md
                     else f"    {f['case']:24} {f['outcome']} (期望 {f['expect']})")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--compare", action="store_true", help="对比最近两次")
    ap.add_argument("--md", action="store_true", help="输出 markdown")
    ap.add_argument("--file", help="指定结果文件")
    a = ap.parse_args()

    files = sorted(glob.glob(str(RESULTS / "*.json")), key=os.path.getmtime, reverse=True)
    files = [f for f in files if len(load(f).get("results", [])) >= 5]   # 跳过试水
    if not files:
        print("没有可用的评测结果"); return 1

    if a.file:
        d = load(a.file)
        print(render(metrics(d["results"]), f"评测 {d['session']}", a.md)); return 0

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
