"""BM25 实测 —— 把「为什么不用 BM25」从假设变成有数据的答案。

    .venv/bin/python eval/bm25_probe.py

【动机】规划会话一直这么解释「为什么不用 BM25」：
    「它要先分词，而 Interrupttypeselection 分词后得不到 interrupt，所以对不上」
**这是个从没验证过的假设。** 而这条线上已经有过一次教训：
「粘连词让 embedding 对不上」那个解释后来被证明是错的（WordPiece 能部分恢复子词）。

所以这里实测四格：
    bm25      纯 BM25（k1=1.5, b=0.75，IDF 从语料统计）
    substr    我们现在用的「关键词子串命中率」
    vec       纯向量
    hybrid-我们  0.75×向量 + 0.25×子串          ← 线上方案
    hybrid-RRF  向量 与 BM25 用 RRF 融合        ← 业界标准方案

★ 纯 Python，零依赖。分词用最朴素的 \\w+ 小写切分 —— 这正是「要先分词」
  这个假设的具体形态，用它才能量出粘连词的代价。
"""
from __future__ import annotations

import json
import math
import re
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                      # noqa: E402
from eval.rag_corpus import CASES as R18             # noqa: E402
from eval.rag_holdout import CASES as R15            # noqa: E402
from eval.rag_typed import TYPED                     # noqa: E402

K1, B = 1.5, 0.75
_TOK = re.compile(r"[a-z0-9_]+")


def tok(s: str) -> list[str]:
    """最朴素的分词：小写 + \\w+。粘连词在这里会变成一个没见过的长 token。"""
    return _TOK.findall(s.lower())


class BM25:
    def __init__(self, docs: list[str]):
        self.toks = [tok(d) for d in docs]
        self.N = len(docs)
        self.lens = [len(t) for t in self.toks]
        self.avgdl = sum(self.lens) / self.N
        df: Counter = Counter()
        for t in self.toks:
            df.update(set(t))
        # Lucene 版 IDF，保证非负
        self.idf = {w: math.log(1 + (self.N - n + 0.5) / (n + 0.5))
                    for w, n in df.items()}
        self.tf = [Counter(t) for t in self.toks]

    def scores(self, query: str) -> list[float]:
        out = [0.0] * self.N
        for w in tok(query):
            idf = self.idf.get(w)
            if idf is None:
                continue                              # 语料里没这个 token
            for i, tf in enumerate(self.tf):
                f = tf.get(w, 0)
                if not f:
                    continue
                denom = f + K1 * (1 - B + B * self.lens[i] / self.avgdl)
                out[i] += idf * (f * (K1 + 1) / denom)
        return out


def rank_of(scores, chunks, must) -> int | None:
    order = sorted(range(len(scores)), key=lambda i: -scores[i])[:5]
    for r, i in enumerate(order, 1):
        low = chunks[i]["text"][:docs_rag.SNIPPET_CHARS].lower()
        if any(m.lower() in low for m in must):
            return r
    return None


def rrf(*rank_lists, k: int = 60):
    """倒数排名融合：score(d) = Σ 1/(k + rank_i(d))。用排名，所以量纲无关。"""
    n = len(rank_lists[0])
    out = [0.0] * n
    for ranks in rank_lists:
        order = sorted(range(n), key=lambda i: -ranks[i])
        for pos, i in enumerate(order, 1):
            out[i] += 1.0 / (k + pos)
    return out


def main() -> int:
    chunks, vecs = docs_rag._load()
    docs = [c["text"] for c in chunks]
    print(f"=== BM25 实测（索引 {len(docs)} 块）===\n")
    t0 = time.time()
    bm = BM25(docs)
    print(f"  建 BM25 倒排：{time.time()-t0:.1f}s，词表 {len(bm.idf)} 个 token")

    # 先量「粘连词」这个假设本身
    glued = [w for w in bm.idf if len(w) >= 14 and "_" not in w and w.isalpha()]
    print(f"  词表里长度≥14 的纯字母 token（粘连词）：{len(glued)} 个")
    print(f"    例：{sorted(glued)[:4]}")
    for probe in ("interrupt", "interrupttypeselection"):
        print(f"    IDF({probe!r}) = {bm.idf.get(probe, '不在词表')}")

    cases = list(R18) + list(R15) + list(TYPED)
    rows: dict[str, list] = {k: [] for k in
                             ("bm25", "substr", "vec", "hybrid-我们", "hybrid-RRF")}
    for c in cases:
        q = c.query
        bs = bm.scores(q)
        qv = docs_rag._model.encode([q], normalize_embeddings=True)[0]
        vs = list(vecs @ qv)
        ss = list(docs_rag._kw_scores(chunks, docs_rag._keywords(q)))
        hs = [docs_rag.VEC_WEIGHT * v + docs_rag.KW_WEIGHT * s for v, s in zip(vs, ss)]
        rs = rrf(vs, bs)
        for name, sc in (("bm25", bs), ("substr", ss), ("vec", vs),
                         ("hybrid-我们", hs), ("hybrid-RRF", rs)):
            rows[name].append(rank_of(sc, chunks, c.must))

    n = len(cases)
    print(f"\n  {'方案':<14s}{'Hit@1':>9s}{'Hit@3':>9s}{'Hit@5':>9s}{'MRR':>8s}")
    for name, ranks in rows.items():
        h1 = sum(1 for r in ranks if r == 1)
        h3 = sum(1 for r in ranks if r and r <= 3)
        h5 = sum(1 for r in ranks if r)
        mrr = sum(1 / r if r else 0 for r in ranks) / n
        print(f"  {name:<14s}{f'{h1}/{n}':>9s}{f'{h3}/{n}':>9s}{f'{h5}/{n}':>9s}{mrr:>8.3f}")

    p = ROOT / "eval" / "results" / f"bm25-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(
        {"params": {"k1": K1, "b": B}, "n": n,
         "明细": {k: v for k, v in rows.items()}}, ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
