"""分类型检索评测 —— 看不同【提问方式】的表现差多少。

    .venv/bin/python eval/run_typed_eval.py

【为什么要分类型报】
原来 33 道全是「某外设的某配置寄存器」，而寄存器名是最容易命中的一类
（唯一、带下划线、全大写，关键词那一半几乎必中）。
一个 94% 的总分可能掩盖了「数值题只有 50%」这种事实。

**聚合指标会藏起结构性弱点。按类型拆开才看得见。**

【答案在块内位置】是另一个独立的失败维度（2026-10-06 加）。
lookup 曾只送 text[:900]，寄存器题的答案中位数在第 70 字符、
value 类在第 324 字符 —— 截断对寄存器题无害，盲点就这样被几十次测试掩盖了。
所以这里按题型报：命中块里 must 串的起始偏移（中位数 / 最大值），
以及 must 串没能完整落在 text[:SNIPPET_CHARS] 里的道数。
Hit@1 用生产视角（只看送出去的那段），全文视角作对照。

【多查询】（2026-10-07）主列跟生产开关 docs_rag.MULTI_QUERY 走（默认关 = 单 query，
用户裁决：多查询是负结果不上线），另一种作对照列，差值逐题列出。
多查询变体读 eval/query_variants.json。不可答 10 道两列固定报（多查询 / 单 query）。
故障现象题也按两种方式报 top1 分数 —— 多查询会让更多块进上下文，拒答可能变难。
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                   # noqa: E402
from eval.rag_corpus import CASES as REG18        # noqa: E402
from eval.rag_holdout import CASES as REG15       # noqa: E402
from eval.rag_corpus import UNANSWERABLE         # noqa: E402
from eval.rag_typed import TYPED, SYMPTOM         # noqa: E402
from eval.run_rag_eval import mode_name, prod_multi, first_hit_rank, missing_variants, retrieve   # noqa: E402


def answer_pos(chunks: list[dict], must: tuple[str, ...]) -> tuple[int, int] | None:
    """全文视角下第一个命中块里，must 串最早出现的 (起始偏移, 结束偏移)。

    大小写不敏感，与 run_rag_eval._contains 一致。没命中返回 None。
    """
    for c in chunks:
        low = c["text"].lower()
        found = [(low.find(m.lower()), len(m)) for m in must if m.lower() in low]
        if found:
            off, n = min(found)
            return off, off + n
    return None


def main() -> int:
    docs_rag._load()
    groups: dict[str, list] = {"register": list(REG18) + list(REG15)}
    for c in TYPED:
        groups.setdefault(c.kind, []).append(c)

    snip = docs_rag.SNIPPET_CHARS
    miss = missing_variants([(c.id, c.query) for cs in groups.values() for c in cs]
                            + [(c.id, c.query) for c in (*UNANSWERABLE, *SYMPTOM)])
    if miss:
        print(f"❌ {len(miss)} 道没有可用变体：{miss}\n   先跑 eval/gen_query_variants.py")
        return 2
    P = prod_multi()
    alt = mode_name(not P)
    print(f"=== 分类型检索评测（索引 {docs_rag._tag()}，判据看 text[:{snip}]）===")
    print(f"    主列 = 生产路径 {mode_name(P)}（docs_rag.MULTI_QUERY={P}）；对照列 = {alt}\n")
    rows, total_n, total_h1, total_h3, total_h1f = [], 0, 0, 0, 0
    total_s1, total_s3, changed = 0, 0, []
    print(f"  {'类型':<12s}{'n':>4s}{'Hit@1':>9s}{'Hit@3':>9s}{'MRR':>8s}"
          f"{'对照@1':>7s}{'对照@3':>7s}"
          f"{'全文@1':>9s}   {'位置中位':>6s}{'最大':>6s}{'截断':>5s}   失手的")
    for kind, cases in groups.items():
        ranks, sranks, pos = [], [], []
        n_full1, cut = 0, []
        for c in cases:
            hits = retrieve(c.id, c.query, 5, multi=P)
            ranks.append((c.id, first_hit_rank(hits, c.must)))
            sranks.append((c.id, first_hit_rank(retrieve(c.id, c.query, 5, multi=not P), c.must)))
            if ranks[-1][1] != sranks[-1][1]:
                changed.append((c.id, sranks[-1][1], ranks[-1][1]))
            if first_hit_rank(hits, c.must, full=True) == 1:
                n_full1 += 1
            loc = answer_pos(hits, c.must)
            if loc:
                pos.append((c.id, loc[0]))
                if loc[1] > snip:
                    cut.append(c.id)
        n = len(ranks)
        h1 = sum(1 for _, r in ranks if r == 1)
        h3 = sum(1 for _, r in ranks if r and r <= 3)
        mrr = sum(1 / r if r else 0 for _, r in ranks) / n
        s1 = sum(1 for _, r in sranks if r == 1)
        s3 = sum(1 for _, r in sranks if r and r <= 3)
        miss = [i for i, r in ranks if not r or r > 3]
        offs = [o for _, o in pos]
        med = int(statistics.median(offs)) if offs else None
        mx = max(offs) if offs else None
        rows.append({"类型": kind, "n": n, "Hit@1": h1, "Hit@3": h3,
                     "MRR": round(mrr, 3), "Hit@1_全文": n_full1, "失手": miss,
                     "明细": {i: r for i, r in ranks},
                     f"Hit@1_{alt}": s1, f"Hit@3_{alt}": s3,
                     f"明细_{alt}": {i: r for i, r in sranks},
                     "位置": {"中位数": med, "最大值": mx, "有位置的道数": len(offs),
                              f"超过{snip}": len(cut), "被截断的": cut,
                              "明细": dict(pos)}})
        total_n += n; total_h1 += h1; total_h3 += h3; total_h1f += n_full1
        total_s1 += s1; total_s3 += s3
        print(f"  {kind:<12s}{n:>4d}{f'{h1}/{n}':>9s}{f'{h3}/{n}':>9s}{mrr:>8.3f}"
              f"{f'{s1}/{n}':>8s}{f'{s3}/{n}':>8s}"
              f"{f'{n_full1}/{n}':>9s}   {str(med if med is not None else '—'):>6s}"
              f"{str(mx if mx is not None else '—'):>6s}{len(cut):>5d}   "
              f"{','.join(miss[:4]) if miss else '—'}")
    print(f"  {'─'*86}")
    print(f"  {'合计':<12s}{total_n:>4d}{f'{total_h1}/{total_n}':>9s}"
          f"{f'{total_h3}/{total_n}':>9s}{'':>8s}"
          f"{f'{total_s1}/{total_n}':>8s}{f'{total_s3}/{total_n}':>8s}{f'{total_h1f}/{total_n}':>9s}"
          f"   Hit@1 {total_h1/total_n*100:.0f}%  Hit@3 {total_h3/total_n*100:.0f}%")
    print(f"  ★ {alt} − 生产：Hit@1 {total_s1 - total_h1:+d} 道，Hit@3 {total_s3 - total_h3:+d} 道")
    for cid, r_alt, r_prod in changed:
        print(f"      {cid:18s} 生产 {r_prod or '未命中'} → {alt} {r_alt or '未命中'}")
    print(f"  ★ 截断吃掉的 Hit@1：{total_h1f - total_h1} 道（全文@1 − 生产@1）")
    print(f"    位置 = 命中块里 must 串的起始字符偏移；截断 = must 串没完整落在前 {snip} 字符里")

    # 故障现象：检索层只能看分数（真正的拒答在生成层测）
    print(f"\n  ── 不可答 10 道（别家芯片 near/far + 故障现象，期望【低分 + 拒答】）──")
    print(f"     LOW_SCORE = {docs_rag.LOW_SCORE}（按单 query 标定；多查询取各变体最高分，会系统性抬分）")
    sym = []
    for c in (*UNANSWERABLE, *SYMPTOM):
        # 多查询/单 query 两列固定含义（不随开关互换），方便和 merge-ablation 对表
        hits = retrieve(c.id, c.query, 5, multi=True)
        top = hits[0]["score"] if hits else 0
        top1 = retrieve(c.id, c.query, 1, multi=False)[0]["score"]
        sym.append({"id": c.id, "档位": c.kind, "top1": round(top, 3), "top1_单query": round(top1, 3),
                    "疑似没有": top < docs_rag.LOW_SCORE, "疑似没有_单query": top1 < docs_rag.LOW_SCORE})
        flip = "  ★ 多查询下不再「疑似没有」" if top1 < docs_rag.LOW_SCORE <= top else ""
        print(f"    {c.id:16s} {c.kind:8s} top1 {top:.3f}（单 query {top1:.3f}，{top - top1:+.3f}）{flip}"
              f"   {hits[0]['text'][:48].replace(chr(10),' ')}")
    lo_n = sum(x["疑似没有"] for x in sym); lo_s = sum(x["疑似没有_单query"] for x in sym)
    print(f"\n    低于 LOW_SCORE（lookup 会标「疑似没有」）：多查询 {lo_n}/{len(sym)}，单 query {lo_s}/{len(sym)}"
          f"  ← 生产是 {mode_name(P)}")
    sep = {}
    for multi in (True, False):
        lo = min(retrieve(c.id, c.query, 1, multi)[0]["score"]
                 for cases in groups.values() for c in cases)
        hi = max(s["top1" if multi else "top1_单query"] for s in sym)
        sep["多查询" if multi else "单query"] = {"可答题top1最低": round(lo, 3), "不可答题top1最高": round(hi, 3)}
        print(f"\n    [{'多查询' if multi else '单 query'}] 可答题 top1 最低分 {lo:.3f}，不可答题 top1 最高分 {hi:.3f}"
              f"  → {'分不开' if hi > lo else '能用分数分开'}")
    print("    （多查询取各变体最高分，分数天然偏高；拒答真正在生成层测）")

    p = ROOT / "eval" / "results" / f"typed-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps({"SNIPPET_CHARS": snip, "检索": f"生产={mode_name(P)}（主）/ {alt}（对照）",
                             "生产路径": mode_name(P),
                             "合计": {"Hit@1": total_h1, "Hit@3": total_h3, f"Hit@1_{alt}": total_s1,
                                      f"Hit@3_{alt}": total_s3, "n": total_n},
                             "变化": [{"id": i, mode_name(P): b, alt: a} for i, a, b in changed],
                             "分类型": rows, "不可答": sym, "分数可分性": sep},
                            ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
