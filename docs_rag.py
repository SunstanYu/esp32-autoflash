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


def _index_json():
    return CACHE / f"chunks-{_tag()}.json"


def _vecs_npy():
    return CACHE / f"vecs-{_tag()}.npy"


def _tag() -> str:
    """配置指纹。索引和向量的文件名都带上它。

    ★ 原来固定叫 chunks.json / vecs.npy，于是换了块大小或模型之后，
    代码会【直接读旧文件】—— 块和向量对不上，检索结果全乱，而且不报错。
    把配置写进文件名，物理上不可能读错。
    """
    name = EMBED_MODEL.rsplit("/", 1)[-1]
    return f"{name}-{MAX_CHARS}" + ("" if CHUNK_HEADER else "-nohdr")

# 切点：二级以下章节号（6.5.2 …），或一级章节标题（5 Electrical Characteristics）。
# ★ 一级标题原来不认，电气特性整章和上一节蓝牙粘在同一块，答案落在第 1368 字符。
# 一级这条只判【形状】：同一行（[ \t] 不是 \s——\s 会跨行匹配寄存器位图里的 "31\nSENS_…"）、
# 首字母大写（挡 "3 bits are reserved 0"）、不以页码结尾（那是目录行）。
# 光凭形状会误伤约 1500 处（引脚表 "57 GND Power"、PIE 伪码、每页页眉），碎块被 _clean
# 静默扔掉——所以真正切不切由 _structural_chunk 按目录白名单 + 只切首次出现来定。
_SECTION = re.compile(
    r"^(?:\d+\.\d+(?:\.\d+)*\s"
    r"|(?P<chap>\d{1,2}[ \t]+[A-Z](?![^\n]*[ \t]\d{1,4}[ \t]*$)[^\n]*?)[ \t]*$)",
    re.MULTILINE)
# ★ 这两个【不是独立参数】，它们被 embedding 模型的 max_seq_length 绑在一起。
#
# 2026-10-02 查出来的：all-MiniLM-L6-v2 的上限是 256 token，而块中位 349 token
# —— 抽样 400 块，66% 被截断。含目标串的块里有的目标在第 393 token，
# **向量检索从来没"看见"过那段文字**。MAX_CHARS=1500 当初是凭感觉拍的。
#
# 正确定法是从模型规格倒推：MAX_CHARS ≈ max_seq_length / 0.23 (token/字符)
#   256 token  → ~1100 字符
#   8192 token → 不受限，可按语义边界切
#
# 两个都做成可覆盖，是为了跑对照实验（见 eval/run_embed_ablation.py）。
EMBED_MODEL = os.environ.get("ESP_EMBED_MODEL",
                             "sentence-transformers/all-MiniLM-L6-v2")
MAX_CHARS = int(os.environ.get("ESP_MAX_CHARS", "1500"))

# 送给模型的片段长度。lookup / answer / 评测判据【三处共用这一个值】。
# ★ 2026-10-06 的事故：评测查 chunk["text"] 全文，而生产只送 text[:900]——
#   「最大电流」的答案在第 1368 字符，检索排 top1，却被我自己截掉了。
#   抽成常量，是让「评测看的」和「生产送的」结构上不可能漂移。不要再写死数字。
# 为什么不是 = MAX_CHARS：续片会补「标题（续）\n」（≤104 字符），deglue 还会插空格，
# 实测（2026-10-06 改动前索引）2155 块里 837 块超过 1500，最长 1603。取 +200 让它 ≥ 任何块的长度，即整块送出；
# tests 里有断言 max(len(块)) <= SNIPPET_CHARS，余量不够会报出来而不是静默截断。
SNIPPET_CHARS = MAX_CHARS + 200

# ★ 长章节被硬切时，给后续每一片补回章节标题。
#
# 实测：2154 块里【一半】是长章节被 MAX_CHARS 等宽切出来的续片，
# 而续片【不知道自己属于哪一节】—— 向量里没有任何章节信息。
# 断的地方还常常在句子中间：
#     第1片结尾 "… Clock speed: up to 240 MHz • CoreMark score: – Two "
#     第2片开头 "cores at 240 MHz: 1329.92 CoreMark …"
# 检索"ESP32-S3 主频"时，第1片有标题做上下文，第2片什么都没有——
# 哪怕答案（240 MHz、CoreMark 分数）正好在第2片里。
#
# 补标题是三种修法里最便宜的一个（另两个是递归降级切、加 overlap）。
CHUNK_HEADER = os.environ.get("ESP_CHUNK_HEADER", "1") == "1"
TOP_K = 4

