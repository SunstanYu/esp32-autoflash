"""拆开 PDF 抽取丢空格造成的粘连词。

【问题】TRM 的 PDF 抽取会把空格吃掉：

    GPIO_PINn_INT_TYPE Interrupttypeselection. 0: GPIOinterruptdisabled
                       ^^^^^^^^^^^^^^^^^^^^^^      ^^^^^^^^^^^^^^^^^^^

量化过：**2154 块里 505 块（23%）含这种粘连词**。

【之前是怎么应付的】混合检索 —— 关键词用【子串】匹配，
`interrupt` 是 `Interrupttypeselection` 的子串，所以粘连对它无害。

**但那是绕过去，不是修好。** 两个代价还在：
  · 语料本身仍是坏的，纯语义检索照样对不上
  · **块的文本会被塞进 fix_hint 喂给模型** —— 模型读到的也是粘连词

【这里怎么修】贪心最长匹配 + 词表（系统自带 /usr/share/dict/words，23.6 万词）。

⚠️ 关键约束：**绝不能碰寄存器名**。`GPIO_PINn_INT_TYPE`、`SPI_MEM_CTRL`
这类标识符带下划线/数字/全大写，本来就没被粘连破坏，
拆开反而会毁掉检索最依赖的东西。所以只处理「纯小写或首字母大写的超长字母串」。
"""
from __future__ import annotations

import functools
import os
import re

# ★ 不用 /usr/share/dict/words。
#
# 系统词典 23.6 万词，含大量生僻词。第一版用它 + 最长优先，切出来是：
#     "Setthisbittoenable…"  →  "Sett his bit toe nable …"    ← 全是合法词，但全错
# 「sett」「toe」「nable」在词典里都能找到（或部分能），
# 所以「是不是词」这个判据不够 —— 还得知道「有多常见」。
#
# 【解法】让文档教我们它自己的词表：TRM 里大量文本是正常带空格的，
# 从那里统计词频，用【频次加权】而不是【长度优先】来挑切法。
# 「interrupt」「register」在 TRM 里出现几千次，「sett」「nable」一次都没有。
#
# 这比通用词典更合适，因为它自带领域偏好：
# 技术文档里 "enable" 远比 "nable" 常见，而通用词典对两者一视同仁。

# 只动这一类：≥12 个字母、全字母、且不含下划线/数字。
# 12 是量出来的阈值：英文里超过 12 字母的单词很少，而粘连词普遍更长。
_CANDIDATE = re.compile(r"\b[A-Za-z]{12,}\b")

# 技术文档里合法的长词 + 词表里没有的领域词，不能拆
_KEEP = {
    "configuration", "configurations", "synchronization", "implementation",
    "implementations", "specification", "specifications", "initialization",
    "representation", "characteristics", "acknowledgement", "acknowledgment",
    "interrupts", "peripherals", "instructions", "transmission", "multiplexer",
    "asynchronous", "synchronous", "programmable", "corresponding",
    "automatically", "simultaneously", "respectively", "approximately",
    "documentation", "communication", "compatibility", "functionality",
}


_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "docs_cache", "vocab.json")


@functools.lru_cache(maxsize=1)
def _freq() -> dict:
    """词 → 频次。来自语料里【本来就带空格】的那些文本。"""
    import json
    if os.path.exists(_CACHE):
        with open(_CACHE, encoding="utf-8") as f:
            return json.load(f)
    return build_vocab()


def prepare(texts) -> dict:
    """建索引时调用：先用【这批文本里本来就带空格的词】统计词频，再拿它去拆粘连词。

    顺序很关键 —— 词表必须先于拆分建好，而且只能从没坏的那部分文本统计。
    """
    import collections
    import json
    cnt: collections.Counter = collections.Counter()
    for t in texts:
        for w in re.findall(r"\b[A-Za-z]{2,14}\b", t):
            cnt[w.lower()] += 1
    vocab = {w: n for w, n in cnt.items() if n >= 3}
    os.makedirs(os.path.dirname(_CACHE), exist_ok=True)
    with open(_CACHE, "w", encoding="utf-8") as f:
        json.dump(vocab, f)
    _freq.cache_clear()
    return vocab


