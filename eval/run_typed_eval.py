"""分类型检索评测 —— 看不同【提问方式】的表现差多少。

    .venv/bin/python eval/run_typed_eval.py

【为什么要分类型报】
原来 33 道全是「某外设的某配置寄存器」，而寄存器名是最容易命中的一类
（唯一、带下划线、全大写，关键词那一半几乎必中）。
一个 94% 的总分可能掩盖了「数值题只有 50%」这种事实。

**聚合指标会藏起结构性弱点。按类型拆开才看得见。**
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                   # noqa: E402
from eval.rag_corpus import CASES as REG18        # noqa: E402
from eval.rag_holdout import CASES as REG15       # noqa: E402
from eval.rag_typed import TYPED, SYMPTOM         # noqa: E402
from eval.run_rag_eval import first_hit_rank      # noqa: E402


def main() -> int:
    docs_rag._load()
    groups: dict[str, list] = {"register": list(REG18) + list(REG15)}
    for c in TYPED:
        groups.setdefault(c.kind, []).append(c)

    print(f"=== 分类型检索评测（索引 {docs_rag._tag()}）===\n")
    rows, total_n, total_h1, total_h3 = [], 0, 0, 0
    print(f"  {'类型':<12s}{'n':>4s}{'Hit@1':>9s}{'Hit@3':>9s}{'MRR':>8s}   失手的")
    for kind, cases in groups.items():
        ranks = [(c.id, first_hit_rank(docs_rag.search(c.query, k=5), c.must))
                 for c in cases]
        n = len(ranks)
        h1 = sum(1 for _, r in ranks if r == 1)
        h3 = sum(1 for _, r in ranks if r and r <= 3)
        mrr = sum(1 / r if r else 0 for _, r in ranks) / n
        miss = [i for i, r in ranks if not r or r > 3]
        rows.append({"类型": kind, "n": n, "Hit@1": h1, "Hit@3": h3,
                     "MRR": round(mrr, 3), "失手": miss,
                     "明细": {i: r for i, r in ranks}})
        total_n += n; total_h1 += h1; total_h3 += h3
        print(f"  {kind:<12s}{n:>4d}{f'{h1}/{n}':>9s}{f'{h3}/{n}':>9s}{mrr:>8.3f}   "
              f"{','.join(miss[:4]) if miss else '—'}")
    print(f"  {'─'*58}")
    print(f"  {'合计':<12s}{total_n:>4d}{f'{total_h1}/{total_n}':>9s}"
          f"{f'{total_h3}/{total_n}':>9s}"
          f"{'':>8s}   Hit@1 {total_h1/total_n*100:.0f}%  Hit@3 {total_h3/total_n*100:.0f}%")

    # 故障现象：检索层只能看分数（真正的拒答在生成层测）
    print(f"\n  ── 故障现象（手册不写这类，期望【低分 + 拒答】）──")
    sym = []
    for c in SYMPTOM:
        hits = docs_rag.search(c.query, k=5)
        top = hits[0]["score"] if hits else 0
        sym.append({"id": c.id, "top1": round(top, 3)})
        print(f"    {c.id:16s} top1 分数 {top:.3f}   {hits[0]['text'][:48].replace(chr(10),' ')}")
    ans_tops = []
    for kind, cases in groups.items():
        for c in cases:
            ans_tops.append(docs_rag.search(c.query, k=1)[0]["score"])
    lo = min(ans_tops)
    print(f"\n    可答题 top1 最低分：{lo:.3f}")
    print(f"    故障题 top1 最高分：{max(s['top1'] for s in sym):.3f}")
    print(f"    → {'仍然分不开（分数不是置信度，再次印证）' if max(s['top1'] for s in sym) > lo else '这次能用分数分开'}")

    p = ROOT / "eval" / "results" / f"typed-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps({"分类型": rows, "故障现象": sym},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