# ★ 「手册里大概没这东西」的分数阈值。
#
# 第九节的数据给了它经验依据：
#     可答题 top1 最低分        0.456
#     故障现象题 top1 最高分    0.393     ← 阈值能分开这一类
#     CAN FD（近义替代）        0.623     ← 分不开
#
# 所以这个阈值【只挡「文体不匹配」那一类】—— 问的东西手册压根不写
# （故障现象、排错步骤）。而那恰好是闭环最常问的（q = s.get("reason")）。
# 挡不住「近义替代」（问 CAN FD 召回 TWAI）—— 那一类只能靠生成层拒答。
#
# 取 0.45 而不是 0.42：宁可偶尔多问一次诊断，也别把能答的题判成没有。
# 误判「有」的代价是多查一轮；误判「没有」的代价是放弃了手里的答案。
LOW_SCORE = 0.45

# ─── 混合检索的权重（检索评测驱动出来的，见 eval/run_rag_eval.py）
#
# 【为什么不能只靠 embedding】
# PDF 抽取会把空格吃掉：TRM 里 23% 的块含粘连词，
#     "GPIO_PINn_INT_TYPE Interrupttypeselection. 0: GPIOinterruptdisabl..."
#                          ^^^^^^^^^^^^^^^^^^^^^      ^^^^^^^^^^^^^^^^^
# 分词器把 "Interrupttypeselection" 当成一个没见过的词，
# query 里的 "interrupt type" 就对不上了 —— 第一版评测里
# gpio-interrupt 这条 top-5 全军覆没，而真值块就在库里。
#
# 关键词打分用【子串】匹配，粘连对子串完全无害：
# "interrupt" 就是 "Interrupttypeselection" 的子串。
# 而寄存器名（GPIO_PINn_INT_TYPE）带下划线，本来就不会被粘连破坏。
# 两者互补：语义找得到「意思相近」，子串找得到「名字对得上」。
# ★ 权重由【两套集】共同决定，这一版修正了上一版的过拟合。
#
# 上一版取 0.8:0.2，是在 eval/rag_corpus.py 那 18 条上扫出来的最优。
# 后来补了 eval/rag_holdout.py（15 条，主题与调参集零重叠）一验，露馅了：
#
#            纯向量      混合 0.2     混合 0.3
#   调参集    14/18       17/18 ★      16/18
#   held-out  13/15       13/15        14/15 ★
#
# **混合检索在调参集上 +3 个 case，在 held-out 上 +0。**
# 也就是说 0.2 这个值连同它带来的提升，很大一部分是调参集特有的。
#
# 现在按 33 条（18 + 15）合并挑：
#   0.00  27/33  MRR 0.859      0.25  31/33  MRR 0.962  ★
#   0.20  30/33  MRR 0.930      0.30  30/33  MRR 0.947
# 0.20~0.35 之间都在 30~31，是一段平台不是刀尖。
#
# 对外应报【合并集】的数字：纯向量 27/33 (82%) → 混合 31/33 (94%)。
# 只报调参集那个 94% 会虚高。
#
# ★ 不换 BM25 / RRF（2026-10-08 负结果）。四格离线对照 eval/run_fusion_ablation.py
#   → eval/results/fusion-ablation-20261008-024137.json，Hit@1/Hit@4/Hit@20（70 道，生产送 TOP_K=4）：
#     A 现状 加权和 向量+子串   55/66/70     C 三路 RRF（+子串）    52/65/70
#     B 向量+BM25 RRF          54/63/70     D 向量+BM25 加权和     54/64/69
#   held-out Hit@1：A 14/15，B/C/D 都是 12/15。
#   正确拒答（10 道不可答）：A 7、B 3、C 4、D 2。RRF 分数近乎常数，当不了拒答判据；
#   「拒答走余弦、排序走 RRF」的分叉最好也只有 6/10。
#   B、D 共同丢的 v-ambient-temp、v-max-current，是 BM25 替换子串造成的，不是融合方式造成的。
VEC_WEIGHT = 0.75
KW_WEIGHT = 0.25
_STOP = {"the", "a", "an", "of", "for", "to", "and", "or", "in", "on", "is",
         "how", "what", "its", "with", "configure", "configuration", "register",
         "registers", "set", "setting"}

_model = None
_chunks: list[dict] | None = None
_vecs = None


# ─────────────────────────────── 索引构建
# 目录行有【两种编号格式】，漏掉第二种是 2026-10-06 查「工作温度」时发现的：
#   正文目录（Contents）    6.5.2 GPIO Matrix 233          ← 点号分隔
#   表格/图目录（List of）  5-2 Recommended Operating… 64  ← ★【连字符】
# 原来的正则只认点号，于是 datasheet 的 List of Tables / List of Figures
# 整段漏了进来 —— 58 行、4 个块，而其中一个块在「esp32 工作温度」这个
# 真实查询里被召回到了 top-4（相关度 0.65）。
#
# 为什么这类块特别坏：它含关键词（"Recommended Operating Conditions"、
# "ambient temperature"）但【不含答案】，纯粹是噪声；
# 更阴险的是修订历史那种块里还带着【真数字】（某型号温度从 105 改成 85），
# 模型拿它当答案会得出一个只对单一型号成立的结论。
# 第三种格式是 2026-10-06 第二轮才发现的：【一级章节】目录行只有一个数字，
# 既没有点也没有连字符 ——「1 ESP32-S3 Series Comparison 13」。残留 169 行。
# 要求标题首字母大写，避免误伤「3 bits are reserved 0」这类正文。
_TOC_DOT = re.compile(r"^\d+\.\d+(\.\d+)*\s+\S.*\s\d{1,4}$")   # 6.5.2 标题 233
_TOC_DASH = re.compile(r"^\d+-\d+\s+\S.*\s\d{1,4}$")              # 5-2 标题 64
_TOC_TOP = re.compile(r"^\d{1,2}\s+[A-Z]\S.*\s\d{1,4}$")           # 1 Title 13


