"""「评测看的」== 「生产送的」—— 2026-10-06 两个 bug 的回归断言。

【事故】
「esp32 工作最大电流是多少」被拒答。真答案 Cumulative IO output current — 1500 mA
在命中块的第 1368 字符，检索排 top1，可 lookup 只送 text[:900]、answer 只送 [:1200]。
而评测判据查的是 chunk["text"] 全文 —— 被测对象和生产路径不是同一个东西，
跑一万道也测不出来。

【这里守三件事】
  ① 片段长度：docs_rag.SNIPPET_CHARS 存在；lookup / answer 送出去的就是 text[:SNIPPET_CHARS]
     （行为断言 + 源码里不再有写死的 [:900] / [:1200]）
  ② ★ 防漂移：三个评测脚本的判据长度 == docs_rag.SNIPPET_CHARS。
     不只比数值 —— 把常量改成别的值，判据必须跟着变（证明是读出来的，不是抄过去的）
  ③ Bug B：一级章节标题（5 Electrical Characteristics）是切点；
     正文 / 寄存器位图 / 引脚表 / 每页页眉都不能当切点

最后一节查真索引缓存（存在才查，不加载模型）：块长 <= SNIPPET_CHARS、
块数与向量数一致、最大电流答案落在送出去的那段里、电气特性不再和蓝牙粘在一块。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fakes                                       # noqa: E402
from fakes import check                            # noqa: E402

import docs_rag                                    # noqa: E402
from eval import run_gen_eval, run_rag_eval, run_typed_eval   # noqa: E402

MUST = "Cumulative IO output current"


def _hit(text: str, no: int = 1) -> dict:
    return {"source": "fake.pdf", "score": 0.9, "text": text, "编号": no}


def _placed(at: int, total: int) -> str:
    """长 total 的文本，MUST 从第 at 个字符开始。"""
    s = "x" * at + MUST
    return s + "y" * max(0, total - len(s))


# ══════════════════════════════════════════ ① 生产送出去的长度

print("① SNIPPET_CHARS 存在，且 lookup / answer 真的按它送")
snip = getattr(docs_rag, "SNIPPET_CHARS", None)
check("docs_rag.SNIPPET_CHARS 存在且是 int", isinstance(snip, int), True)
if not isinstance(snip, int):
    fakes.done()
check("SNIPPET_CHARS >= MAX_CHARS（至少不比块本身短）", snip >= docs_rag.MAX_CHARS, True)

for fn in (docs_rag.lookup, docs_rag.answer):
    src = inspect.getsource(fn)
    check(f"{fn.__name__} 源码里没有写死的 [:900] / [:1200]",
          bool(re.search(r"\[:\s*(900|1200)\s*\]", src)), False)
    check(f"{fn.__name__} 源码里没有任何 text[:<数字>] 截断",
          bool(re.search(r"""\[["']text["']\]\[:\s*\d+\s*\]""", src)), False)
    check(f"{fn.__name__} 源码引用了 SNIPPET_CHARS", "SNIPPET_CHARS" in src, True)

# 行为断言：桩掉翻译与检索，看 lookup 摘要里到底有什么
long_text = _placed(1368, snip + 300)          # 答案在 1368，尾巴超出 SNIPPET_CHARS
tail = "TAIL_BEYOND_SNIPPET"
long_text = long_text[:snip] + tail + long_text[snip + len(tail):]

_saved = (docs_rag.translate_query, docs_rag.search, docs_rag._index_json, docs_rag.expand_query)


async def _ident(q):
    return q


async def _no_expand(q, n=3):
    return [q]            # 多查询（2026-10-07）后 lookup/answer 会先调 expand_query —— 不桩就真调模型

docs_rag.translate_query = _ident
docs_rag.expand_query = _no_expand
docs_rag.search = lambda q, k=docs_rag.TOP_K: [_hit(long_text)]
docs_rag._index_json = lambda: pathlib.Path(__file__)     # 「索引存在」
out = asyncio.run(docs_rag.lookup("esp32 工作最大电流是多少"))
check("lookup：第 1368 字符的答案送到了摘要里", MUST in out["摘要"], True)
check("lookup：超出 SNIPPET_CHARS 的部分没送", tail in out["摘要"], False)
check("lookup：送出的正是 text[:SNIPPET_CHARS]", long_text[:snip] in out["摘要"], True)
check("lookup 返回字段只增不删（graph.py 依赖）",
      {"命中数", "查询", "检索用查询", "最高分", "疑似没有", "摘要"} <= set(out), True)

# answer：替掉 ClaudeSDKClient，抓真正发给模型的 prompt
import claude_agent_sdk                            # noqa: E402

seen: list[str] = []


class _Cli:
    def __init__(self, options=None):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, text):
        seen.append(text)

    async def receive_response(self):
        return
        yield                                      # 空异步生成器


_old_cli = claude_agent_sdk.ClaudeSDKClient
claude_agent_sdk.ClaudeSDKClient = _Cli
try:
    res = asyncio.run(docs_rag.answer("esp32 工作最大电流是多少"))
finally:
    claude_agent_sdk.ClaudeSDKClient = _old_cli
    (docs_rag.translate_query, docs_rag.search, docs_rag._index_json,
     docs_rag.expand_query) = _saved
prompt = seen[0] if seen else ""
check("answer：抓到了发给模型的 prompt", bool(prompt), True)
check("answer：第 1368 字符的答案进了 prompt", MUST in prompt, True)
check("answer：超出 SNIPPET_CHARS 的部分没进 prompt", tail in prompt, False)
check("answer 返回字段只增不删",
      {"能答", "答案", "引用", "为什么不能答", "命中", "查询"} <= set(res), True)


# ══════════════════════════════════════════ ② 评测判据长度 == SNIPPET_CHARS

print("② ★ 评测判据看的长度 == docs_rag.SNIPPET_CHARS（防漂移的核心）")


def _probe_len() -> int | None:
    """二分出 run_rag_eval 判据实际看到的长度：MUST 结尾落在第几个字符以内算命中。"""
    lo, hi = len(MUST), 20000
    if run_rag_eval.first_hit_rank([_hit(_placed(hi - len(MUST), hi))], (MUST,)):
        return None                                 # 不截断 = 全文视角
    while lo < hi:                                  # 找最大的 end 使命中
        mid = (lo + hi + 1) // 2
        if run_rag_eval.first_hit_rank([_hit(_placed(mid - len(MUST), mid))], (MUST,)):
            lo = mid
        else:
            hi = mid - 1
    return lo


check("run_rag_eval 判据长度 == SNIPPET_CHARS", _probe_len(), snip)

inside = [_hit(_placed(snip - len(MUST), snip + 100))]        # 恰好收尾在边界内
outside = [_hit(_placed(snip - len(MUST) + 1, snip + 100))]   # 越界 1 个字符
check("边界内：生产视角命中", run_rag_eval.first_hit_rank(inside, (MUST,)), 1)
check("越界 1 字符：生产视角不命中", run_rag_eval.first_hit_rank(outside, (MUST,)), None)
check("越界 1 字符：全文视角仍命中（对照指标还在）",
      run_rag_eval.first_hit_rank(outside, (MUST,), full=True), 1)
check("hit() 同口径", (run_rag_eval.hit(inside, (MUST,)),
                       run_rag_eval.hit(outside, (MUST,))), (True, False))


def _cite(hits):
    return run_gen_eval.cited_supports({"命中": hits, "引用": [1]}, (MUST,))


check("生成侧引用判据：边界内算支持", _cite(inside), True)
check("生成侧引用判据：越界 1 字符不算支持", _cite(outside), False)
check("生成侧引用判据：没引用这块就不算",
      run_gen_eval.cited_supports({"命中": inside, "引用": [2]}, (MUST,)), False)

loc = run_typed_eval.answer_pos(outside, (MUST,))
check("位置度量：越界题的结束偏移 > SNIPPET_CHARS（会被计入「截断」）",
      loc is not None and loc[1] > snip, True)

# 改常量，判据必须跟着变 —— 证明是读 docs_rag 的，而不是抄了个同样的数
docs_rag.SNIPPET_CHARS = 200
try:
    check("改成 200 后 run_rag_eval 判据跟着变", _probe_len(), 200)
    check("改成 200 后生成侧引用判据跟着变",
          _cite([_hit(_placed(201 - len(MUST), 400))]), False)
finally:
    docs_rag.SNIPPET_CHARS = snip

# run_typed_eval 不在列：它有 hits[0]['text'][:48] 这种【打印用】的切片，
# 判据本身走 run_rag_eval.first_hit_rank，已由上面的行为断言覆盖
for mod in (run_rag_eval, run_gen_eval):
    src = pathlib.Path(mod.__file__).read_text(encoding="utf-8")
    check(f"{pathlib.Path(mod.__file__).name} 里没有写死的 text[:<数字>]",
          bool(re.search(r"""\[["']text["']\]\[:\s*\d+\s*\]""", src)), False)


# ══════════════════════════════════════════ ③ Bug B：一级章节标题

print("③ _SECTION / _structural_chunk 认一级标题，且不误伤")
CHAPS = frozenset({"5 Electrical Characteristics", "39 On-Chip Sensors"})


def _starts(body: str, chapters=CHAPS) -> list[str]:
    """每个块的首行。"""
    return [c.split("\n", 1)[0].strip() for c in docs_rag._structural_chunk(body, chapters)]


def _is_cut(line: str, chapters=CHAPS) -> bool:
    body = f"4.3.3.2 Previous Section\nfiller text line\n{line}\nmore text after\n"
    return line.split("\n", 1)[0].strip() in _starts(body, chapters)


check("认：5 Electrical Characteristics", _is_cut("5 Electrical Characteristics"), True)
check("认：39 On-Chip Sensors", _is_cut("39 On-Chip Sensors"), True)
check("不认：3 bits are reserved 0", _is_cut("3 bits are reserved 0"), False)
check("二级章节号照旧是切点", _is_cut("5.1 Absolute Maximum Ratings"), True)
# 下面是改动前索引里实测到的真实误伤形状
check("不认：寄存器位图跨行 31\\nSENS_SARADC_RESET（\\s 跨行的坑）",
      _is_cut("31\nSENS_SARADC_RESET", frozenset({"31 SENS_SARADC_RESET"})), False)
check("不认：引脚表行 26 RTC_GPIO20 USB_D+ ADC2_CH9", _is_cut("26 RTC_GPIO20 USB_D+ ADC2_CH9"), False)
check("不认：表格枚举值 0 Increment", _is_cut("0 Increment"), False)
check("不认：形状像标题但不在目录里（2 Pins，白名单没有）", _is_cut("2 Pins"), False)

# 每页页眉重复章节名：只切第一次，不把跨页的表拦腰切断
page = ("4.3.3.2 Bluetooth LE Link Controller\n• feature\n"
        "5 Electrical Characteristics\n5.1 Absolute Maximum Ratings\nTable 5-1 start\n"
        "Espressif Systems 59\nSubmit Documentation Feedback\nESP32-S3 Series Datasheet v2.2\n"
        "5 Electrical Characteristics\nCont’d from previous page\n"
        f"{MUST} — 1500 mA\n")
st = _starts(page)
check("页眉重复的章节名只切一次", st.count("5 Electrical Characteristics"), 1)
blk = [c for c in docs_rag._structural_chunk(page, CHAPS) if "Table 5-1 start" in c]
check("跨页的表没被页眉切断（Table 5-1 和续页内容在同一块）",
      bool(blk) and MUST in blk[0], True)
check("电气特性不再和上一节蓝牙粘在同一块",
      any("Bluetooth" in c and "Electrical Characteristics" in c
          for c in docs_rag._structural_chunk(page, CHAPS)), False)
check("不给目录白名单 = 改动前行为（一级标题不切）",
      "5 Electrical Characteristics" in _starts(page, frozenset()), False)

print("③b _SECTION 只判形状（白名单之前那一层）")
S = docs_rag._SECTION
check("形状认：5 Electrical Characteristics", bool(S.search("5 Electrical Characteristics")), True)
check("形状认：39 On-Chip Sensors", bool(S.search("39 On-Chip Sensors")), True)
check("形状不认：3 bits are reserved 0", bool(S.search("3 bits are reserved 0")), False)
check("形状不认：31\\nSENS_SARADC_RESET（[ \\t] 不跨行）",
      bool(S.search("31\nSENS_SARADC_RESET")), False)
check("形状不认：以页码结尾的目录行 5 Electrical Characteristics 64",
      bool(S.search("5 Electrical Characteristics 64")), False)
check("管脚表行 3 VDD3P3 Power 不切（形状能认，靠白名单挡）",
      _is_cut("3 VDD3P3 Power"), False)


def _old_structural_chunk(text: str) -> list[str]:
    """改动前（HEAD 70810a2）的 _structural_chunk 原样照抄，作「不传 chapters」的参照。"""
    old = re.compile(r"^\d+\.\d+(?:\.\d+)*\s", re.MULTILINE)
    starts = [m.start() for m in old.finditer(text)]
    if not starts:
        return [text]
    out = []
    for a, b in zip(starts, starts[1:] + [len(text)]):
        block = text[a:b].strip()
        if not block:
            continue
        if len(block) <= docs_rag.MAX_CHARS:
            out.append(block)
            continue
        head = block.split("\n", 1)[0].strip()[:100] if docs_rag.CHUNK_HEADER else ""
        for i in range(0, len(block), docs_rag.MAX_CHARS):
            piece = block[i:i + docs_rag.MAX_CHARS]
            if i and head:
                piece = f"{head}（续）\n{piece}"
            out.append(piece)
    return out


mixed = (page + "3 VDD3P3 Power\n26 RTC_GPIO20 USB_D+ ADC2_CH9\n0 Increment\n31\nSENS_X\n"
         "39 On-Chip Sensors\n39.1 Overview\n" + "long body line\n" * 300
         + "39.2 Next\nshort\n")
check("不传 chapters：分块与改动前逐字一致",
      docs_rag._structural_chunk(mixed) == _old_structural_chunk(mixed), True)
check("不传 chapters：无章节号的文本照旧整段返回",
      docs_rag._structural_chunk("no headings here\n5 Electrical Characteristics\n"),
      _old_structural_chunk("no headings here\n5 Electrical Characteristics\n"))

toc = docs_rag._toc_chapters("Contents\n1 ESP32-S3 Series Comparison 13\n"
                             "5 Electrical Characteristics 59\n3 bits are reserved 0\n"
                             "5.1 Absolute Maximum Ratings 59\n")
check("_toc_chapters 只收一级目录行并去掉页码",
      toc, frozenset({"1 ESP32-S3 Series Comparison", "5 Electrical Characteristics"}))


# ══════════════════════════════════════════ ④ 真索引（缓存存在才查）

print("④ 真索引缓存（不存在就跳过，不加载模型）")
idx, vec = docs_rag._index_json(), docs_rag._vecs_npy()
if not idx.exists():
    print(f"  （跳过：{idx.name} 不存在）")
else:
    chunks = json.loads(idx.read_text(encoding="utf-8"))["chunks"]
    longest = max(len(c["text"]) for c in chunks)
    check(f"所有块长 <= SNIPPET_CHARS（最长 {longest}），即整块送出", longest <= snip, True)
    if vec.exists():
        import numpy as np
        check("块数 == 向量数（改分块没删缓存时这里常会红）",
              len(chunks), int(np.load(vec, mmap_mode="r").shape[0]))
    holders = [c["text"] for c in chunks if MUST.lower() in c["text"].lower()]
    check("最大电流的 must 串恰好在 1 个块里", len(holders), 1)
    if holders:
        off = holders[0].lower().find(MUST.lower())
        check(f"最大电流答案（第 {off} 字符）落在送出去的那段里",
              off + len(MUST) <= snip, True)
    check("没有块同时含蓝牙链路层和 5 Electrical Characteristics 标题",
          any("Bluetooth LE Link Controller" in c["text"]
              and re.search(r"^5 Electrical Characteristics\s*$", c["text"], re.M)
              for c in chunks), False)

fakes.done()
