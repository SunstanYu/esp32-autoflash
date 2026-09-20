"""在 held-out 集上跑检索，并与调参集对比 —— 差距就是过拟合的量。

    .venv/bin/python eval/run_rag_holdout.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                  # noqa: E402
from eval.rag_corpus import CASES as TUNED       # noqa: E402
from eval.rag_holdout import CASES as HELD_OUT   # noqa: E402
from eval.run_rag_eval import check_coverage, first_hit_rank   # noqa: E402


def score(cases, chunks, k=5):
    gaps = {c.id: c.must for c in cases
            if not any(any(m in x["text"] for m in c.must) for x in chunks)}
    live = [c for c in cases if c.id not in gaps]
    ranks = [first_hit_rank(docs_rag.search(c.query, k=k), c.must) for c in live]
    n = len(live)
    return {
        "n": n, "gaps": gaps,
        "hit1": sum(1 for r in ranks if r == 1),
        "hit3": sum(1 for r in ranks if r and r <= 3),
        "mrr": round(sum(1.0 / r if r else 0.0 for r in ranks) / n, 3) if n else 0,
        "detail": [(c.id, r) for c, r in zip(live, ranks)],
    }


def main() -> int:
    chunks, _ = docs_rag._load()
    print(f"索引 {len(chunks)} 块 | 权重 VEC={docs_rag.VEC_WEIGHT} KW={docs_rag.KW_WEIGHT}\n")

    t = score(TUNED, chunks)
    h = score(HELD_OUT, chunks)

    if h["gaps"]:
        print("⚠️ held-out 里这些事实串语料未覆盖，已剔除（是语料问题，不是检索问题）：")
        for k, v in h["gaps"].items():
            print(f"     {k}: {v}")
        print()

    print("  held-out 明细：")
    for cid, r in h["detail"]:
        mark = "✅" if r and r <= 3 else ("🔸" if r else "❌")
        print(f"    {mark} {cid:16s} rank={r or '未命中'}")

    def pct(a, b): return f"{a}/{b} = {a/b*100:.0f}%" if b else "—"
    print(f"\n{'':22s}{'调参集':>12s}{'held-out':>14s}{'差距':>10s}")
    for label, key in (("Hit@1", "hit1"), ("Hit@3", "hit3")):
        tp, hp = t[key]/t["n"]*100, h[key]/h["n"]*100
        print(f"  {label:20s}{pct(t[key],t['n']):>12s}{pct(h[key],h['n']):>14s}{hp-tp:>+9.0f}pt")
    print(f"  {'MRR':20s}{t['mrr']:>12.3f}{h['mrr']:>14.3f}{h['mrr']-t['mrr']:>+10.3f}")

    drop = t["hit1"]/t["n"] - h["hit1"]/h["n"]
    print()
    if drop <= 0.10:
        print(f"  ✅ Hit@1 差距 {drop*100:.0f}pt —— 权重没有明显过拟合到调参集")
    else:
        print(f"  ⚠️ Hit@1 掉了 {drop*100:.0f}pt —— 调参集上的成绩有虚高成分，"
              f"对外应报 held-out 的数字")

    out = ROOT / "eval" / "results" / f"rag-holdout-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"tuned": t, "holdout": h,
                               "weights": {"vec": docs_rag.VEC_WEIGHT, "kw": docs_rag.KW_WEIGHT}},
                              ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"  → {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