def _is_toc_line(line: str) -> bool:
    """目录行：『编号 标题 页码』，以页码结尾。

    正文里的章节标题不会以页码结尾，这是区分两者的可靠信号。
    编号有点号（正文目录）和连字符（表格/图目录）两种格式，都要认。
    """
    s = line.strip()
    if not s:
        return False
    return bool(_TOC_DOT.match(s) or _TOC_DASH.match(s) or _TOC_TOP.match(s))


# ★ 修订历史（Revision History / Change Log）必须整段剔掉。
#
# 2026-10-06「esp32 工作温度是多少」这个真实查询里，它被召回到 rank 4：
#     2022-12 v1.5
#     • Updated the ambient temperature for ESP32-S3FH4R2 from -40~105 °C to -40~85 °C
#
# 它比目录更危险：**含关键词，而且含真数字**。
# 模型拿它当答案会得出「工作温度是 -40~85°C」——
# 而那只对 FH4R2 这一个型号成立，且是"某版本改了什么"的记录，不是规格。
#
# 判据：一行里同时出现「日期/版本号」和「Updated/Added/Removed」这类动词。
# 只按日期判会误伤正文（手册里会引用日期），只按动词判也会。
_REV_LINE = re.compile(
    r"^\s*(?:\d{4}-\d{2}\s+v?[\d.]+|v[\d.]+\s+\d{4}-\d{2})\s*$"      # "2022-12 v1.5"
    r"|^\s*•?\s*(?:Updated|Added|Removed|Revised|Deleted|Changed)\b.*$",  # "• Updated the …"
    re.I)


def _is_revision_line(line: str) -> bool:
    return bool(_REV_LINE.match(line.strip()))


def _strip_toc(text: str) -> tuple[str, int]:
    """剔除目录行。返回 (清理后文本, 剔除行数)。"""
    kept, dropped = [], 0
    for line in text.splitlines():
        if _is_toc_line(line) or _is_revision_line(line):
            dropped += 1
        else:
            kept.append(line)
    return "\n".join(kept), dropped


def _norm_title(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip())


def _toc_chapters(raw: str) -> frozenset[str]:
    """从【未剔目录的】原文里收集一级目录行，去掉页码 → {"5 Electrical Characteristics", …}。

    正文里的一级标题只有登记在目录里才算切点：目录是 PDF 自己给的章节清单，零误伤。
    没有目录的 PDF 退化为不切一级标题（= 改动前的行为）。
    """
    out = set()
    for line in raw.splitlines():
        s = line.strip()
        if _TOC_TOP.match(s):
            out.add(_norm_title(re.sub(r"\s\d{1,4}$", "", s)))
    return frozenset(out)


def _structural_chunk(text: str, chapters: frozenset[str] = frozenset()) -> list[str]:
    """按章节号分块 —— 一个块 = 一个完整语义单元（一条指令/一个寄存器的定义）。

    一级标题要同时满足：在 chapters（目录白名单）里，且是【第一次出现】——
    datasheet 每页页眉都重复章节名（"5 Electrical Characteristics" 出现 7 次），
    每次都切会把跨页的表拦腰切断。
    """
    starts, seen = [], set()
    for m in _SECTION.finditer(text):
        if m.group("chap") is not None:
            t = _norm_title(m.group("chap"))
            if t not in chapters or t in seen:
                continue
            seen.add(t)
        starts.append(m.start())
    if not starts:
        return [text]
    out = []
    for a, b in zip(starts, starts[1:] + [len(text)]):
        block = text[a:b].strip()
        if not block:
            continue
        if len(block) <= MAX_CHARS:
            out.append(block)
            continue
        # 章节太长 → 等宽硬切。给续片补回章节标题（见 CHUNK_HEADER 注释）
        head = block.split("\n", 1)[0].strip()[:100] if CHUNK_HEADER else ""
        for i in range(0, len(block), MAX_CHARS):
            piece = block[i:i + MAX_CHARS]
            if i and head:                       # 第 1 片本来就带标题，不用补
                piece = f"{head}（续）\n{piece}"
            out.append(piece)
    return out


