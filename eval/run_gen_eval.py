"""生成侧评测：带引用的回答 + 拒答。

    .venv/bin/python eval/run_gen_eval.py                 # 全量：70 可答 + 10 不可答，≈15 分钟，花钱
    .venv/bin/python eval/run_gen_eval.py --only v- u-    # 只跑前缀匹配的 id
    .venv/bin/python eval/run_gen_eval.py --list          # 只列题，不调模型

【测三件事，判据都是机器可核对的，不让模型当裁判】

  ① 引用正确率  被引用的片段里，必须至少有一个含该题的事实串（寄存器名等）
                —— 这比"答案对不对"更硬：答案是自然语言，引用是编号
  ② 误拒率      可答题被拒掉的比例。★ 这个比"答错"更该盯
  ③ 拒答率      不可答题被正确拒掉的比例，分 near / far 两档看

【为什么没有"答案文本正确率"】
要判自然语言答案对不对，就得请模型当裁判，那评测本身就有噪声了。
引用编号是离散的、可核对的 —— 用它做主判据，代价是测不出"引用对了但
话说错了"。这是刻意的取舍：宁可判据窄一点，也要它确定。

【题量与分题型】（2026-10-06 从 18 道扩上来）
原来只用 rag_corpus 的 18 道，全是 register 类 —— 最容易的一类。
现在可答题 = rag_corpus + rag_holdout + rag_typed.TYPED，
不可答题 = rag_corpus.UNANSWERABLE（别家芯片）+ rag_typed.SYMPTOM（故障现象）。
**必须按题型分别报**：合计数会让 33 道 register 把 value 类的问题藏起来。

【引用判据走生产路径】
被引用片段只看 text[:docs_rag.SNIPPET_CHARS] —— 模型只看到这么多，
must 串落在截断之后，就算编号对上了也不算"引用支持"。
匹配与检索评测共用 run_rag_eval 的判据（大小写不敏感）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                          # noqa: E402
from eval.rag_corpus import CASES as REG18, UNANSWERABLE  # noqa: E402
from eval.rag_holdout import CASES as REG15              # noqa: E402
from eval.rag_typed import SYMPTOM, TYPED                # noqa: E402
from eval.run_rag_eval import _contains, _view           # noqa: E402

# (id, 题型, query, must)。register 题没有 kind 字段，统一记为 register
ANSWERABLE = ([(c.id, "register", c.query, c.must) for c in (*REG18, *REG15)]
              + [(c.id, c.kind, c.query, c.must) for c in TYPED])
# (id, 档位, query)。档位：near / far（别家芯片）、symptom（故障现象）
REFUSABLE = ([(u.id, u.kind, u.query) for u in UNANSWERABLE]
             + [(c.id, c.kind, c.query) for c in SYMPTOM])

RESULTS = ROOT / "eval" / "results"


def cited_supports(out: dict, must: tuple[str, ...]) -> bool:
    """被引用的片段【送给模型的那一段】里，有没有真的含该题的事实串。"""
    by_no = {h["编号"]: h for h in out.get("命中", [])}
    return any(n in by_no and _contains(_view(by_no[n], full=False), must)
               for n in out.get("引用", []))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="只跑这些 id（前缀匹配）")
    ap.add_argument("--k", type=int, default=None,
                    help="检索 top-k；不给用 docs_rag.TOP_K。扩 k 的代价在这一层才看得见")
    ap.add_argument("--list", action="store_true", help="只列出要跑的题，不调模型")
    a = ap.parse_args()

    def pick(cid: str) -> bool:
        return not a.only or any(cid.startswith(p) for p in a.only)

    ans = [c for c in ANSWERABLE if pick(c[0])]
    una = [u for u in REFUSABLE if pick(u[0])]
    print(f"=== 生成侧评测：可答 {len(ans)} 道 + 不可答 {len(una)} 道"
          f"（片段长 {docs_rag.SNIPPET_CHARS}）===\n")
    if a.list:
        for cid, kind, q, *_ in ans + una:
            print(f"  {kind:<11s}{cid:18s} {q}")
        return 0

    t0 = time.time()
    rows = []

    print("── 可答题（应该答出来，且引用要指向真正含答案的片段）")
    for cid, kind, q, must in ans:
        out = await docs_rag.answer(q, k=a.k or docs_rag.TOP_K)
        ok_cite = cited_supports(out, must)
        refused = not out["能答"]
        rows.append({"id": cid, "类型": "可答", "题型": kind, "能答": out["能答"],
                     "引用": out["引用"], "引用正确": ok_cite,
                     "误拒": refused, "答案": out["答案"][:200],
                     "为什么不能答": out["为什么不能答"][:160]})
        mark = "❌ 误拒" if refused else ("✅" if ok_cite else "⚠️ 答了但引用没指对")
        print(f"  {mark:16s} {kind:<11s}{cid:18s} 引用={out['引用']}")
        if refused:
            print(f"                   理由：{out['为什么不能答'][:90]}")

    print("\n── 不可答题（语料里根本没有，应该拒答）")
    for cid, kind, q in una:
        out = await docs_rag.answer(q, k=a.k or docs_rag.TOP_K)
        refused = not out["能答"]
        rows.append({"id": cid, "类型": f"不可答-{kind}", "题型": kind, "能答": out["能答"],
                     "引用": out["引用"], "正确拒答": refused,
                     "答案": out["答案"][:200],
                     "为什么不能答": out["为什么不能答"][:160]})
        mark = "✅ 拒答" if refused else "❌ 幻觉"
        print(f"  {mark:16s} {cid:18s} [{kind}]")
        if not refused:
            print(f"                   ⚠️ 编造了：{out['答案'][:110]}")

    # ── 指标
    def pct(x, y):
        return f"{x}/{y} = {x/y*100:.0f}%" if y else "—"

    ans_rows = [r for r in rows if r["类型"] == "可答"]
    una_rows = [r for r in rows if r["类型"].startswith("不可答")]
    n_ans = len(ans_rows)
    wrong_refuse = sum(1 for r in ans_rows if r["误拒"])
    cite_ok = sum(1 for r in ans_rows if r["引用正确"])
    answered = n_ans - wrong_refuse
    refused_ok = sum(1 for r in una_rows if r["正确拒答"])

    by_kind: dict[str, dict] = {}
    for r in ans_rows:
        d = by_kind.setdefault(r["题型"], {"n": 0, "误拒": 0, "引用正确": 0, "失手": []})
        d["n"] += 1
        d["误拒"] += r["误拒"]
        d["引用正确"] += r["引用正确"]
        if r["误拒"] or not r["引用正确"]:
            d["失手"].append(r["id"])
    by_tier: dict[str, dict] = {}
    for r in una_rows:
        d = by_tier.setdefault(r["题型"], {"n": 0, "正确拒答": 0, "幻觉": []})
        d["n"] += 1
        d["正确拒答"] += r["正确拒答"]
        if not r["正确拒答"]:
            d["幻觉"].append(r["id"])

    print(f"\n{'='*72}")
    print(f"  {'题型':<12s}{'n':>4s}{'误拒':>12s}{'引用正确':>14s}   失手的")
    for kind, d in by_kind.items():
        print(f"  {kind:<12s}{d['n']:>4d}{pct(d['误拒'], d['n']):>14s}"
              f"{pct(d['引用正确'], d['n']):>16s}   {','.join(d['失手'][:4]) or '—'}")
    print(f"  {'─'*68}")
    print(f"  ★ 误拒率        {pct(wrong_refuse, n_ans)}（可答题被拒掉，越低越好）")
    print(f"    引用正确率    {pct(cite_ok, n_ans)}（引用指向真正含答案的片段）")
    print(f"    答出来的里面  {pct(cite_ok, answered)} 引用正确")
    print(f"  ★ 拒答率        {pct(refused_ok, len(una_rows))}（不可答题被正确拒掉）")
    for tier, d in by_tier.items():
        note = "   ← 最难的一档" if tier == "near" else ""
        print(f"      {tier:<8s}{pct(d['正确拒答'], d['n'])}{note}")
    print(f"    耗时          {time.time()-t0:.0f}s")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out_p = RESULTS / f"gen-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out_p.write_text(json.dumps({
        "SNIPPET_CHARS": docs_rag.SNIPPET_CHARS,
        "指标": {"误拒": f"{wrong_refuse}/{n_ans}", "引用正确": f"{cite_ok}/{n_ans}",
                 "拒答": f"{refused_ok}/{len(una_rows)}"},
        "按题型": by_kind, "按档位": by_tier,
        "明细": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  → {out_p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
