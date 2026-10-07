"""多查询的合并规则消融 —— 同一份变体缓存，三种合并规则离线对比（2026-10-07）。

    .venv/bin/python eval/run_merge_ablation.py

【为什么】docs_rag.search_multi 现在是「各 query 取最高分再合并」。前提是不同 query 的分数
可比 —— 试水时不成立：v-max-current 单 query 排 3，多查询被功耗表挤到 7/8。
规则由用户定，这里只给数字。替代规则【只在本脚本里实现】，不改 docs_rag.py。

  ① max       生产现状：docs_rag.search_multi（直接调，不重写）
  ② reserve   原 query 保留前 k−(n−1) 名，其余每条变体各补它的第 1 名（重复则顺延补原 query），
              再按分数降序。注意 k=4、n=3 时原 query 只保留前 2 —— 单 query 排第 3 的也会被挤掉
  ③ rrf       倒数排名融合：Σ 1/(60 + rank_q)，每个 query 取前 RRF_DEPTH 名作候选

【口径】
  · 每种规则都直接产出 k=TOP_K（生产送给模型的那几块）。② 不满足「k=5 的前 4 = k=4」，
    所以不沿用 run_typed_eval 的 k=5 再截前缀，Hit@1 / Hit@3 / Hit@k 全在 k=TOP_K 的列表上算
  · 判据同 run_rag_eval：只看 text[:SNIPPET_CHARS]，大小写不敏感
  · 「最高分」= 返回的 k 块里混合分数的最大值 —— 就是 lookup 拿去和 LOW_SCORE 比的那个数。
    RRF 只决定选哪几块，分数仍报原混合分数
  · 两道追踪题另报「在前 20 里的排名」（② 不定义前 k 之外的排名，报 —）

【方差】变体只生成一次、定稿冻结；单题排名带着变体方差，结论按总数看，不按单题。
"""
from __future__ import annotations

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
from eval.run_rag_eval import first_hit_rank, missing_variants, variants_for   # noqa: E402

RRF_K = 60          # RRF 的标准常数
RRF_DEPTH = 20      # 每个 query 取多深做候选
TRACK = ("v-max-current", "v-ambient-temp")


def _key(h: dict) -> tuple[str, str]:
    return h["source"], h["text"]


def merge_max(qs: list[str], k: int) -> list[dict]:
    return docs_rag.search_multi(qs, k)


def merge_reserve(qs: list[str], k: int) -> list[dict]:
    orig = qs[0]
    others = list(dict.fromkeys(q for q in qs[1:] if q and q != orig))
    base = docs_rag.search(orig, k)                     # 原 query 的前 k，用于顺延补位
    keep = max(1, k - len(others))
    picked = {_key(h): h for h in base[:keep]}
    for q in others:
        for h in docs_rag.search(q, k):                 # 该变体的第 1 名；已选过就看它的下一名
            if _key(h) not in picked:
                picked[_key(h)] = h
                break
    for h in base[keep:]:                               # 不够 k 块就顺延补原 query
        if len(picked) >= k:
            break
        picked.setdefault(_key(h), h)
    return sorted(picked.values(), key=lambda h: -h["score"])[:k]


def merge_rrf(qs: list[str], k: int) -> list[dict]:
    fused: dict[tuple[str, str], float] = {}
    best: dict[tuple[str, str], dict] = {}
    for q in dict.fromkeys(x for x in qs if x):
        for r, h in enumerate(docs_rag.search(q, RRF_DEPTH), 1):
            key = _key(h)
            fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + r)
            if key not in best or h["score"] > best[key]["score"]:
                best[key] = h
    order = sorted(fused, key=lambda x: -fused[x])[:k]
    return [best[x] for x in order]


RULES = {"① max（现状）": merge_max, "② reserve": merge_reserve, "③ rrf": merge_rrf}