def _clean(chunks: list[str]) -> list[str]:
    """扔掉内容太少的块（空白页、纯符号碎片）。空块归一化会除零产生 NaN。"""
    return [c for c in chunks if sum(ch.isalnum() for ch in c) >= 40]


def build_index(max_pages: int | None = None, force: bool = False) -> dict:
    """从 PDF 建索引，落盘到 docs_cache/。"""
    if _index_json().exists() and not force:
        return json.loads(_index_json().read_text(encoding="utf-8"))["stats"]

    from pypdf import PdfReader
    CACHE.mkdir(exist_ok=True)
    all_chunks: list[dict] = []
    stats: dict = {"来源": {}}

    for pdf in sorted(DOCS_DIR.glob("*.pdf")):
        r = PdfReader(str(pdf))
        pages = r.pages if max_pages is None else r.pages[:max_pages]
        raw = "\n".join(p.extract_text() or "" for p in pages)
        clean_text, dropped = _strip_toc(raw)
        chunks = _clean(_structural_chunk(clean_text, _toc_chapters(raw)))
        for c in chunks:
            all_chunks.append({"source": pdf.name, "text": c})
        stats["来源"][pdf.name] = {
            "页数": len(pages), "字符": len(raw),
            "剔除目录行": dropped, "分块数": len(chunks)}

    # ★ 拆粘连词（B7）。必须在【所有块都提取完】之后做：
    #   词表是从这批文本里【本来就带空格】的词统计出来的，
    #   先有完整语料才有词表，先有词表才能拆。
    import deglue
    deglue.prepare([c["text"] for c in all_chunks])
    n_fixed = n_words = 0
    for c in all_chunks:
        fixed, k = deglue.deglue(c["text"])
        if k:
            n_fixed += 1
            n_words += k
            c["text"] = fixed
    stats["拆粘连词的块"] = n_fixed
    stats["拆开的粘连词"] = n_words

    stats["总块数"] = len(all_chunks)
    _index_json().write_text(json.dumps(
        {"stats": stats, "chunks": all_chunks}, ensure_ascii=False), encoding="utf-8")
    return stats


def _load() -> tuple[list[dict], object]:
    """加载索引 + 编码（首次会算 embedding，之后走缓存）。"""
    global _chunks, _vecs, _model
    if _chunks is not None and _vecs is not None:
        return _chunks, _vecs

    import numpy as np
    from sentence_transformers import SentenceTransformer

    data = json.loads(_index_json().read_text(encoding="utf-8"))
    _chunks = data["chunks"]
    npy = _vecs_npy()
    if _model is None:
        _model = SentenceTransformer(EMBED_MODEL)
    if npy.exists():
        _vecs = np.load(npy)
    else:
        _vecs = _model.encode([c["text"] for c in _chunks],
                              normalize_embeddings=True, batch_size=64,
                              show_progress_bar=False)
        np.save(npy, _vecs)
    return _chunks, _vecs


def _keywords(query: str) -> list[str]:
    """从 query 里取出有判别力的词。停用词表刻意包含 register/configure——
    手册里几乎每块都有这两个词，留着只会把所有块的分数一起抬高。"""
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", query)
    return [w.lower() for w in words if w.lower() not in _STOP]


def _kw_scores(chunks: list[dict], kws: list[str]):
    """每块命中了几个关键词（子串，大小写不敏感）→ 归一化到 [0,1]。"""
    import numpy as np
    if not kws:
        return np.zeros(len(chunks))
    lows = [c.get("_low") or c["text"].lower() for c in chunks]
    for c, lo in zip(chunks, lows):
        c["_low"] = lo                      # 缓存，别每次 lower() 两千块
    return np.array([sum(1 for w in kws if w in lo) / len(kws) for lo in lows])


