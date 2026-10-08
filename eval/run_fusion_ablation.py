"""融合方式四格对照 —— 第三轮第 1 步：只测量，不改生产代码（2026-10-08）。

    .venv/bin/python eval/run_fusion_ablation.py

★ 结论（2026-10-08，用户裁决停在这一步、记负结果）：B/C/D 的 Hit@4 = 63/65/64，都低于
  现状 A 的 66；held-out Hit@1 都从 14 掉到 12；拒答用融合分或余弦都不到 7/10 —— 保留现状。
  结果 eval/results/fusion-ablation-20261008-024137.json，结论 fusion-ablation-20261008-note.json。

【四格】
    A  现状     加权和  VEC_WEIGHT×向量 + KW_WEIGHT×子串     ← 直接调 docs_rag.search，就是生产
    B  RRF      向量 + BM25
    C  RRF      向量 + BM25 + 子串
    D  加权和   向量 + BM25，两路各自 min-max 归一化后 VEC_WEIGHT/KW_WEIGHT 加权
       （权重沿用现状，不调；只为隔离「收益来自 BM25 分量还是来自 RRF」）

【口径】
    BM25 = eval/bm25_probe.BM25（k1=1.5, b=0.75，分词 bm25_probe.tok = [a-z0-9_]+ 含下划线），不另写一份。
    排名取前 20（probe 的 rank_of 只看前 5，算不出 Hit@20）。
    RRF k=60（probe 的默认值），不调。排名用稳定排序：同分按块序号升序（与 probe.rrf 一致）。
    判据 = run_rag_eval.first_hit_rank（只看 text[:SNIPPET_CHARS]，和 lookup 送出去的一样）。
    主指标 Hit@4 —— 对应 docs_rag.TOP_K = 4（lookup/answer 送给模型的块数）。
    A 必须复现 Hit@4 = 66/70，复现不了脚本直接失败（说明口径漂了，后面的数都不可信）。

【拒答标定】（交接文档 ①：数据决定「拒答用融合分」还是「拒答用余弦、排序用 RRF」）
    每格报：不可答 10 道（UNANSWERABLE 5 + SYMPTOM 5）top1 融合分的最高值，
            可答 70 道 top1 融合分的最低值，两者之间有没有间隔。
    同时报向量余弦下的同一对数（两种取法）：
        余弦max   = 全库最大余弦（与融合方式无关，「拒答用余弦」分叉的天然候选）
        余弦@top1 = 该格融合排第一那块的余弦
    A 另报误拒基线：70 道可答里 top1 < LOW_SCORE 的道数；正确拒答 = 不可答 top1 < LOW_SCORE。
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                          # noqa: E402
from eval.bm25_probe import BM25                         # noqa: E402
from eval.rag_corpus import CASES as R18, UNANSWERABLE   # noqa: E402
from eval.rag_holdout import CASES as R15                # noqa: E402
from eval.rag_typed import SYMPTOM, TYPED                # noqa: E402
from eval.run_rag_eval import first_hit_rank             # noqa: E402

RRF_K = 60
DEPTH = 20                       # Hit@20 = 召回上限
CELLS = ("A", "B", "C", "D")
DESC = {"A": "现状 加权和 向量+子串（docs_rag.search）",
        "B": "RRF 向量+BM25",
        "C": "RRF 向量+BM25+子串",
        "D": "加权和 向量+BM25（各自 min-max 归一化）"}
BASE_HIT4 = 66


def rrf(*score_lists, k: int = RRF_K) -> np.ndarray:
    """Σ 1/(k + rank)。rank 用稳定排序（同分按块序号），与 bm25_probe.rrf 同义。"""
    n = len(score_lists[0])
    out = np.zeros(n)
    for s in score_lists:
        order = np.argsort(-np.asarray(s, dtype=float), kind="stable")
        out[order] += 1.0 / (k + np.arange(1, n + 1))
    return out


def minmax(x: np.ndarray) -> np.ndarray:
    lo, hi = float(x.min()), float(x.max())
    return (x - lo) / (hi - lo) if hi > lo else np.zeros_like(x)


def top(scores: np.ndarray, d: int = DEPTH) -> list[int]:
    return list(np.argsort(-scores, kind="stable")[:d])


def main() -> int:
    chunks, vecs = docs_rag._load()
    t0 = time.time()
    bm = BM25([c["text"] for c in chunks])
    print(f"=== 融合四格（索引 {len(chunks)} 块，BM25 建索引 {time.time()-t0:.1f}s，"
          f"判据 text[:{docs_rag.SNIPPET_CHARS}]，RRF k={RRF_K}）===\n")

    def fused(q: str) -> tuple[dict, np.ndarray]:
        qv = docs_rag._model.encode([q], normalize_embeddings=True)[0]
        v = vecs @ qv
        b = np.asarray(bm.scores(q))
        s = np.asarray(docs_rag._kw_scores(chunks, docs_rag._keywords(q)))
        return {"A": docs_rag.VEC_WEIGHT * v + docs_rag.KW_WEIGHT * s,
                "B": rrf(v, b),
                "C": rrf(v, b, s),
                "D": docs_rag.VEC_WEIGHT * minmax(v) + docs_rag.KW_WEIGHT * minmax(b)}, v

    # 可答题：分题型（register = rag_corpus 18 + rag_holdout 15，其余按 TYPED.kind）
    answerable = [("register", c, "tuned") for c in R18] + [("register", c, "holdout") for c in R15] \
        + [(c.kind, c, "typed") for c in TYPED]
    rows = []
    a_mismatch = []
    for kind, c, src in answerable:
        sc, v = fused(c.query)
        row = {"id": c.id, "类型": kind, "集": src}
        # A 用生产函数本身取排名，同时核对公式版排名一致（不一致 = 本脚本口径漂了）
        prod = docs_rag.search(c.query, k=DEPTH)
        ra = first_hit_rank(prod, c.must)
        if [h["text"] for h in prod] != [chunks[i]["text"] for i in top(sc["A"])]:
            a_mismatch.append(c.id)
        for cell in CELLS:
            idx = top(sc[cell])
            r = ra if cell == "A" else first_hit_rank([chunks[i] for i in idx], c.must)
            row[cell] = {"rank": r, "top1": round(float(sc[cell][idx[0]]), 5),
                         "余弦@top1": round(float(v[idx[0]]), 4)}
        row["余弦max"] = round(float(v.max()), 4)
        rows.append(row)

    una = []
    for c in (*UNANSWERABLE, *SYMPTOM):
        sc, v = fused(c.query)
        row = {"id": c.id, "档位": c.kind, "余弦max": round(float(v.max()), 4)}
        for cell in CELLS:
            i0 = top(sc[cell], 1)[0]
            row[cell] = {"top1": round(float(sc[cell][i0]), 5), "余弦@top1": round(float(v[i0]), 4),
                         "top1块": chunks[i0]["text"][:60].replace("\n", " ")}
        una.append(row)

    def hits(rs, k): return sum(1 for r in rs if r and r <= k)

    out = {"参数": {"RRF_K": RRF_K, "BM25": {"k1": 1.5, "b": 0.75, "分词": "[a-z0-9_]+"},
                    "VEC_WEIGHT": docs_rag.VEC_WEIGHT, "KW_WEIGHT": docs_rag.KW_WEIGHT,
                    "LOW_SCORE": docs_rag.LOW_SCORE, "TOP_K": docs_rag.TOP_K,
                    "SNIPPET_CHARS": docs_rag.SNIPPET_CHARS, "D归一化": "每个 query 内对全库 min-max"},
           "格": DESC, "A公式与search排名不一致": a_mismatch, "汇总": {}, "分题型": {},
           "拒答标定": {}, "明细_可答": rows, "明细_不可答": una}

    print("  （held-out 15 道包含在 70 道里，不独立；非held = 去掉它的 55 道）")
    print(f"  {'格':<3s}{'Hit@1':>8s}{'Hit@4':>8s}{'Hit@20':>8s}{'held@1':>8s}{'held@4':>8s}"
          f"{'调参@1':>8s}{'调参@4':>8s}{'非held@1':>9s}{'非held@4':>9s}   说明")
    for cell in CELLS:
        rs = [r[cell]["rank"] for r in rows]
        ho = [r[cell]["rank"] for r in rows if r["集"] == "holdout"]
        tu = [r[cell]["rank"] for r in rows if r["集"] == "tuned"]
        n = len(rs)
        s = {"n": n, "Hit@1": hits(rs, 1), "Hit@4": hits(rs, 4), "Hit@20": hits(rs, DEPTH),
             "held-out@1": hits(ho, 1), "held-out@4": hits(ho, 4), "held-out_n": len(ho),
             "调参集@1": hits(tu, 1), "调参集@4": hits(tu, 4), "调参集_n": len(tu),
             # held-out 15 道包含在 70 道里，两条验收不独立 —— 另报不含 held-out 的 55 道
             "非held@1": hits(nh := [r[cell]["rank"] for r in rows if r["集"] != "holdout"], 1),
             "非held@4": hits(nh, 4), "非held_n": len(nh),
             "Hit@4失手": [r["id"] for r in rows if not (r[cell]["rank"] and r[cell]["rank"] <= 4)]}
        out["汇总"][cell] = s
        print(f"  {cell:<3s}{s['Hit@1']:>5d}/{n}{s['Hit@4']:>5d}/{n}{s['Hit@20']:>5d}/{n}"
              f"{s['held-out@1']:>5d}/{len(ho)}{s['held-out@4']:>5d}/{len(ho)}"
              f"{s['调参集@1']:>5d}/{len(tu)}{s['调参集@4']:>5d}/{len(tu)}"
              f"{s['非held@1']:>6d}/{s['非held_n']}{s['非held@4']:>6d}/{s['非held_n']}   {DESC[cell]}")

    if out["汇总"]["A"]["Hit@4"] != BASE_HIT4 or a_mismatch:
        print(f"\n❌ A 没复现基线（Hit@4 {out['汇总']['A']['Hit@4']} ≠ {BASE_HIT4}"
              f"，或公式与 search 排名不一致 {a_mismatch}）—— 口径漂了，不出结论")
        return 2

    kinds = list(dict.fromkeys(r["类型"] for r in rows))
    print(f"\n  分题型 Hit@1 / Hit@4")
    print(f"  {'类型':<12s}{'n':>4s}" + "".join(f"{c:>12s}" for c in CELLS))
    for kd in kinds:
        sub = [r for r in rows if r["类型"] == kd]
        out["分题型"][kd] = {c: {"Hit@1": hits([r[c]["rank"] for r in sub], 1),
                               "Hit@4": hits([r[c]["rank"] for r in sub], 4), "n": len(sub)}
                           for c in CELLS}
        print(f"  {kd:<12s}{len(sub):>4d}" + "".join(
            f"{out['分题型'][kd][c]['Hit@1']:>6d}/{out['分题型'][kd][c]['Hit@4']:<5d}" for c in CELLS))

    print(f"\n  拒答标定：不可答 10 道 top1 最高 vs 可答 70 道 top1 最低（间隔 > 0 才能用一个阈值分开）")
    print(f"  {'分数':<22s}{'不可答最高':>12s}{'可答最低':>12s}{'间隔':>10s}   不可答最高的那道 / 可答最低的那道")

    def sep(name, u_vals, a_vals):
        (ui, uv), (ai, av) = max(u_vals, key=lambda x: x[1]), min(a_vals, key=lambda x: x[1])
        out["拒答标定"][name] = {"不可答最高": uv, "不可答最高id": ui, "可答最低": av, "可答最低id": ai,
                              "间隔": round(av - uv, 5), "可分": av > uv}
        print(f"  {name:<22s}{uv:>12.5f}{av:>12.5f}{av-uv:>+10.5f}   {ui} / {ai}")

    for cell in CELLS:
        sep(f"{cell} 融合分", [(u["id"], u[cell]["top1"]) for u in una],
            [(r["id"], r[cell]["top1"]) for r in rows])
    for cell in CELLS:
        sep(f"{cell} 余弦@top1", [(u["id"], u[cell]["余弦@top1"]) for u in una],
            [(r["id"], r[cell]["余弦@top1"]) for r in rows])
    sep("余弦max（全库）", [(u["id"], u["余弦max"]) for u in una], [(r["id"], r["余弦max"]) for r in rows])

    # 操作性指标：阈值取「可答最低分」（= 零误拒），不可答里有几道落在它下面。
    # 各格量纲不同，比阈值本身没意义，比这个数有意义。只看故障现象 5 道另报（LOW_SCORE 当初按它标定）
    print(f"\n  零误拒阈值（= 可答 top1 最低）下能正确拒掉几道（全 10 道 / 其中故障现象 5 道）")
    sym_ids = {c.id for c in SYMPTOM}
    keys = [f"{c} 融合分" for c in CELLS] + [f"{c} 余弦@top1" for c in CELLS] + ["余弦max（全库）"]
    for name in keys:
        if name.startswith("余弦max"):
            get = lambda u: u["余弦max"]                                     # noqa: E731
        else:
            cell, kind = name.split(" ", 1)
            get = lambda u, c=cell, k=kind: u[c]["top1" if k == "融合分" else "余弦@top1"]  # noqa: E731
        th = out["拒答标定"][name]["可答最低"]
        ok_all = [u["id"] for u in una if get(u) < th]
        ok_sym = [i for i in ok_all if i in sym_ids]
        out["拒答标定"][name].update({"零误拒下正确拒答": len(ok_all), "零误拒下正确拒答id": ok_all,
                                     "其中故障现象": len(ok_sym)})
        print(f"  {name:<22s}{len(ok_all):>3d}/10   现象 {len(ok_sym)}/5   {ok_all}")

    print(f"\n  Hit@4 相对 A 的得失")
    a4 = {r["id"] for r in rows if r["A"]["rank"] and r["A"]["rank"] <= 4}
    for cell in "BCD":
        c4 = {r["id"] for r in rows if r[cell]["rank"] and r[cell]["rank"] <= 4}
        out["汇总"][cell]["Hit@4相对A"] = {"得": sorted(c4 - a4), "失": sorted(a4 - c4)}
        print(f"  {cell}  得 {sorted(c4 - a4)}  失 {sorted(a4 - c4)}")

    lo = docs_rag.LOW_SCORE
    fr = [r["id"] for r in rows if r["A"]["top1"] < lo]
    ok = [u["id"] for u in una if u["A"]["top1"] < lo]
    out["拒答标定"]["A 基线（LOW_SCORE）"] = {"误拒": len(fr), "误拒id": fr, "可答n": len(rows),
                                         "正确拒答": len(ok), "正确拒答id": ok, "不可答n": len(una)}
    print(f"\n  A 基线 @ LOW_SCORE={lo}：误拒 {len(fr)}/{len(rows)} {fr}；正确拒答 {len(ok)}/{len(una)}")
    for cell in "BCD":
        vals = sorted(r[cell]["top1"] for r in rows)
        out["拒答标定"][f"{cell} 可答top1分布"] = {"最小": vals[0], "中位": statistics.median(vals), "最大": vals[-1]}

    p = ROOT / "eval" / "results" / f"fusion-ablation-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
