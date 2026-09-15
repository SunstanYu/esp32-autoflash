"""ESP-IDF / ESP32-S3 技术手册检索 —— 「查文档」动作的后端。

【为什么这个项目需要 RAG（而不是直接读文档）】
判据只有一条：文档能不能塞进上下文窗口。
    datasheet   87 页  ≈  42K tokens  → 能塞下，不需要 RAG
    TRM       1531 页  ≈ 578K tokens  → 2.9 倍窗口，【塞不下】
agent 修代码时要问「这个寄存器怎么配」，答案在 TRM 里。所以必须先检索缩小范围。

【练习阶段撞出来的三个坑，这里都规避了】
1. 关键词检索会被【目录页】骗（目录里标题词频极高）→ 用向量检索
2. 每 500 字硬切会把词和表格切碎 → 按章节号做结构感知分块
3. ★ 目录页是万恶之源：v0 骗过关键词、v1 向量甩不掉、v2 分块时被切成几百个
   碎块还产生 NaN。同一个东西在三个环节各坑一次。
   → 【在最上游就把目录整段剔除】，一次清理，三个问题全消失。
   这是那次练习最重要的结论：脏数据要在最上游清掉，而不是在每个下游环节分别对付。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DOCS_DIR = Path(os.environ.get("ESP_DOCS_DIR",
                               Path.home() / "code" / "esp-docs-rag" / "docs"))
CACHE = ROOT / "docs_cache"
INDEX_JSON = CACHE / "chunks.json"

_SECTION = re.compile(r"^\d+\.\d+(?:\.\d+)*\s", re.MULTILINE)
MAX_CHARS = 1500
TOP_K = 4

_model = None
_chunks: list[dict] | None = None
_vecs = None


# ─────────────────────────────── 索引构建
def _is_toc_line(line: str) -> bool:
    """目录行：『章节号 标题 页码』，以数字结尾。

    正文里的章节标题不会以页码结尾，这是区分两者的可靠信号。
    """
    s = line.strip()
    if not s:
        return False
    return bool(re.match(r"^\d+\.\d+(\.\d+)*\s+\S.*\s\d{1,4}$", s))


def _strip_toc(text: str) -> tuple[str, int]:
    """剔除目录行。返回 (清理后文本, 剔除行数)。"""
    kept, dropped = [], 0
    for line in text.splitlines():
        if _is_toc_line(line):
            dropped += 1
        else:
            kept.append(line)
    return "\n".join(kept), dropped


def _structural_chunk(text: str) -> list[str]:
    """按章节号分块 —— 一个块 = 一个完整语义单元（一条指令/一个寄存器的定义）。"""
    starts = [m.start() for m in _SECTION.finditer(text)]
    if not starts:
        return [text]
    out = []
    for a, b in zip(starts, starts[1:] + [len(text)]):
        block = text[a:b].strip()
        if not block:
            continue
        if len(block) <= MAX_CHARS:
            out.append(block)
        else:
            for i in range(0, len(block), MAX_CHARS):
                out.append(block[i:i + MAX_CHARS])
    return out


def _clean(chunks: list[str]) -> list[str]:
    """扔掉内容太少的块（空白页、纯符号碎片）。空块归一化会除零产生 NaN。"""
    return [c for c in chunks if sum(ch.isalnum() for ch in c) >= 40]


def build_index(max_pages: int | None = None, force: bool = False) -> dict:
    """从 PDF 建索引，落盘到 docs_cache/。"""
    if INDEX_JSON.exists() and not force:
        return json.loads(INDEX_JSON.read_text(encoding="utf-8"))["stats"]

    from pypdf import PdfReader
    CACHE.mkdir(exist_ok=True)
    all_chunks: list[dict] = []
    stats: dict = {"来源": {}}

    for pdf in sorted(DOCS_DIR.glob("*.pdf")):
        r = PdfReader(str(pdf))
        pages = r.pages if max_pages is None else r.pages[:max_pages]
        raw = "\n".join(p.extract_text() or "" for p in pages)
        clean_text, dropped = _strip_toc(raw)
        chunks = _clean(_structural_chunk(clean_text))
        for c in chunks:
            all_chunks.append({"source": pdf.name, "text": c})
        stats["来源"][pdf.name] = {
            "页数": len(pages), "字符": len(raw),
            "剔除目录行": dropped, "分块数": len(chunks)}

    stats["总块数"] = len(all_chunks)
    INDEX_JSON.write_text(json.dumps(
        {"stats": stats, "chunks": all_chunks}, ensure_ascii=False), encoding="utf-8")
    return stats


def _load() -> tuple[list[dict], object]:
    """加载索引 + 编码（首次会算 embedding，之后走缓存）。"""
    global _chunks, _vecs, _model
    if _chunks is not None and _vecs is not None:
        return _chunks, _vecs

    import numpy as np
    from sentence_transformers import SentenceTransformer

    data = json.loads(INDEX_JSON.read_text(encoding="utf-8"))
    _chunks = data["chunks"]
    npy = CACHE / "vecs.npy"
    if _model is None:
        _model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    if npy.exists():
        _vecs = np.load(npy)
    else:
        _vecs = _model.encode([c["text"] for c in _chunks],
                              normalize_embeddings=True, batch_size=64,
                              show_progress_bar=False)
        np.save(npy, _vecs)
    return _chunks, _vecs


def search(query: str, k: int = TOP_K) -> list[dict]:
    chunks, vecs = _load()
    qv = _model.encode([query], normalize_embeddings=True)[0]
    sims = vecs @ qv
    top = sims.argsort()[::-1][:k]
    return [{"score": float(sims[i]), "source": chunks[i]["source"],
             "text": chunks[i]["text"]} for i in top]


async def lookup(query: str, context: str = "") -> dict:
    """「查文档」动作的入口。返回给修复节点看的摘要。"""
    if not INDEX_JSON.exists():
        try:
            build_index()
        except Exception as e:
            return {"命中数": 0, "摘要": f"（文档索引不可用：{e}）"}
    try:
        hits = await asyncio.to_thread(search, query)
    except Exception as e:
        return {"命中数": 0, "摘要": f"（检索失败：{e}）"}

    parts = []
    for i, h in enumerate(hits, 1):
        parts.append(f"[{i}] 来源 {h['source']}（相关度 {h['score']:.2f}）\n{h['text'][:900]}")
    return {"命中数": len(hits), "查询": query,
            "摘要": "\n\n".join(parts) if parts else "（没有命中相关内容）"}


if __name__ == "__main__":
    import sys
    if "--build" in sys.argv:
        print("建索引中（TRM 1531 页，要一会儿）…")
        print(json.dumps(build_index(force=True), ensure_ascii=False, indent=2))
    else:
        q = sys.argv[1] if len(sys.argv) > 1 else "GPIO interrupt configuration register"
        for h in search(q):
            print(f"\n── {h['source']} (相关度 {h['score']:.3f})")
            print(h["text"][:300].replace("\n", " "))