def search(query: str, k: int = TOP_K) -> list[dict]:
    """混合检索：VEC_WEIGHT × 语义相似度 + KW_WEIGHT × 关键词子串命中率。

    ⚠️ 权重写在模块顶部的常量里，不要在这里重复数字 —— 上一版 docstring
    写死了 0.7/0.3，而 B4 的 held-out 把权重改成 0.75/0.25 之后没同步，
    误导了后来读代码的人。**凡是会变的数字，docstring 里只提名字不抄值。**

    【为什么是加权和，而不是业界标准的 RRF】
    标准混合检索用 RRF（倒数排名融合）：score = Σ 1/(k + rank_i)，
    因为不同检索方式的分数【量纲不可比】—— 余弦是 [-1,1]，
    BM25 无界（可能 3.2 也可能 47.6），加权和没有意义。

    这里能用加权和，是因为两个分量【被刻意设计成同量纲 [0,1]】：
        sims  = 归一化向量的点积          → [-1, 1]，实际集中在 [0, 0.8]
        kw    = 命中数 / len(kws)         → [0, 1]   ← 那个除法就是为了这个
    加权和比 RRF 多保留一个信息：**赢多少**（RRF 只知道谁在前）。

    ⚠️ 这里原来写着「换 BM25 就必须同时换 RRF，两件事绑在一起」。
    **2026-10-08 的四格对照否掉了这句话**（见模块顶部 VEC_WEIGHT 上方的注释）：
    D 格是「向量 + BM25 + 加权和（每题 min-max 归一化）」，Hit@4 = 64，
    而 B 格「向量 + BM25 + RRF」是 63 —— **两种融合方式的差距在噪声内**。
    量纲问题用 min-max 归一化就能解决，不是非 RRF 不可。

    真正绑在一起的是另一件事：**RRF 和拒答判据不兼容**。
    RRF 分数只由名次决定，实测可答题 top1 落在 0.0283~0.0328，
    上限 2/61 = 0.0328 被「两路同时排第一」顶满 —— **近乎常数，判不出置信度**。
    而本函数的输出分数要同时承担两个用途：排序，以及 lookup() 的 LOW_SCORE 拒答。
    """
    chunks, vecs = _load()
    qv = _model.encode([query], normalize_embeddings=True)[0]
    sims = vecs @ qv
    kw = _kw_scores(chunks, _keywords(query))
    mixed = VEC_WEIGHT * sims + KW_WEIGHT * kw
    top = mixed.argsort()[::-1][:k]
    return [{"score": float(mixed[i]), "语义": round(float(sims[i]), 3),
             "关键词": round(float(kw[i]), 3), "source": chunks[i]["source"],
             "text": chunks[i]["text"]} for i in top]


# ═══════════════ 多查询：一个问题、几种措辞、各检索一次再合并 ═══════════════
#
# 【为什么】同一个块，换措辞分数差很多（2026-10-07 实测，块 = Table 5-1 那块）：
#     表格单元格措辞 "maximum cumulative IO output current"   语义 0.358  rank 18
#     章节措辞      "absolute maximum ratings IO output current" 0.546  rank 1
#     大白话        "how much current can the IO pins sink"      0.565  rank 1
# 块的主体是散文（免责声明），单元格措辞反而离它最远。不同措辞命中不同的块，
# 这是语义检索的固有性质，不是 bug —— 多查询是针对它的标准解法。
#
# 【为什么拆成一纯一脏】变体生成要调模型（async、花钱、不可复现），
# 而评测要能离线、可复现地跑。所以：
#     expand_query  调模型产出变体（脏）  —— 评测用离线存好的变体代替它
#     search_multi  拿变体去检索、合并（纯）—— 生产和评测【必须是同一个函数】
# 上一轮的事故就是评测和生产各走一条路（全文 vs 截断），这里结构上堵死。
def search_multi(queries: list[str], k: int = TOP_K) -> list[dict]:
    """多个 query 各检索一次（各取 top-k），合并去重后取前 k。同步、无模型调用。

    合并规则（写死；lookup / answer / 评测共用这一个函数，不许各写一套）：
      · 块的身份 = (source, text)
      · 同一块被多个 query 命中 → 保留【最高分】那次的 score / 语义 / 关键词
      · 合并后按分数降序（同分保持首次出现顺序），取前 k
      · 每个 hit 多两个字段：「查询」= 给出最高分的 query，
        「命中查询」= 所有召回过它的 query（按 queries 顺序）
    空串和重复 query 跳过。search_multi([q], k) 与 search(q, k) 逐块一致。
    """
    best: dict[tuple[str, str], dict] = {}
    used: list[str] = []
    for q in queries:
        if not q or q in used:
            continue
        used.append(q)
        for h in search(q, k):
            key = (h["source"], h["text"])
            cur = best.get(key)
            if cur is None:
                best[key] = {**h, "查询": q, "命中查询": [q]}
                continue
            cur["命中查询"].append(q)
            if h["score"] > cur["score"]:
                cur.update(score=h["score"], 语义=h["语义"], 关键词=h["关键词"], 查询=q)
    return sorted(best.values(), key=lambda h: -h["score"])[:k]


# ═══════════════ 跨语言：中文 query 先翻成英文再检索 ═══════════════
#
# 【问题】闭环喂进来的 query 是 s.get("reason")，全中文；而语料 99.9% 英文，
# all-MiniLM-L6-v2 几乎没见过中英对照数据。实测同一个意思：
#     "board keeps rebooting"  ↔  "板子一直重启"   相似度 0.053
# 跟两个完全无关的词一个水平。18 道题的中文版 Hit@1 只有 8/18 = 44%。
#
# 【为什么不换多语言模型】做过四格消融（eval/run_embed_ablation.py）：
#
#   方案                      中文 Hit@1   建索引     额外开销
#   现状（直接查中文）         8/18  44%    —         —
#   换 bge-m3                13/18  72%    647s      模型 2.2GB，向量 3.2→8.5MB
#   ★ 翻译 + 现有索引         17/18  94%    0         一次小模型调用
#
# **显而易见的那个解法（换更强的多语言模型）又慢又贵，还差 22 个点。**
# 翻译甚至比我手写的英文原题还高一道（17 vs 16）—— 模型的措辞比我好。
#
# 【为什么翻译能赢】检索的本质是把 query 和语料放进同一个语义空间。
# 跨语言模型是"让一个空间同时容纳两种语言"，翻译是"把 query 搬进语料那个空间"。
# 后者简单得多，而且语料那个空间（纯英文）本来就是模型最擅长的。
_CJK = re.compile(r"[\u4e00-\u9fff]")

