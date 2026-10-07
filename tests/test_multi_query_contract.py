"""多查询的契约断言 —— 「评测走的检索」== 「生产走的检索」（2026-10-07）。

【为什么】上一轮的事故是评测查全文、生产送截断版。本轮同形的坑：
多查询要调模型生成变体（async），而评测原来直接调同步的 search()。
变体只加在 lookup() 里的话，评测继续测单 query —— 改进测不出、回归也测不出。

【这里守五件事】
  ① search_multi 是同步纯函数：不是 coroutine，不调模型
  ② 合并规则写死：同块多 query 命中取最高分；按分数降序；长度 <= k；
     search_multi([q]) == search(q)；k 截短与取前缀一致
  ③ ★ lookup / answer / 评测 三处走的是同一个 docs_rag.search_multi
  ④ expand_query 降级：任何异常 / 解析失败都返回 [query]；中文失败时退回翻译；
     英文原 query 固定第一条，且三个角度不能被截掉
  ⑤ 评测的变体缓存：缺失或题目 query 已改 → 大声失败，不静默退回单 query
  ⑥ ★ 开关 MULTI_QUERY 默认关（2026-10-07 用户裁决：多查询是负结果，生产不启用）：
     关时 lookup / answer 不调 expand_query，走 translate_query → search_multi([q])；
     评测主指标跟开关走（prod_multi()），默认 = 单 query。
     ③④ 里涉及多查询的断言都【显式打开开关】再测，测完恢复。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import fakes                                       # noqa: E402
from fakes import check                            # noqa: E402

import claude_agent_sdk                            # noqa: E402
import docs_rag                                    # noqa: E402
from eval import run_rag_eval                      # noqa: E402


def _h(text: str, score: float, src: str = "fake.pdf") -> dict:
    return {"score": score, "语义": score, "关键词": 0.0, "source": src, "text": text}


class _BoomCli:
    """任何模型调用都炸 —— 纯函数里出现模型调用就会被它抓到。"""
    def __init__(self, *a, **kw):
        raise RuntimeError("纯函数里不许调模型")


def _cli_returning(reply: str):
    class _Cli:
        def __init__(self, options=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, text):
            pass

        async def receive_response(self):
            yield claude_agent_sdk.AssistantMessage(
                content=[claude_agent_sdk.TextBlock(text=reply)], model="fake")
    return _Cli


_saved = {n: getattr(docs_rag, n) for n in
          ("search", "search_multi", "expand_query", "translate_query", "_index_json",
           "MULTI_QUERY")
          if hasattr(docs_rag, n)}
_old_cli = claude_agent_sdk.ClaudeSDKClient


def _restore():
    for n, f in _saved.items():
        setattr(docs_rag, n, f)
    claude_agent_sdk.ClaudeSDKClient = _old_cli


# ══════════════════════════════════════════ ① 同步纯函数

print("① search_multi 存在、同步、不调模型")
sm = getattr(docs_rag, "search_multi", None)
check("docs_rag.search_multi 存在", callable(sm), True)
if not callable(sm):
    fakes.done()
check("search_multi 不是 coroutine（评测是同步调用）", inspect.iscoroutinefunction(sm), False)
check("search_multi 的 k 默认值 == TOP_K",
      inspect.signature(sm).parameters["k"].default, docs_rag.TOP_K)
check("expand_query 是 async（调模型）", inspect.iscoroutinefunction(docs_rag.expand_query), True)

# ══════════════════════════════════════════ ② 合并规则（桩掉 search）

print("\n② 合并规则")
TABLE = {
    "q1": [_h("A", 0.50), _h("B", 0.40), _h("C", 0.30)],
    "q2": [_h("B", 0.70), _h("D", 0.45), _h("A", 0.20)],
    "q3": [_h("E", 0.10)],
}
calls: list[tuple[str, int]] = []


def _fake_search(q, k=docs_rag.TOP_K):
    calls.append((q, k))
    return [dict(h) for h in TABLE.get(q, [])][:k]


docs_rag.search = _fake_search
claude_agent_sdk.ClaudeSDKClient = _BoomCli
try:
    out = sm(["q1", "q2", "q3"], k=4)
finally:
    _restore()
texts = [h["text"] for h in out]
check("同块被多 query 命中 → 取最高分（B 取 q2 的 0.70）",
      next(h["score"] for h in out if h["text"] == "B"), 0.70)
check("A 取 q1 的 0.50 而不是 q2 的 0.20", next(h["score"] for h in out if h["text"] == "A"), 0.50)
check("按分数降序", [h["score"] for h in out] == sorted((h["score"] for h in out), reverse=True), True)
check("长度 <= k（5 个不同块，k=4）", len(out), 4)
check("合并后的顺序 B A D C", texts, ["B", "A", "D", "C"])
check("去重：没有重复块", len(texts), len(set(texts)))
check("每个 query 都按同一个 k 检索", all(k == 4 for _, k in calls), True)
b = next(h for h in out if h["text"] == "B")
check("hit 记录了给出最高分的 query", b.get("查询"), "q2")
check("hit 记录了所有召回过它的 query", b.get("命中查询"), ["q1", "q2"])
check("纯函数：全程没碰模型（_BoomCli 未触发）", True, True)

calls.clear()
docs_rag.search = _fake_search
try:
    sm(["q1", "", "q1", "q2"], k=4)
finally:
    _restore()
check("空串和重复 query 跳过", [q for q, _ in calls], ["q1", "q2"])

docs_rag.search = _fake_search
try:
    check("空列表 → []", sm([], k=4), [])
finally:
    _restore()

# 同块不同来源 = 不同块（身份 = source + text）
TABLE["q4"] = [_h("A", 0.9, src="other.pdf")]
docs_rag.search = _fake_search
try:
    out = sm(["q1", "q4"], k=10)
finally:
    _restore()
check("同文本不同来源不合并", sum(1 for h in out if h["text"] == "A"), 2)

# 真索引（存在才查）：单 query 等价 + k 截短一致
if docs_rag._index_json().exists():
    q = "GPIO interrupt configuration register"
    one, ref = sm([q], k=5), docs_rag.search(q, k=5)
    check("真索引：search_multi([q]) 与 search(q) 逐块一致",
          [(h["source"], h["text"], round(h["score"], 6)) for h in one],
          [(h["source"], h["text"], round(h["score"], 6)) for h in ref])
    qs = ["ESP32-S3 maximum operating current rating",
          "absolute maximum ratings IO output current",
          "how much current can the IO pins sink in total"]
    k5, k4 = sm(qs, k=5), sm(qs, k=4)
    check("真索引：search_multi(qs,5)[:4] == search_multi(qs,4)（评测 k=5 的前 4 就是生产看到的）",
          [h["text"] for h in k5[:4]], [h["text"] for h in k4])
else:
    print("  （索引缓存不存在，跳过真索引断言）")

# ══════════════════════════════════════════ ③ 同一个检索函数

print("\n③ lookup / answer / 评测 走同一个 docs_rag.search_multi")
used: list[str] = []


def _spy_multi(queries, k=docs_rag.TOP_K):
    used.append("search_multi")
    return [{**_h("Cumulative IO output current 1500 mA", 0.9), "查询": queries[0], "命中查询": queries[:1]}]


def _spy_single(q, k=docs_rag.TOP_K):
    used.append("search")
    return [_h("single", 0.9)]


async def _variants(q, n=3):
    return [q, "manual wording", "plain words"]


async def _ident(q):
    return q


class _SilentCli:
    def __init__(self, options=None):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def query(self, text):
        pass

    async def receive_response(self):
        return
        yield


docs_rag.search_multi, docs_rag.search = _spy_multi, _spy_single
docs_rag.expand_query, docs_rag.translate_query = _variants, _ident
docs_rag.MULTI_QUERY = True          # 多查询路径：显式打开开关再测
docs_rag._index_json = lambda: pathlib.Path(__file__)
claude_agent_sdk.ClaudeSDKClient = _SilentCli
try:
    used.clear()
    lk = asyncio.run(docs_rag.lookup("esp32 工作最大电流是多少"))
    check("lookup 调的是 search_multi，没有直接调 search", used, ["search_multi"])
    check("lookup 返回字段只增不删（graph.py 依赖）",
          {"命中数", "查询", "检索用查询", "最高分", "疑似没有", "摘要"} <= set(lk), True)
    check("lookup「检索用查询」仍是字符串（graph.py 当字符串用）", isinstance(lk["检索用查询"], str), True)
    used.clear()
    an = asyncio.run(docs_rag.answer("esp32 工作最大电流是多少"))
    check("answer 调的是 search_multi，没有直接调 search", used, ["search_multi"])
    check("answer 返回字段只增不删",
          {"能答", "答案", "引用", "为什么不能答", "命中", "查询"} <= set(an), True)

    # 评测：variants_for 读一份临时变体文件
    tmp = pathlib.Path(tempfile.mkdtemp()) / "qv.json"
    tmp.write_text(json.dumps({"variants": {"x": {"query": "Q", "variants": ["Q", "Q2"]}}}))
    old_vp, run_rag_eval.VARIANTS = run_rag_eval.VARIANTS, tmp
    try:
        used.clear()
        run_rag_eval.retrieve("x", "Q", 5, multi=True)
        check("评测 retrieve(multi=True) 调的是同一个 docs_rag.search_multi", used, ["search_multi"])
        used.clear()
        run_rag_eval.retrieve("x", "Q", 5, multi=False)
        check("评测 retrieve(multi=False) 是单 query 对照（search）", used, ["search"])
    finally:
        run_rag_eval.VARIANTS = old_vp
finally:
    _restore()

# 源码层：三个评测脚本除 retrieve 的对照分支外，不再直接调 docs_rag.search(
import re                                          # noqa: E402
for name in ("run_rag_eval", "run_typed_eval", "run_rag_holdout"):
    src = (HERE.parent / "eval" / f"{name}.py").read_text("utf-8")
    n = len(re.findall(r"docs_rag\.search\(", src))
    check(f"eval/{name}.py 里直接调 docs_rag.search( 的次数", n, 1 if name == "run_rag_eval" else 0)
    if name != "run_rag_eval":
        check(f"eval/{name}.py 用 retrieve(...) 检索", "retrieve(" in src, True)

# ══════════════════════════════════════════ ④ expand_query 降级与角度

print("\n④ expand_query 降级")


def _expand_with(cli, q):
    claude_agent_sdk.ClaudeSDKClient = cli
    try:
        return asyncio.run(_saved["expand_query"](q))
    finally:
        _restore()


check("模型调用抛异常 → [query]", _expand_with(_BoomCli, "Q en"), ["Q en"])
check("输出不是 JSON → [query]", _expand_with(_cli_returning("sorry, no"), "Q en"), ["Q en"])
check("输出是空数组 → [query]", _expand_with(_cli_returning("[]"), "Q en"), ["Q en"])
check("中文 query 失败 → [原 query]（再由调用方退回翻译）",
      _expand_with(_BoomCli, "最大电流是多少"), ["最大电流是多少"])

ok = _expand_with(_cli_returning('["Q en", "manual wording", "plain words"]'), "Q en")
check("英文：原 query 固定第一条", ok[0], "Q en")
check("英文：三个角度都在", ok, ["Q en", "manual wording", "plain words"])
# 模型的「直译」和原 query 只差大小写/标点时，不能把第三个角度（大白话）挤掉
para = _expand_with(_cli_returning('["q EN?", "manual wording", "plain words"]'), "Q en")
check("英文：直译与原 query 略有出入时，手册措辞和大白话两个角度都还在",
      {"manual wording", "plain words"} <= set(para), True)
check("英文：变体数不超过 3", len(para) <= 3, True)
zh = _expand_with(_cli_returning('["max current", "absolute maximum ratings", "how much current"]'),
                  "最大电流是多少")
check("中文：一次调用直接得到英文变体", zh, ["max current", "absolute maximum ratings", "how much current"])
mixed = _expand_with(_cli_returning('["max current", "最大电流", "how much current"]'), "最大电流是多少")
check("中文：没翻干净的那条被丢掉", "最大电流" in mixed, False)

# _retrieval_queries：扩展失败退回翻译
async def _fail_expand(q, n=3):
    return [q]


async def _tr(q):
    return "TRANSLATED"

docs_rag.expand_query, docs_rag.translate_query = _fail_expand, _tr
docs_rag.MULTI_QUERY = True          # 退回翻译是开关打开时的分支
try:
    check("扩展失败时退回 translate_query（中文仍能被翻成英文）",
          asyncio.run(docs_rag._retrieval_queries("最大电流是多少")), ["TRANSLATED"])
finally:
    _restore()

# ══════════════════════════════════════════ ⑤ 变体缓存

print("\n⑤ 评测的变体缓存")
tmp = pathlib.Path(tempfile.mkdtemp()) / "qv.json"
tmp.write_text(json.dumps({"variants": {
    "a": {"query": "old query", "variants": ["old query", "v2"]},
    "b": {"query": "Q", "variants": ["Q", "v2"]}}}))
old_vp, run_rag_eval.VARIANTS = run_rag_eval.VARIANTS, tmp
try:
    check("query 对得上 → 返回变体", run_rag_eval.variants_for("b", "Q"), ["Q", "v2"])
    check("题目 query 已改、变体是旧的 → None", run_rag_eval.variants_for("a", "new query"), None)
    check("缺失 → None", run_rag_eval.variants_for("zzz", "Q"), None)
    check("missing_variants 列出缺失和过期的",
          run_rag_eval.missing_variants([("a", "new query"), ("b", "Q"), ("zzz", "x")]), ["a", "zzz"])
    try:
        run_rag_eval.retrieve("zzz", "x", 5, multi=True)
        raised = False
    except KeyError:
        raised = True
    check("retrieve(multi=True) 缺变体时抛错，不退回单 query", raised, True)
finally:
    run_rag_eval.VARIANTS = old_vp

# 仓库里的变体文件（存在才查）：不许有降级产物、全英文、query 与题单一致
qv = HERE.parent / "eval" / "query_variants.json"
if qv.exists():
    from eval.run_gen_eval import ANSWERABLE, REFUSABLE   # noqa: E402
    store = json.loads(qv.read_text("utf-8"))["variants"]
    cur = {c[0]: c[2] for c in (*ANSWERABLE, *REFUSABLE)}
    check("变体文件里的 id 都在题单里", sorted(set(store) - set(cur)), [])
    check("变体文件里没有过期 query", sorted(i for i, v in store.items() if cur.get(i) != v["query"]), [])
    check("每题至少 2 个变体（只有 1 个 = 扩展降级，不许入库）",
          sorted(i for i, v in store.items() if len(v["variants"]) < 2), [])
    check("变体全英文", sorted(i for i, v in store.items()
                               if any(docs_rag._CJK.search(x) for x in v["variants"])), [])
else:
    print("  （eval/query_variants.json 尚未生成，跳过）")

# ══════════════════════════════════════════ ⑥ 开关默认关

print("\n⑥ MULTI_QUERY 默认关：生产走单 query")
check("docs_rag.MULTI_QUERY 存在且默认 False", getattr(docs_rag, "MULTI_QUERY", None), False)

calls: list[tuple] = []


async def _count_expand(q, n=3):
    calls.append(("expand_query", q))
    return [q, "manual wording", "plain words"]


async def _tr_en(q):
    calls.append(("translate_query", q))
    return "EN " + q


def _spy_multi_args(queries, k=docs_rag.TOP_K):
    calls.append(("search_multi", list(queries)))
    return [{**_h("Cumulative IO output current 1500 mA", 0.9), "查询": queries[0], "命中查询": queries[:1]}]


docs_rag.expand_query, docs_rag.translate_query = _count_expand, _tr_en
docs_rag.search_multi = _spy_multi_args
docs_rag._index_json = lambda: pathlib.Path(__file__)
claude_agent_sdk.ClaudeSDKClient = _SilentCli
try:
    q = "esp32 工作最大电流是多少"
    calls.clear()
    lk = asyncio.run(docs_rag.lookup(q))
    check("默认关：lookup 不调 expand_query",
          [c for c in calls if c[0] == "expand_query"], [])
    check("默认关：lookup 走 translate_query → search_multi([译文]) 单 query",
          calls, [("translate_query", q), ("search_multi", ["EN " + q])])
    check("默认关：lookup「检索变体」只有一条", lk.get("检索变体"), ["EN " + q])
    calls.clear()
    asyncio.run(docs_rag.answer(q))
    check("默认关：answer 不调 expand_query",
          [c for c in calls if c[0] == "expand_query"], [])
    check("默认关：answer 检索只送一条 query",
          [c[1] for c in calls if c[0] == "search_multi"], [["EN " + q]])
    check("默认关：_retrieval_queries 只返回译文",
          asyncio.run(docs_rag._retrieval_queries(q)), ["EN " + q])
    # 对照：同一套桩打开开关就会调 expand_query —— 证明上面的「不调」不是桩没生效
    docs_rag.MULTI_QUERY = True
    calls.clear()
    asyncio.run(docs_rag.lookup(q))
    check("打开开关：lookup 调 expand_query（对照，证明桩生效）",
          [c[0] for c in calls if c[0] == "expand_query"], ["expand_query"])
finally:
    _restore()
check("_restore 后开关回到 False", docs_rag.MULTI_QUERY, False)

# 评测主指标跟开关走：默认 = 单 query
check("评测 prod_multi() 默认 False（主指标 = 单 query = 生产）", run_rag_eval.prod_multi(), False)
docs_rag.MULTI_QUERY = True
try:
    check("开关打开时 prod_multi() 跟着变", run_rag_eval.prod_multi(), True)
finally:
    _restore()
for name in ("run_rag_eval", "run_typed_eval", "run_rag_holdout"):
    src = (HERE.parent / "eval" / f"{name}.py").read_text("utf-8")
    check(f"eval/{name}.py 主指标跟 prod_multi() 走（retrieve(..., multi=P)）",
          "P = prod_multi()" in src and "multi=P" in src, True)
gsrc = (HERE.parent / "eval" / "run_gen_eval.py").read_text("utf-8")
check("eval/run_gen_eval.py 只在 --multi 下打开开关",
      "if a.multi:\n        docs_rag.MULTI_QUERY = True" in gsrc, True)
check("eval/run_gen_eval.py 只在多查询时替换 expand_query",
      "if multi and not a.live_expand:" in gsrc, True)

fakes.done()
