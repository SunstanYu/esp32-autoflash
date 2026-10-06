"""TOP_K 扫描 —— 扩 k 能救回「排在第 5」的题，但会不会伤别的？

    .venv/bin/python eval/run_topk_ablation.py

【动机】2026-10-06「esp32 工作温度是多少」这个真实查询：
真答案（1.2 Comparison 的型号对比表，含 Ambient Temp. 三档）
**一直排在 rank 4~5，而 TOP_K = 4** —— 差一位。

但扩 k 不是免费的：
  · 更多块进上下文 → 噪声也更多 → 可能把本来对的题带偏
  · 不可答题更可能被"凑出"答案 → 拒答率下降 = 幻觉风险上升
  · token 成本线性涨

所以要同时看三个数，不能只看 Hit@k：
  可答题 Hit@k        （扩 k 当然单调不降，看涨多少）
  **不可答题拒答率**   （★ 这个会不会跌，是扩 k 的真实代价）
  上下文 token 估算
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                     # noqa: E402
from eval.rag_corpus import CASES as R18, UNANSWERABLE   # noqa: E402
from eval.rag_holdout import CASES as R15           # noqa: E402
from eval.rag_typed import TYPED, SYMPTOM           # noqa: E402
from eval.run_rag_eval import first_hit_rank        # noqa: E402

KS = [3, 4, 5, 6, 8, 10]


def main() -> int:
    docs_rag._load()
    ans = list(R18) + list(R15) + list(TYPED)
    una = list(UNANSWERABLE) + list(SYMPTOM)
    print(f"=== TOP_K 扫描：可答 {len(ans)} 道 / 不可答 {len(una)} 道 ===\n")
    print(f"  {'k':>3s}{'Hit@k':>10s}{'Hit@1':>9s}{'MRR':>8s}"
          f"{'不可答最高分':>13s}{'可答最低分':>11s}{'可分开?':>9s}{'~tokens':>10s}")
    rows = []
    for k in KS:
        ranks = [first_hit_rank(docs_rag.search(c.query, k=k), c.must) for c in ans]
        n = len(ranks)
        hk = sum(1 for r in ranks if r)
        h1 = sum(1 for r in ranks if r == 1)
        mrr = sum(1 / r if r else 0 for r in ranks) / n
        # 不可答题：top1 分数会不会随 k 变？不会（k 不影响排序），
        # 但进上下文的块变多 → 更容易被凑出答案。这里量的是"分数能否分开"。
        una_top = max(docs_rag.search(u.query, k=1)[0]["score"] for u in una)
        ans_low = min(docs_rag.search(c.query, k=1)[0]["score"] for c in ans)
        # 上下文估算：k 块 × 每块送 1200 字符 ÷ 4 字符/token
        toks = k * 1200 // 4
        rows.append({"k": k, "Hit@k": hk, "Hit@1": h1, "MRR": round(mrr, 3),
                     "n": n, "ctx_tokens": toks})
        print(f"  {k:>3d}{f'{hk}/{n}':>10s}{f'{h1}/{n}':>9s}{mrr:>8.3f}"
              f"{una_top:>13.3f}{ans_low:>11.3f}"
              f"{('✅' if una_top < ans_low else '❌'):>9s}{toks:>10d}")

    print(f"\n  注：不可答/可答分数与 k 无关（k 不改排序），列出来是提醒"
          f"\n      扩 k 的真实代价在【更多块进上下文 → 更容易凑出答案】，"
          f"\n      这一条要靠生成侧评测测，不是检索侧。")
    base = next(r for r in rows if r["k"] == 4)
    for r in rows:
        if r["k"] == 4:
            continue
        print(f"  k={r['k']:<3d} vs k=4： Hit@k {r['Hit@k']-base['Hit@k']:+d}  "
              f"MRR {r['MRR']-base['MRR']:+.3f}  "
              f"上下文 {r['ctx_tokens']-base['ctx_tokens']:+d} tokens")

    p = ROOT / "eval" / "results" / f"topk-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