_TRANSLATE_PROMPT = """把下面这个中文技术问题翻译成英文检索查询，\
用于在 ESP32-S3 英文技术手册里检索。
要求：保留寄存器名/缩写/型号原样；只输出翻译结果一行，不要解释。

{q}"""


async def translate_query(query: str) -> str:
    """中文 query → 英文。非中文原样返回；翻译失败也原样返回（降级不报错）。"""
    if not _CJK.search(query):
        return query
    # 成本埋点（2026-10-16）。import 放函数内、和下面的 SDK import 同风格 ——
    # 本文件是检索冻结区，改动只许落在三个调用模型的函数体内。
    # rm 在 _CJK 早退之后才初始化：英文 query 不开会话，也就不记账。
    # ⚠️ 埋点异常不能靠下面的 except Exception 兜：那会把翻译静默丢掉、退回原 query，
    # 检索基线被污染而没有报错 —— 所以 cost.record 自己保证绝不抛，且只在 finally 里调。
    import cost
    rm = None
    outcome = "interrupted"
    try:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                      ClaudeSDKClient, ResultMessage, TextBlock)
        import config
        texts: list[str] = []
        async with ClaudeSDKClient(options=ClaudeAgentOptions(
                allowed_tools=[], model=config.model_for("docs_rag.translate_query"))) as c:
            await c.query(_TRANSLATE_PROMPT.format(q=query[:500]))
            async for m in c.receive_response():
                if isinstance(m, ResultMessage):
                    rm = m
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        if isinstance(b, TextBlock):
                            texts.append(b.text)
        en = " ".join(texts).strip().splitlines()
        en = en[0].strip() if en else ""
        outcome = "ok"
        # 翻译结果里仍有中文 = 没翻 or 翻了一半，不如用原文
        return en if en and not _CJK.search(en) else query
    except Exception as e:
        outcome = f"exception:{type(e).__name__}"
        return query          # 翻译是增强，不是依赖；失败就退回原 query
    finally:
        cost.record("docs_rag.translate_query", rm, outcome)


# ★ 三个角度写死在 prompt 里，不让模型自由发挥（理由见 search_multi 上方的实测）。
# 示例【刻意选了评测语料里没有的话题】（封装尺寸）：如果拿「最大电流」那道题的
# 答案措辞（absolute maximum ratings …）当示例，等于把答案方向喂给模型，评测就测不出真本事。
_EXPAND_PROMPT = """下面是一个关于 ESP32-S3 的技术问题（可能是中文或英文）。
把它改写成 {n} 条【英文】检索查询，用于在 ESP32-S3 英文技术手册（datasheet / TRM）里检索。
{n} 条必须分别是下面这几个角度，按顺序：
1. 直译：问题本身的忠实英文表述（原文是英文就原样照抄）
2. 手册措辞：手册里章节标题、表格标题会用的说法
3. 大白话：工程师口头会怎么问
示例（只示范角度，和要改写的问题无关）：
  问题「芯片封装多大」→ ["ESP32-S3 chip package size",
    "package information QFN package dimensions",
    "how big is the ESP32-S3 chip physically"]
要求：保留寄存器名/缩写/型号原样；不要编造手册里的具体数值；
不要引入原问题没有的技术名词（外设名、协议名、特性名）；
只输出一个 JSON 字符串数组，不要有别的文字。

问题：{q}"""

_ANGLES = 3          # prompt 里写死的角度数；n 只能截短，不能凭空多要


def _parse_variants(text: str) -> list[str]:
    """从模型输出里抠 JSON 数组。抠不出来返回 []，由调用方降级。"""
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out: list[str] = []
    for v in arr if isinstance(arr, list) else []:
        v = str(v).strip()
        # 还带中文 = 没翻干净，丢掉这一条（语料 99.9% 英文）
        if v and not _CJK.search(v) and v not in out:
            out.append(v)
    return out


