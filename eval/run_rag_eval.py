"""RAG 检索评测 —— 不需要板子、不需要模型鉴权，秒级跑完。

    .venv/bin/python eval/run_rag_eval.py            # 跑全部
    .venv/bin/python eval/run_rag_eval.py --k 10     # 换 top-k
    .venv/bin/python eval/run_rag_eval.py --md       # 输出 markdown

指标：
  Hit@1 / Hit@3 / Hit@5   —— 前 k 个块里有没有出现该问题的事实串
  MRR                     —— 第一个正确块排在第几（1/rank 的均值）
  语料覆盖                —— 事实串在全库里到底存不存在（跑之前先校验）

★ 「语料没覆盖」和「检索不准」必须分开报。前者要换文档/补文档，
   后者要改分块或换模型 —— 处置方式完全不同，混在一个数字里就没法行动了。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                      # noqa: E402
from eval.rag_corpus import CASES    # noqa: E402

RESULTS = ROOT / "eval" / "results"


def _contains(text: str, must: tuple[str, ...]) -> bool:
    """事实串匹配，【大小写不敏感】。

    ★ 2026-10-05 发现的判据缺陷：手册正文写 "Secure boot - permission control"，
    而大写的 "Secure Boot" 只出现在图注里。区分大小写时命中 4 块，
    不区分命中 9 块 —— f-secureboot 那道题因此被判成检索失败，
    **实际上是判据漏了**。

    寄存器名（GPIO_OUT_REG）本来就唯一，放宽大小写不会引入误判。
    """
    low = text.lower()
    return any(m.lower() in low for m in must)


def hit(chunks: list[dict], must: tuple[str, ...]) -> bool:
    return any(_contains(c["text"], must) for c in chunks)


def first_hit_rank(chunks: list[dict], must: tuple[str, ...]) -> int | None:
    for i, c in enumerate(chunks, 1):
        if _contains(c["text"], must):
            return i
    return None


def check_coverage(all_chunks: list[dict]) -> dict:
    """跑之前先确认：每个 must 在全库里到底存不存在。"""
    gaps = {}
    for case in CASES:
        n = sum(1 for c in all_chunks
                if any(m in c["text"] for m in case.must))
        if n == 0:
            gaps[case.id] = case.must
    return gaps


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--md", action="store_true")
    a = ap.parse_args()

    t0 = time.time()
    chunks, _ = docs_rag._load()
    print(f"索引：{len(chunks)} 块，加载 {time.time()-t0:.1f}s\n")

    gaps = check_coverage(chunks)
    if gaps:
        print("⚠️ 以下问题的事实串在语料里【根本不存在】，属于语料覆盖问题，")
        print("   不是检索问题，已从指标中剔除：")
        for cid, must in gaps.items():
            print(f"     {cid}: {must}")
        print()

    live = [c for c in CASES if c.id not in gaps]
    rows, ranks = [], []
    for case in live:
        hits = docs_rag.search(case.query, k=a.k)
        r = first_hit_rank(hits, case.must)
        ranks.append(1.0 / r if r else 0.0)
        rows.append({"id": case.id, "query": case.query,
                     "rank": r, "top_score": round(hits[0]["score"], 3) if hits else 0,
                     "top_source": hits[0]["source"] if hits else "",
                     "why": case.why})
        mark = "✅" if r and r <= 3 else ("🔸" if r else "❌")
        print(f"  {mark} {case.id:18s} rank={str(r or '未命中'):>6s}  "
              f"top={rows[-1]['top_score']:.2f}  {case.why}")

    n = len(live)
    m = {
        "总数": n,
        "语料未覆盖": len(gaps),
        "Hit@1": sum(1 for r in rows if r["rank"] == 1),
        "Hit@3": sum(1 for r in rows if r["rank"] and r["rank"] <= 3),
        f"Hit@{a.k}": sum(1 for r in rows if r["rank"]),
        "MRR": round(sum(ranks) / n, 3) if n else 0,
    }
    print()
    print(f"  Hit@1  {m['Hit@1']}/{n} = {m['Hit@1']/n*100:.0f}%")
    print(f"  Hit@3  {m['Hit@3']}/{n} = {m['Hit@3']/n*100:.0f}%")
    print(f"  Hit@{a.k}  {m[f'Hit@{a.k}']}/{n} = {m[f'Hit@{a.k}']/n*100:.0f}%")
    print(f"  MRR    {m['MRR']}")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"rag-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps({"k": a.k, "指标": m, "明细": rows,
                               "语料未覆盖": {k: list(v) for k, v in gaps.items()}},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
