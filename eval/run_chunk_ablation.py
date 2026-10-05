"""分块策略消融：续片补标题 × MAX_CHARS 扫描。

    .venv/bin/python eval/run_chunk_ablation.py

【要验两件事】

① 给硬切的续片补回章节标题，有没有用？
   实测 2154 块里【一半】是长章节等宽切出来的续片，而续片不知道自己
   属于哪一节 —— 向量里没有章节信息，断点还常在句子中间。
   补标题是三种修法里最便宜的（另两个：递归降级切、加 overlap）。

② MAX_CHARS=1500 到底是不是最优？
   上一轮消融只比了 1500 vs 1000（1000 更差），所以留了 1500。
   但"A 比 B 好"不等于"A 最优" —— 这次把 1000/1500/2000/3000 都扫一遍。

两者交叉 = 8 格。MiniLM 建索引只要几秒，全跑几分钟。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SIZES = [1000, 1500, 2000, 3000]
HEADERS = [False, True]


def run(max_chars: int, header: bool) -> dict:
    os.environ["ESP_EMBED_MODEL"] = "sentence-transformers/all-MiniLM-L6-v2"
    os.environ["ESP_MAX_CHARS"] = str(max_chars)
    os.environ["ESP_CHUNK_HEADER"] = "1" if header else "0"
    for m in ("docs_rag", "eval.rag_corpus", "eval.rag_holdout", "eval.run_rag_eval",
              "eval.run_embed_ablation"):
        sys.modules.pop(m, None)
    import docs_rag                                      # noqa: E402
    from eval.rag_corpus import CASES                    # noqa: E402
    from eval.rag_holdout import CASES as HOLD           # noqa: E402
    from eval.run_rag_eval import first_hit_rank         # noqa: E402

    t0 = time.time()
    docs_rag.build_index(force=not docs_rag._index_json().exists())
    chunks, _ = docs_rag._load()
    build_s = time.time() - t0

    def score(cases):
        ranks = [first_hit_rank(docs_rag.search(c.query, k=5), c.must) for c in cases]
        n = len(ranks)
        return {"n": n, "Hit@1": sum(1 for r in ranks if r == 1),
                "Hit@3": sum(1 for r in ranks if r and r <= 3),
                "MRR": round(sum(1 / r if r else 0 for r in ranks) / n, 3)}

    return {"MAX_CHARS": max_chars, "补标题": header, "块数": len(chunks),
            "建索引秒": round(build_s, 1),
            "tuned": score(CASES), "holdout": score(HOLD)}


def main() -> int:
    rows = []
    for mc in SIZES:
        for hd in HEADERS:
            r = run(mc, hd)
            rows.append(r)
            t, h = r["tuned"], r["holdout"]
            print(f"  MAX_CHARS={mc:<5d} 补标题={'是' if hd else '否'}  "
                  f"块 {r['块数']:<5d}  tuned {t['Hit@1']:2d}/{t['n']} (MRR {t['MRR']})  "
                  f"holdout {h['Hit@1']:2d}/{h['n']} (MRR {h['MRR']})")

    print(f"\n{'='*72}\n  Hit@1 交叉表（tuned / holdout，合计 33 道）")
    print(f"  {'MAX_CHARS':<12s}{'不补标题':<16s}{'补标题':<16s}{'差值':<10s}")
    for mc in SIZES:
        a = next(r for r in rows if r["MAX_CHARS"] == mc and not r["补标题"])
        b = next(r for r in rows if r["MAX_CHARS"] == mc and r["补标题"])
        sa = a["tuned"]["Hit@1"] + a["holdout"]["Hit@1"]
        sb = b["tuned"]["Hit@1"] + b["holdout"]["Hit@1"]
        print(f"  {mc:<12d}{sa}/33{'':<11s}{sb}/33{'':<11s}{sb-sa:+d}")

    best = max(rows, key=lambda r: (r["tuned"]["Hit@1"] + r["holdout"]["Hit@1"],
                                    r["tuned"]["MRR"] + r["holdout"]["MRR"]))
    print(f"\n  最优：MAX_CHARS={best['MAX_CHARS']} 补标题={'是' if best['补标题'] else '否'}"
          f"  合计 {best['tuned']['Hit@1']+best['holdout']['Hit@1']}/33")

    p = ROOT / "eval" / "results" / f"chunkabl-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