async def expand_query(query: str, n: int = _ANGLES) -> list[str]:
    """一个问题 → 至多 n 条不同角度的英文 query（直译 / 手册措辞 / 大白话）。调模型。

    ★ 独立入口，【不挂在 translate_query 里】：translate_query 对英文直接返回、
    不调模型，而评测语料全是英文 —— 挂在翻译里，评测永远触发不到扩展。
    中文进来时这【一次调用】同时完成翻译和扩展。
    英文进来时原 query 固定放第一条：多查询只在单 query 之上加东西，不把原 query 换掉。
    任何异常 / 解析失败都降级返回 [query]：多查询是增强，不是依赖。
    """
    # 成本埋点（2026-10-16），约定同 translate_query：函数内 import，finally 单出口。
    # MULTI_QUERY 默认关，生产不跑这里 —— 基线里它 0 次是正常的，不是漏埋
    import cost
    rm = None
    outcome = "interrupted"
    try:
        from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                      ClaudeSDKClient, ResultMessage, TextBlock)
        import config
        texts: list[str] = []
        async with ClaudeSDKClient(options=ClaudeAgentOptions(
                allowed_tools=[], model=config.model_for("docs_rag.expand_query"))) as c:
            await c.query(_EXPAND_PROMPT.format(n=_ANGLES, q=query[:500]))
            async for m in c.receive_response():
                if isinstance(m, ResultMessage):
                    rm = m
                if isinstance(m, AssistantMessage):
                    for b in m.content:
                        if isinstance(b, TextBlock):
                            texts.append(b.text)
        variants = _parse_variants(" ".join(texts))
        if not _CJK.search(query):
            # 原 query 顶替第 1 个角度（直译），而不是插在最前面：模型的直译常和原文
            # 只差大小写/标点，按字符串去重去不掉，插队会把第 3 个角度（大白话）截掉
            variants = [query] + [v for v in variants[1:] if v != query]
        outcome = "ok"
        return variants[:max(1, n)] or [query]
    except Exception as e:
        outcome = f"exception:{type(e).__name__}"
        return [query]
    finally:
        cost.record("docs_rag.expand_query", rm, outcome)


# ★ 多查询生产【不启用】，留作负结果（2026-10-07 用户裁决）。
# 80 道离线对比（eval/results/merge-ablation-20261007-005148.json）：
#   held-out 13/15 没过线；不可答题的拒答信号（疑似没有）7/10 → 1/10 ——
#   多 query 取最高分把不可答题的分数抬过了 LOW_SCORE，拒答几乎失效。
# 关闭时走原来的单 query 路径（translate_query → search_multi([q])，与 search(q) 逐块一致），
# 不调 expand_query；search_multi / expand_query / 「检索变体」字段都保留，打开开关即可复测。
MULTI_QUERY = False


async def _retrieval_queries(query: str) -> list[str]:
    """lookup / answer 共用。开关关闭：单 query（翻译）。
    开关打开：先扩展；扩展失败时退回翻译，至少保证中文能被翻成英文。"""
    if not MULTI_QUERY:
        return [await translate_query(query)]
    variants = await expand_query(query)
    if not variants or variants == [query]:
        variants = [await translate_query(query)]
    return variants


async def lookup(query: str, context: str = "") -> dict:
    """「查文档」动作的入口。返回给修复节点看的摘要。"""
    if not _index_json().exists():
        try:
            build_index()
        except Exception as e:
            return {"命中数": 0, "摘要": f"（文档索引不可用：{e}）"}
    variants = await _retrieval_queries(query)
    q_en = variants[0]       # 「检索用查询」保持字符串（graph.py 当字符串用），全部变体另给
    try:
        hits = await asyncio.to_thread(search_multi, variants)
    except Exception as e:
        return {"命中数": 0, "摘要": f"（检索失败：{e}）"}

    parts = []
    for i, h in enumerate(hits, 1):
        parts.append(f"[{i}] 来源 {h['source']}（相关度 {h['score']:.2f}）\n{h['text'][:SNIPPET_CHARS]}")
    # ⚠ LOW_SCORE 是按【单 query】标定的；多查询取各变体最高分，分数系统性偏高
    # （u-canfd 不可答题 top1 0.641 → 0.748），「疑似没有」比单 query 时更难触发。
    # graph 靠这个字段决定要不要提示"手册里可能没有"，阈值本身不在本轮改动范围。
    best = max((h["score"] for h in hits), default=0.0)
    return {"命中数": len(hits), "查询": query, "检索用查询": q_en, "检索变体": variants,
            "最高分": round(best, 3), "疑似没有": best < LOW_SCORE,
            "摘要": "\n\n".join(parts) if parts else "（没有命中相关内容）"}


