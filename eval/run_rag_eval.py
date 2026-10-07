"""RAG 检索评测 —— 不需要板子、不需要模型鉴权，秒级跑完。

    .venv/bin/python eval/run_rag_eval.py            # 跑全部
    .venv/bin/python eval/run_rag_eval.py --k 10     # 换 top-k
    .venv/bin/python eval/run_rag_eval.py --md       # 输出 markdown

指标：
  Hit@1 / Hit@3 / Hit@5   —— 前 k 个块【送给模型的那一段】里有没有该问题的事实串
  Hit@1（全文视角）       —— 旧判据，查整块；只作对照
  MRR                     —— 第一个正确块排在第几（1/rank 的均值）
  语料覆盖                —— 事实串在全库里到底存不存在（跑之前先校验）

★ 判据必须走生产路径：只看 text[:docs_rag.SNIPPET_CHARS]。
   2026-10-06 的事故：评测查 chunk["text"] 全文，生产只送 text[:900]，
   「最大电流」的答案在第 1368 字符 —— 检索排 top1，被截掉了，评测却判命中。
   被测对象和生产路径不是同一个东西，跑一万道也测不出来。
   长度【只从 docs_rag 读】，不在这里写数字，结构上不可能漂移。
   生产视角和全文视角之差 = 「检索捞到了但送不到模型」的道数。

★ 多查询（2026-10-07）：主指标【跟生产开关 docs_rag.MULTI_QUERY 走】——
   关（默认，用户裁决：负结果不上线）= 单 query docs_rag.search；
   开 = docs_rag.search_multi，变体读 eval/query_variants.json（离线生成，见 gen_query_variants.py）。
   另一种作对照项，两个数都报。合并规则对比见 run_merge_ablation.py 和
   eval/results/merge-ablation-*-note.json。
   变体缺失或题目 query 已改而变体没重生成 → 直接失败，不静默退回单 query 冒充多查询。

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
VARIANTS = ROOT / "eval" / "query_variants.json"


def load_variants() -> dict:
    if VARIANTS.exists():
        return json.loads(VARIANTS.read_text(encoding="utf-8"))
    return {"_说明": "eval/gen_query_variants.py 生成；评测只读。id → {query, variants}",
            "variants": {}}


def variants_for(cid: str, query: str, store: dict | None = None) -> list[str] | None:
    """某道题的变体。缺失，或存的 query 和题目现在的 query 对不上 → None。"""
    store = store if store is not None else load_variants()
    v = store["variants"].get(cid)
    if not v or v["query"] != query:
        return None
    return v["variants"]


def missing_variants(cases: list[tuple[str, str]]) -> list[str]:
    """(id, query) 里没有可用变体的 id。评测开跑前先查，缺了就整体失败。"""
    store = load_variants()
    return [cid for cid, q in cases if variants_for(cid, q, store) is None]


def prod_multi() -> bool:
    """生产 lookup/answer 现在走不走多查询。评测主指标跟它，不自己另定。"""
    return bool(docs_rag.MULTI_QUERY)


def mode_name(multi: bool) -> str:
    return "多查询" if multi else "单query"


def retrieve(cid: str, query: str, k: int, multi: bool) -> list[dict]:
    """评测的检索入口。multi=True 走生产同款 search_multi，False 是单 query 对照。"""
    if not multi:
        return docs_rag.search(query, k=k)
    vs = variants_for(cid, query)
    if vs is None:
        raise KeyError(f"{cid} 没有可用变体（先跑 eval/gen_query_variants.py）")
    return docs_rag.search_multi(vs, k=k)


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


def _view(c: dict, full: bool) -> str:
    """判据看到的文本。默认 = 生产送给模型的那一段；full=True 是旧的全文视角。"""
    return c["text"] if full else c["text"][:docs_rag.SNIPPET_CHARS]


def hit(chunks: list[dict], must: tuple[str, ...], full: bool = False) -> bool:
    return any(_contains(_view(c, full), must) for c in chunks)


def first_hit_rank(chunks: list[dict], must: tuple[str, ...],
                   full: bool = False) -> int | None:
    for i, c in enumerate(chunks, 1):
        if _contains(_view(c, full), must):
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
    miss = missing_variants([(c.id, c.query) for c in live])
    if miss:
        print(f"❌ {len(miss)} 道没有可用变体：{miss}\n   先跑 eval/gen_query_variants.py")
        return 2

    P = prod_multi()
    alt = mode_name(not P)
    print(f"生产路径：{mode_name(P)}（docs_rag.MULTI_QUERY={P}）；对照：{alt}\n")
    rows, rr = [], {"prod": [], "alt": []}
    for case in live:
        hits = retrieve(case.id, case.query, a.k, multi=P)
        other = retrieve(case.id, case.query, a.k, multi=not P)
        r = first_hit_rank(hits, case.must)
        r_full = first_hit_rank(hits, case.must, full=True)
        r_alt = first_hit_rank(other, case.must)
        rr["prod"].append(1.0 / r if r else 0.0)
        rr["alt"].append(1.0 / r_alt if r_alt else 0.0)
        rows.append({"id": case.id, "query": case.query,
                     "rank": r, "rank_全文": r_full, f"rank_{alt}": r_alt,
                     "top_score": round(hits[0]["score"], 3) if hits else 0,
                     "top_source": hits[0]["source"] if hits else "",
                     "why": case.why})
        mark = "✅" if r and r <= 3 else ("🔸" if r else "❌")
        cut = "  ✂️ 全文命中但被截掉" if r != r_full else ""
        diff = f"  （{alt} {r_alt or '未命中'}）" if r != r_alt else ""
        print(f"  {mark} {case.id:18s} rank={str(r or '未命中'):>6s}  "
              f"top={rows[-1]['top_score']:.2f}  {case.why}{cut}{diff}")

    n = len(live)
    ra = f"rank_{alt}"
    m = {
        "总数": n,
        "语料未覆盖": len(gaps),
        "生产路径": mode_name(P),
        "Hit@1": sum(1 for r in rows if r["rank"] == 1),
        "Hit@3": sum(1 for r in rows if r["rank"] and r["rank"] <= 3),
        f"Hit@{a.k}": sum(1 for r in rows if r["rank"]),
        "MRR": round(sum(rr["prod"]) / n, 3) if n else 0,
        "Hit@1_全文": sum(1 for r in rows if r["rank_全文"] == 1),
        f"Hit@{a.k}_全文": sum(1 for r in rows if r["rank_全文"]),
        f"Hit@1_{alt}": sum(1 for r in rows if r[ra] == 1),
        f"Hit@3_{alt}": sum(1 for r in rows if r[ra] and r[ra] <= 3),
        f"MRR_{alt}": round(sum(rr["alt"]) / n, 3) if n else 0,
        "SNIPPET_CHARS": docs_rag.SNIPPET_CHARS,
    }
    print()
    print(f"  {mode_name(P)}（生产路径，只看 text[:{docs_rag.SNIPPET_CHARS}]，主指标）")
    print(f"  Hit@1  {m['Hit@1']}/{n} = {m['Hit@1']/n*100:.0f}%")
    print(f"  Hit@3  {m['Hit@3']}/{n} = {m['Hit@3']/n*100:.0f}%")
    print(f"  Hit@{a.k}  {m[f'Hit@{a.k}']}/{n} = {m[f'Hit@{a.k}']/n*100:.0f}%")
    print(f"  MRR    {m['MRR']}")
    print(f"  {alt}（对照）")
    print(f"  Hit@1  {m[f'Hit@1_{alt}']}/{n}    Hit@3  {m[f'Hit@3_{alt}']}/{n}    MRR {m[f'MRR_{alt}']}")
    print(f"  ★ {alt} − 生产：Hit@1 {m[f'Hit@1_{alt}'] - m['Hit@1']:+d} 道")
    print(f"  全文视角（旧判据，对照）")
    print(f"  Hit@1  {m['Hit@1_全文']}/{n}    Hit@{a.k}  {m[f'Hit@{a.k}_全文']}/{n}")
    print(f"  ★ 截断吃掉：Hit@1 {m['Hit@1_全文'] - m['Hit@1']} 道，"
          f"Hit@{a.k} {m[f'Hit@{a.k}_全文'] - m[f'Hit@{a.k}']} 道")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"rag-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps({"k": a.k, "指标": m, "明细": rows,
                               "语料未覆盖": {k: list(v) for k, v in gaps.items()}},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