def main() -> int:
    k = docs_rag.TOP_K
    ans = ([(c.id, "register", c.query, c.must) for c in (*REG18, *REG15)]
           + [(c.id, c.kind, c.query, c.must) for c in TYPED])
    una = [(c.id, c.kind, c.query) for c in (*UNANSWERABLE, *SYMPTOM)]
    miss = missing_variants([(c[0], c[2]) for c in ans + una])
    if miss:
        print(f"❌ {len(miss)} 道没有可用变体：{miss}")
        return 2
    held = {c.id for c in REG15}
    tuned = {c.id for c in REG18}
    print(f"=== 合并规则消融：k={k}，70 可答 + 10 不可答，LOW_SCORE={docs_rag.LOW_SCORE} ===\n")

    def ranks_of(fn) -> dict[str, int | None]:
        return {cid: first_hit_rank(fn(cid, q), must) for cid, _, q, must in ans}

    single = lambda cid, q: docs_rag.search(q, k)                         # noqa: E731
    table = {"单 query（对照）": ranks_of(single)}
    for name, rule in RULES.items():
        table[name] = ranks_of(lambda cid, q, rule=rule: rule(variants_for(cid, q), k))

    def summ(r: dict) -> dict:
        h = lambda ids, n: sum(1 for i in ids if r[i] and r[i] <= n)     # noqa: E731
        ids = list(r)
        return {"Hit@1": h(ids, 1), "Hit@3": h(ids, 3), f"Hit@{k}": h(ids, k), "n": len(ids),
                "held-out Hit@1": h(held, 1), "调参集 Hit@1": h(tuned, 1)}

    res: dict = {}
    print(f"  {'规则':<16s}{'Hit@1':>8s}{'Hit@3':>8s}{f'Hit@{k}':>8s}{'held@1':>9s}{'调参@1':>9s}"
          f"   {'不可答 top1 均值':>14s}{'低于阈值':>8s}   " + "  ".join(TRACK))
    for name, r in table.items():
        s = summ(r)
        if name.startswith("单"):
            tops = {cid: docs_rag.search(q, k)[0]["score"] for cid, _, q in una}
            deep = {cid: first_hit_rank(docs_rag.search(q, 20), m) for cid, _, q, m in ans if cid in TRACK}
        else:
            rule = RULES[name]
            tops = {cid: max(h["score"] for h in rule(variants_for(cid, q), k)) for cid, _, q in una}
            deep = {cid: (None if rule is merge_reserve else
                          first_hit_rank(rule(variants_for(cid, q), 20), m))
                    for cid, _, q, m in ans if cid in TRACK}
        low = sum(1 for v in tops.values() if v < docs_rag.LOW_SCORE)
        res[name] = {**s, "不可答top1": {i: round(v, 3) for i, v in tops.items()},
                     "不可答低于LOW_SCORE": low,
                     "追踪题": {i: {f"top{k}内排名": r[i], "前20排名": deep[i]} for i in TRACK},
                     "明细": r}
        trk = "  ".join(f"{str(r[i] or '—'):>3s}/{str(deep[i] or '—'):>3s}" for i in TRACK)
        print(f"  {name:<16s}{s['Hit@1']:>5d}/70{s['Hit@3']:>5d}/70{s[f'Hit@{k}']:>5d}/70"
              f"{s['held-out Hit@1']:>6d}/15{s['调参集 Hit@1']:>6d}/18"
              f"   {sum(tops.values())/len(tops):>14.3f}{low:>5d}/10   {trk}")
    print(f"  （追踪题格式：top{k} 内排名 / 前 20 排名；② 不定义前 {k} 之外的排名）")

    print("\n  不可答 10 道 top1（= lookup 的「最高分」）")
    print(f"    {'id':<16s}{'档位':<9s}" + "".join(f"{n[:9]:>11s}" for n in res))
    for cid, kind, _ in una:
        vals = "".join(f"{res[n]['不可答top1'][cid]:>11.3f}" for n in res)
        print(f"    {cid:<16s}{kind:<9s}{vals}")

    print("\n  相对单 query 的逐题变化（Hit@1 得失）")
    base = table["单 query（对照）"]
    for name in RULES:
        r = table[name]
        gain = [i for i in r if r[i] == 1 and base[i] != 1]
        lose = [i for i in r if base[i] == 1 and r[i] != 1]
        out4 = [i for i in r if base[i] and not r[i]]
        res[name]["Hit@1得"], res[name]["Hit@1失"], res[name][f"掉出top{k}"] = gain, lose, out4
        print(f"    {name:<14s} 得 {len(gain)}：{gain}\n{'':20s}失 {len(lose)}：{lose}"
              f"\n{'':20s}单 query 在 top{k} 内、此规则掉出：{out4}")

    p = ROOT / "eval" / "results" / f"merge-ablation-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps({"k": k, "LOW_SCORE": docs_rag.LOW_SCORE, "RRF_K": RRF_K,
                             "RRF_DEPTH": RRF_DEPTH, "变体": "eval/query_variants.json（定稿）",
                             "规则": res}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