# ═══════════════════ 生成侧：带引用的回答 + 拒答 ═══════════════════
#
# 【为什么之前只有 R 没有 G】
# lookup() 把 top-k 原文拼起来就返回给修复节点了。那在闭环里够用
# （修复节点自己会读），但它不是 RAG —— 没有生成、没有引用对齐、
# 没有"答不出就说答不出"。
#
# 【为什么没有"检索分数门槛"这一道】
# 直觉做法是：top1 相似度低于某个阈值就直接拒答，省一次模型调用。
# 实测（2026-09-29，18 道可答 + 5 道不可答）证明这条路走不通：
#
#     0.627  brownout                    ← 可答
#   ★ 0.623  CAN FD bit timing           ← 不可答（语料里 0 块，但 TWAI 有 88 块）
#     0.616  xtal32k                     ← 可答
#
# 不可答题【夹在可答题中间】。最优单一门槛也只能到 91%，
# 而它漏掉的恰好是两个【近陷阱】（CAN FD / USB 3.0）——
# 问的是语料里没有的东西，但会召回大量"相近但不是"的高分内容。
# 这正是最危险的一类：朴素系统会拿 CAN 2.0 的资料自信地回答 CAN FD。
#
#   ▸ **相似度分数不是置信度。** 它衡量的是"像不像"，不是"够不够回答"。
#
# 而且门槛是在 18 个样本上调的，误拒（把可答题拒掉）比漏拒更贵——
# 和 fixer 里那条特征串的教训是同一条。所以这一道【不做】，
# 拒答完全交给生成层：让模型看着召回的内容判断"这些能不能回答这个问题"。

ANSWER_PROMPT = """你是一个技术文档问答环节。下面是从 ESP32-S3 技术手册里
检索出来的片段，请【只依据这些片段】回答问题。

问题：{query}

检索到的片段：
{chunks}

---

严格要求：

1. **只能用上面的片段作答。** 不许用你自己关于 ESP32 或其他芯片的知识补充。
2. **片段里没有答案就直说没有。** 尤其注意这种情况：片段讲的是一个
   【相近但不同】的东西（比如问 CAN FD，片段讲的是 CAN 2.0 / TWAI；
   问 USB 3.0，片段讲的是 USB 2.0）。这种【必须拒答】，
   不要用相近的内容凑一个看起来合理的答案。
3. 答案里每一句实质性陈述后面标出它来自哪个片段，格式 `[编号]`。
4. 只输出一个 JSON，不要有别的文字：

{{"能答": true/false,
  "答案": "……[1]……[3]",
  "引用": [1, 3],
  "为什么不能答": "能答时留空；不能答时一句话说明片段里缺什么"}}
"""


def _parse_answer(text: str) -> dict:
    """从模型输出里抠 JSON。抠不出来【按拒答处理】——
    宁可报"答不了"，也不要把一段没法核对的文字当成答案。"""
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            cited = [int(x) for x in (d.get("引用") or []) if str(x).strip().isdigit()]
            return {"能答": bool(d.get("能答")), "答案": str(d.get("答案", "")),
                    "引用": cited, "为什么不能答": str(d.get("为什么不能答", "")),
                    "解析失败": False}
        except (json.JSONDecodeError, ValueError):
            pass
    return {"能答": False, "答案": "", "引用": [],
            "为什么不能答": f"模型输出无法解析为 JSON：{text[:160]}", "解析失败": True}


async def answer(query: str, k: int = TOP_K) -> dict:
    """带引用的回答；答不出就拒答。返回结构可被评测机器核对。"""
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                                  ClaudeSDKClient, ResultMessage, TextBlock)
    import config
    import cost          # 成本埋点（2026-10-16），函数内 import 理由同 translate_query

    variants = await _retrieval_queries(query)
    hits = await asyncio.to_thread(search_multi, variants, k)
    if not hits:
        return {"能答": False, "答案": "", "引用": [], "命中": [],
                "为什么不能答": "检索没有命中任何内容", "检索变体": variants}

    chunks = "\n\n".join(
        f"[{i}] （来源 {h['source']}，相关度 {h['score']:.2f}）\n{h['text'][:SNIPPET_CHARS]}"
        for i, h in enumerate(hits, 1))

    texts: list[str] = []
    # 这里原本没有 try、异常直接外抛，埋点不改这一点：只加 finally、【不加 except】。
    # 所以异常退出时 outcome 留在初值 "interrupted"（不区分异常类型，但不会误记成 ok）
    rm = None
    outcome = "interrupted"
    try:
        async with ClaudeSDKClient(options=ClaudeAgentOptions(
                allowed_tools=[], model=config.model_for("docs_rag.answer"))) as c:
            await c.query(ANSWER_PROMPT.format(query=query, chunks=chunks))
            async for msg in c.receive_response():
                if isinstance(msg, ResultMessage):
                    rm = msg
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock):
                            texts.append(b.text)
        outcome = "ok"
    finally:
        cost.record("docs_rag.answer", rm, outcome)

    out = _parse_answer(" ".join(texts))
    out["命中"] = [{"编号": i, "source": h["source"], "score": round(h["score"], 3),
                    "text": h["text"], "查询": h["查询"]} for i, h in enumerate(hits, 1)]
    out["查询"] = query
    out["检索变体"] = variants
    return out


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
