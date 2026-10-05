"""长上下文 vs RAG 对照 —— 什么时候【不该】用 RAG。

    .venv/bin/python eval/run_longctx_eval.py --n 24

【为什么这个项目能做这个对照，别人不容易】
同一个领域里，一份塞得进窗口、一份塞不进：

    datasheet   87 页 ≈  37K tokens  → 200K 窗口【塞得下】
    TRM       1531 页 ≈ 578K tokens  → 2.9 倍窗口，塞不下

所以可以在 datasheet 上真跑一次 A/B，而结论能直接推广到"什么时候该上 RAG"。

【公平性：两边必须是同一份语料】
RAG 只在【datasheet 的 121 块】里检索，不给它整本 TRM ——
否则比的就不是"检索 vs 全读"，是"语料大小"。

【判据】两边都用同一个：答案文本里出现该题的事实串（寄存器名等）。
RAG 额外还能测引用正确率，但为了可比，主指标用前者。

【成本也是指标】准确率只是一半。长上下文每次查询都要把 37K tokens
喂进去，RAG 只喂 4 块（~1.5K tokens）。**25 倍的差距要进结论。**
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

import docs_rag                                   # noqa: E402
from eval.rag_corpus import CASES as R18          # noqa: E402
from eval.rag_holdout import CASES as R15         # noqa: E402
from eval.rag_typed import TYPED, SYMPTOM         # noqa: E402

PROMPT = """你是一个技术文档问答环节。下面是 ESP32-S3 的{source_desc}，
请【只依据这些内容】回答问题。

问题：{query}

{body}

---

严格要求：
1. **只能用上面的内容作答。** 不许用你自己关于 ESP32 或其他芯片的知识补充。
2. **里面没有答案就直说没有。** 尤其注意：内容讲的是一个【相近但不同】的
   东西时（问 CAN FD 给的是 CAN 2.0），必须拒答。
3. 答案要包含具体的寄存器名/数值/术语原文，不要只做概括。
4. 只输出一个 JSON：

{{"能答": true/false, "答案": "……", "为什么不能答": "能答时留空"}}
"""


def ds_chunks():
    data = json.loads(docs_rag._index_json().read_text(encoding="utf-8"))
    return [c for c in data["chunks"] if c["source"].startswith("esp32-s3_datasheet")]


async def ask(query: str, body: str, source_desc: str) -> tuple[dict, float, int]:
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                  ClaudeSDKClient, ResultMessage, TextBlock)
    import config
    import re as _re
    p = PROMPT.format(query=query, body=body, source_desc=source_desc)
    texts, usage = [], 0
    t0 = time.time()
    async with ClaudeSDKClient(options=ClaudeAgentOptions(
            allowed_tools=[], model=config.AGENT_MODEL)) as c:
        await c.query(p)
        async for m in c.receive_response():
            if isinstance(m, AssistantMessage):
                for b in m.content:
                    if isinstance(b, TextBlock):
                        texts.append(b.text)
            if isinstance(m, ResultMessage) and m.usage:
                u = m.usage
                usage = (u.get("input_tokens", 0)
                         + u.get("cache_read_input_tokens", 0)
                         + u.get("cache_creation_input_tokens", 0))
    dt = time.time() - t0
    raw = " ".join(texts)
    m = _re.search(r"\{.*\}", raw, _re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        d = {}
    return ({"能答": bool(d.get("能答")), "答案": str(d.get("答案", "")),
             "为什么不能答": str(d.get("为什么不能答", ""))}, dt, usage)


def hit(ans: dict, must) -> bool:
    low = (ans.get("答案") or "").lower()
    return any(m.lower() in low for m in must)


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=24, help="分层抽样多少道")
    a = ap.parse_args()

    DS = ds_chunks()
    full = "\n\n".join(f"[{i}] {c['text']}" for i, c in enumerate(DS, 1))
    print(f"=== 长上下文 vs RAG ===")
    print(f"  datasheet：{len(DS)} 块 / {len(full):,} 字符 ≈ {len(full)*0.25/1000:.0f}K tokens\n")

    # 只留「答案在 datasheet 里」的题，按类型分层抽样
    allc = list(R18) + list(R15) + list(TYPED)
    ok = [c for c in allc
          if any(any(m.lower() in x["text"].lower() for m in c.must) for x in DS)]
    by: dict[str, list] = {}
    for c in ok:
        by.setdefault(getattr(c, "kind", "register"), []).append(c)
    picked, i = [], 0
    while len(picked) < a.n:
        added = False
        for k in by:
            if i < len(by[k]) and len(picked) < a.n:
                picked.append(by[k][i]); added = True
        if not added:
            break
        i += 1
    print(f"  抽样 {len(picked)} 道（答案确认在 datasheet 内，按类型分层）\n")

    docs_rag._load()
    rows = []
    for c in picked:
        # A. RAG —— 只在 datasheet 块里检索
        hits = sorted(DS, key=lambda x: -_sim(x, c.query))[:4]
        rag_body = "检索到的片段：\n" + "\n\n".join(
            f"[{i}] {h['text'][:1200]}" for i, h in enumerate(hits, 1))
        ra, rt, ru = await ask(c.query, rag_body, "技术手册片段")
        # B. 长上下文 —— 整本 datasheet
        la, lt, lu = await ask(c.query, "datasheet 全文：\n" + full, "数据手册全文")

        r = {"id": c.id, "kind": getattr(c, "kind", "register"),
             "RAG": {"对": hit(ra, c.must), "拒答": not ra["能答"],
                     "秒": round(rt, 1), "tokens": ru},
             "LONG": {"对": hit(la, c.must), "拒答": not la["能答"],
                      "秒": round(lt, 1), "tokens": lu}}
        rows.append(r)
        mk = lambda x: "✅" if x["对"] else ("⏸" if x["拒答"] else "❌")
        print(f"  {mk(r['RAG'])}RAG {mk(r['LONG'])}LONG  {c.id:18s} "
              f"[{r['kind']:10s}]  {rt:.0f}s/{ru//1000}K vs {lt:.0f}s/{lu//1000}K")

    n = len(rows)
    for tag in ("RAG", "LONG"):
        g = [r[tag] for r in rows]
        print(f"\n  {tag:5s} 答对 {sum(1 for x in g if x['对'])}/{n} "
              f"= {sum(1 for x in g if x['对'])/n*100:.0f}%  "
              f"拒答 {sum(1 for x in g if x['拒答'])}/{n}  "
              f"平均 {sum(x['秒'] for x in g)/n:.1f}s  "
              f"平均 {sum(x['tokens'] for x in g)/n/1000:.1f}K tokens")

    p = ROOT / "eval" / "results" / f"longctx-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n  → {p.relative_to(ROOT)}")
    return 0


_qv_cache: dict = {}


def _sim(chunk: dict, query: str) -> float:
    """datasheet 子集上的混合打分，和 docs_rag.search 同一套公式。"""
    import numpy as np
    if query not in _qv_cache:
        _qv_cache[query] = docs_rag._model.encode([query], normalize_embeddings=True)[0]
    qv = _qv_cache[query]
    if "_v" not in chunk:
        chunk["_v"] = docs_rag._model.encode([chunk["text"]], normalize_embeddings=True)[0]
    kws = docs_rag._keywords(query)
    low = chunk.setdefault("_low", chunk["text"].lower())
    kw = (sum(1 for w in kws if w in low) / len(kws)) if kws else 0.0
    return float(docs_rag.VEC_WEIGHT * (chunk["_v"] @ qv) + docs_rag.KW_WEIGHT * kw)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
