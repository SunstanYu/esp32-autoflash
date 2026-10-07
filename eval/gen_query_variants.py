"""一次性脚本：给 80 道题生成多查询变体，存进 eval/query_variants.json。

    .venv/bin/python eval/gen_query_variants.py --only v-max-current v-ambient-temp u-canfd   # 试水
    .venv/bin/python eval/gen_query_variants.py            # 全量 80 道，80 次模型调用，要先批准
    .venv/bin/python eval/gen_query_variants.py --list     # 只列题，不调模型

【为什么要存盘】
生产里 lookup()/answer() 每次现调 docs_rag.expand_query。评测不能这样：
慢、花钱、而且每次变体不同，数字不可复现。所以变体离线生成一次，
检索侧评测（run_rag_eval / run_typed_eval）读这份 json，调和生产同一个
docs_rag.search_multi —— 变体来源不同，检索函数必须是同一个。

【不进常规评测流程】只在题单或 expand_query 的 prompt 变了时重跑。

【存什么】每道题存 原 query + 变体。评测读的时候核对 query 没变 ——
题被改过（如 v-max-current）而变体还是旧的，就当缺失、大声报出来，不静默用旧的。

【降级不入库】expand_query 失败会降级返回 [query]。存进去的话，
那道题的"多查询"就等于单 query，差值被悄悄压低。所以变体只有一个时记为失败、不写。
增量写入：已有的题不重跑，除非 --force。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import docs_rag                                          # noqa: E402
from eval.run_gen_eval import ANSWERABLE, REFUSABLE      # noqa: E402
from eval.run_rag_eval import VARIANTS, load_variants, variants_for   # noqa: E402

OUT = VARIANTS

# id → query：70 可答 + 10 不可答（不可答题也要变体，多查询可能让它们被凑出答案）
ALL = {c[0]: c[2] for c in (*ANSWERABLE, *REFUSABLE)}


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*", help="只跑这些 id（精确匹配）")
    ap.add_argument("--force", action="store_true", help="已有的也重跑")
    ap.add_argument("--list", action="store_true", help="只列题，不调模型")
    a = ap.parse_args()

    if a.only:
        bad = [i for i in a.only if i not in ALL]
        if bad:
            print(f"❌ 不认识的 id：{bad}")
            return 2
    ids = a.only or list(ALL)
    store = load_variants()
    todo = [i for i in ids if a.force or variants_for(i, ALL[i], store) is None]
    print(f"=== 生成变体：{len(todo)}/{len(ids)} 道要调模型（其余已存且 query 未变）===")
    if a.list:
        for i in todo:
            print(f"  {i:18s} {ALL[i]}")
        return 0

    t0, failed = time.time(), []
    for i in todo:
        q = ALL[i]
        vs = await docs_rag.expand_query(q)
        if not vs or vs == [q] or len(vs) < 2:
            failed.append(i)
            print(f"  ❌ {i:18s} 降级（{vs}）—— 不入库")
            continue
        store["variants"][i] = {"query": q, "variants": vs}
        OUT.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n")   # 每道落盘，中断不白跑
        print(f"  ✅ {i:18s} {q}")
        for v in vs:
            print(f"       · {v}")

    print(f"\n  成功 {len(todo) - len(failed)}/{len(todo)}  耗时 {time.time() - t0:.0f}s")
    if failed:
        print(f"  ★ 失败 {len(failed)} 道：{failed} —— 评测会把它们报成缺失")
    print(f"  → {OUT.relative_to(ROOT)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
