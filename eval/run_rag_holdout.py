"""在 held-out 集上跑检索，并与调参集对比 —— 差距就是过拟合的量。

    .venv/bin/python eval/run_rag_holdout.py

主指标跟生产开关 docs_rag.MULTI_QUERY 走（默认关 = 单 query search；
开 = search_multi，变体读 eval/query_variants.json），另一种作对照 —— 口径同 run_rag_eval。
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
from eval.run_rag_eval import first_hit_rank, missing_variants, mode_name, prod_multi, retrieve   # noqa: E402


def score(cases, chunks, k=5, multi=False):
    gaps = {c.id: c.must for c in cases
            if not any(any(m in x["text"] for m in c.must) for x in chunks)}
    live = [c for c in cases if c.id not in gaps]
    ranks = [first_hit_rank(retrieve(c.id, c.query, k, multi), c.must) for c in live]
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

    miss = missing_variants([(c.id, c.query) for c in (*TUNED, *HELD_OUT)])
    if miss:
        print(f"❌ {len(miss)} 道没有可用变体：{miss}\n   先跑 eval/gen_query_variants.py")
        return 2
    P = prod_multi()
    alt = mode_name(not P)
    print(f"生产路径：{mode_name(P)}（docs_rag.MULTI_QUERY={P}）；对照：{alt}\n")
    t = score(TUNED, chunks, multi=P)
    h = score(HELD_OUT, chunks, multi=P)
    t1 = score(TUNED, chunks, multi=not P)
    h1 = score(HELD_OUT, chunks, multi=not P)

    if h["gaps"]:
        print("⚠️ held-out 里这些事实串语料未覆盖，已剔除（是语料问题，不是检索问题）：")
        for k, v in h["gaps"].items():
            print(f"     {k}: {v}")
        print()

    print(f"  held-out 明细（{mode_name(P)}；括号里是{alt}）：")
    for (cid, r), (_, r1) in zip(h["detail"], h1["detail"]):
        mark = "✅" if r and r <= 3 else ("🔸" if r else "❌")
        print(f"    {mark} {cid:16s} rank={r or '未命中'}" + (f"  （{r1 or '未命中'}）" if r != r1 else ""))

    def pct(a, b): return f"{a}/{b} = {a/b*100:.0f}%" if b else "—"
    print(f"\n{'':22s}{'调参集':>12s}{'held-out':>14s}{'差距':>10s}")
    for label, key in (("Hit@1", "hit1"), ("Hit@3", "hit3")):
        tp, hp = t[key]/t["n"]*100, h[key]/h["n"]*100
        print(f"  {label:20s}{pct(t[key],t['n']):>12s}{pct(h[key],h['n']):>14s}{hp-tp:>+9.0f}pt")
    print(f"  {'MRR':20s}{t['mrr']:>12.3f}{h['mrr']:>14.3f}{h['mrr']-t['mrr']:>+10.3f}")

    print(f"\n  {alt} 对照：调参集 Hit@1 {t1['hit1']}/{t1['n']}  MRR {t1['mrr']:.3f}   "
          f"held-out Hit@1 {h1['hit1']}/{h1['n']}  MRR {h1['mrr']:.3f}")
    print(f"  ★ {alt} − 生产：调参集 Hit@1 {t1['hit1'] - t['hit1']:+d}，"
          f"held-out Hit@1 {h1['hit1'] - h['hit1']:+d}")

    drop = t["hit1"]/t["n"] - h["hit1"]/h["n"]
    print()
    if drop <= 0.10:
        print(f"  ✅ Hit@1 差距 {drop*100:.0f}pt —— 权重没有明显过拟合到调参集")
    else:
        print(f"  ⚠️ Hit@1 掉了 {drop*100:.0f}pt —— 调参集上的成绩有虚高成分，"
              f"对外应报 held-out 的数字")

    out = ROOT / "eval" / "results" / f"rag-holdout-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"生产路径": mode_name(P), "tuned": t, "holdout": h,
                               f"tuned_{alt}": t1, f"holdout_{alt}": h1,
                               "weights": {"vec": docs_rag.VEC_WEIGHT, "kw": docs_rag.KW_WEIGHT}},
                              ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"  → {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