def build_vocab(chunks_path: str | None = None) -> dict:
    """从索引块里统计词频，存成 docs_cache/vocab.json。"""
    import collections
    import json
    chunks_path = chunks_path or os.path.join(
        os.path.dirname(_CACHE), "chunks.json")
    with open(chunks_path, encoding="utf-8") as f:
        chunks = json.load(f)["chunks"]
    cnt: collections.Counter = collections.Counter()
    for c in chunks:
        # 只统计【已经被空格分开】的纯字母词；粘连词本身不该进词表
        for w in re.findall(r"\b[A-Za-z]{2,14}\b", c["text"]):
            cnt[w.lower()] += 1
    # 出现 <3 次的多半是 OCR 噪声或粘连碎片，剔掉
    vocab = {w: n for w, n in cnt.items() if n >= 3}
    os.makedirs(os.path.dirname(_CACHE), exist_ok=True)
    with open(_CACHE, "w", encoding="utf-8") as f:
        json.dump(vocab, f)
    return vocab


def _words() -> frozenset[str]:
    return frozenset(_freq())


# 两字母虚词。词表里 3 字母以下的词太杂（a/i/ab/ad…），全放进去会切出噪声，
# 所以只白名单这些 —— 它们恰恰是粘连句子里必然出现的连接词。
# 第一版漏了它们，结果 "…Regulatorispoweredup" 卡在 "is" 上整体放弃。
_SHORT = {"is", "to", "of", "in", "on", "at", "by", "as", "if", "it",
          "or", "be", "do", "no", "up", "an", "we", "he", "so", "us"}


def _split(token: str) -> list[str] | None:
    """带记忆化的回溯切分。切不干净就返回 None —— 宁可不动，也不要切错。

    为什么不用贪心：贪心最长匹配【不回溯】，一步走错就整体放弃，
    哪怕存在合法切法。实测第一版因此漏掉了一半的粘连词。
    """
    vocab = _words()
    if not vocab:
        return None
    low = token.lower()
    n = len(low)

    import math
    freq = _freq()
    total = sum(freq.values()) or 1

    # ★ 第二次踩坑：用 Σ log(词频) 打分，切出来是
    #       "Interrupt" → "In ter rupt"
    #   因为三个词的对数【和】大于一个词的对数 —— 这个打分天然偏爱切得碎。
    #   （"ter"/"rupt" 会在词表里，是因为 PDF 换行连字符 "In-\nterrupt"
    #     被上游拼成了碎片，语料里真的有这两个"词"。）
    #
    # 正确的是一元语言模型：Σ log(P(w))，P = 词频/总词数。
    # 每个 log(P) 都是【负数】，所以多切一个词就多一份惩罚，
    # 只有当碎片各自都足够常见时才划算。
    #       log P(interrupt) = -5.1
    #       log P(in)+log P(ter)+log P(rupt) = -4.3-9.2-9.2 = -22.7   ← 差远了
    # 这就是 Norvig 分词器的做法，词数惩罚是概率本身带来的，不用额外调参。

    @functools.lru_cache(maxsize=None)
    def best(i: int):
        """返回 (总得分, 切点)。得分 = Σ log(P(词))，越大越好。"""
        if i == n:
            return (0.0, ())
        top = None
        for j in range(n, i, -1):
            w = low[i:j]
            ok = (len(w) >= 3 and w in freq) or (len(w) == 2 and w in _SHORT)
            if not ok:
                continue
            rest = best(j)
            if rest is None:
                continue
            score = math.log(freq.get(w, 1) / total) + rest[0]
            if top is None or score > top[0]:
                top = (score, (j,) + rest[1])
        return top

    r = best(0)
    best.cache_clear()
    cuts = r[1] if r else None
    if cuts is None or len(cuts) < 2:
        return None
    out, prev = [], 0
    for c in cuts:
        out.append(token[prev:c])
        prev = c
    return out


def deglue(text: str) -> tuple[str, int]:
    """返回 (处理后的文本, 拆开的词数)。"""
    n = 0

    def repl(m: re.Match) -> str:
        nonlocal n
        tok = m.group(0)
        if tok.lower() in _KEEP or tok.lower() in _freq():
            return tok                               # 本来就是个合法长词
        parts = _split(tok)
        if not parts:
            return tok
        n += 1
        return " ".join(parts)

    return _CANDIDATE.sub(repl, text), n


if __name__ == "__main__":
    import json
    samples = [
        "GPIO_PINn_INT_TYPE Interrupttypeselection. 0: GPIOinterruptdisabled",
        "RepresentswhetherFlashVoltageRegulatorispoweredup",
        "SetthisbittoenableManualEncryptionunder",
        "The SPI_MEM_CTRL register controls configuration of the peripheral",   # 不该动
        "AbnormalInterruptSummary RawInterruptStatus DataLengthCode",
    ]
    for s in samples:
        out, k = deglue(s)
        flag = "（未改动）" if k == 0 else f"（拆开 {k} 个）"
        print(f"  {flag}\n    前: {s}\n    后: {out}\n")
