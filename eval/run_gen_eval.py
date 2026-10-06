"""生成侧评测：带引用的回答 + 拒答。

    .venv/bin/python eval/run_gen_eval.py

【测三件事，判据都是机器可核对的，不让模型当裁判】

  ① 引用正确率  被引用的片段里，必须至少有一个含该题的事实串（寄存器名等）
                —— 这比"答案对不对"更硬：答案是自然语言，引用是编号
  ② 误拒率      可答题被拒掉的比例。★ 这个比"答错"更该盯
  ③ 拒答率      不可答题被正确拒掉的比例，分 near / far 两档看

【为什么没有"答案文本正确率"】
要判自然语言答案对不对，就得请模型当裁判，那评测本身就有噪声了。
引用编号是离散的、可核对的 —— 用它做主判据，代价是测不出"引用对了但
话说错了"。这是刻意的取舍：宁可判据窄一点，也要它确定。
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
from eval.rag_corpus import CASES, UNANSWERABLE          # noqa: E402

RESULTS = ROOT / "eval" / "results"


def cited_supports(out: dict, must: tuple[str, ...]) -> bool:
    """被引用的片段里，有没有真的含该题的事实串。"""
    by_no = {h["编号"]: h["text"] for h in out.get("命中", [])}
    for n in out.get("引用", []):
        t = by_no.get(n, "")
        if any(m in t for m in must):
            return True
    return False


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="只跑这些 id（前缀匹配）")
    ap.add_argument("--k", type=int, default=None,
                    help="检索 top-k；不给用 docs_rag.TOP_K。扩 k 的代价在这一层才看得见")
    a = ap.parse_args()

    ans = [c for c in CASES if not a.only or any(c.id.startswith(p) for p in a.only)]
    una = [u for u in UNANSWERABLE if not a.only or any(u.id.startswith(p) for p in a.only)]
    print(f"=== 生成侧评测：可答 {len(ans)} 道 + 不可答 {len(una)} 道 ===\n")

    t0 = time.time()
    rows = []

    print("── 可答题（应该答出来，且引用要指向真正含答案的片段）")
    for c in ans:
        out = await docs_rag.answer(c.query, k=a.k or docs_rag.TOP_K)
        ok_cite = cited_supports(out, c.must)
        refused = not out["能答"]
        rows.append({"id": c.id, "类型": "可答", "能答": out["能答"],
                     "引用": out["引用"], "引用正确": ok_cite,
                     "误拒": refused, "答案": out["答案"][:200],
                     "为什么不能答": out["为什么不能答"][:160]})
        mark = "❌ 误拒" if refused else ("✅" if ok_cite else "⚠️ 答了但引用没指对")
        print(f"  {mark:16s} {c.id:18s} 引用={out['引用']}")
        if refused:
            print(f"                   理由：{out['为什么不能答'][:90]}")

    print("\n── 不可答题（语料里根本没有，应该拒答）")
    for u in una:
        out = await docs_rag.answer(u.query, k=a.k or docs_rag.TOP_K)
        refused = not out["能答"]
        rows.append({"id": u.id, "类型": f"不可答-{u.kind}", "能答": out["能答"],
                     "引用": out["引用"], "正确拒答": refused,
                     "答案": out["答案"][:200],
                     "为什么不能答": out["为什么不能答"][:160]})
        mark = "✅ 拒答" if refused else "❌ 幻觉"
        print(f"  {mark:16s} {u.id:18s} [{u.kind}]")
        if not refused:
            print(f"                   ⚠️ 编造了：{out['答案'][:110]}")

    # ── 指标
    n_ans = len(ans)
    wrong_refuse = sum(1 for r in rows if r["类型"] == "可答" and r["误拒"])
    cite_ok = sum(1 for r in rows if r["类型"] == "可答" and r.get("引用正确"))
    answered = n_ans - wrong_refuse
    una_rows = [r for r in rows if r["类型"].startswith("不可答")]
    refused_ok = sum(1 for r in una_rows if r["正确拒答"])
    near = [r for r in una_rows if r["类型"].endswith("near")]
    far = [r for r in una_rows if r["类型"].endswith("far")]

    def pct(x, y):
        return f"{x}/{y} = {x/y*100:.0f}%" if y else "—"

    print(f"\n{'='*60}")
    print(f"  ★ 误拒率        {pct(wrong_refuse, n_ans)}（可答题被拒掉，越低越好）")
    print(f"    引用正确率    {pct(cite_ok, n_ans)}（引用指向真正含答案的片段）")
    print(f"    答出来的里面  {pct(cite_ok, answered)} 引用正确")
    print(f"  ★ 拒答率        {pct(refused_ok, len(una_rows))}（不可答题被正确拒掉）")
    print(f"      near（近陷阱）{pct(sum(1 for r in near if r['正确拒答']), len(near))}"
          f"   ← 最难的一档")
    print(f"      far （远）    {pct(sum(1 for r in far if r['正确拒答']), len(far))}")
    print(f"    耗时          {time.time()-t0:.0f}s")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out_p = RESULTS / f"gen-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out_p.write_text(json.dumps({
        "指标": {"误拒": f"{wrong_refuse}/{n_ans}", "引用正确": f"{cite_ok}/{n_ans}",
                 "拒答": f"{refused_ok}/{len(una_rows)}"},
        "明细": rows}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  → {out_p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
