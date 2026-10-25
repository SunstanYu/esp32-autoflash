"""成本埋点的契约测试（2026-10-16）。全打桩：不调模型、不碰板子、断网也该绿。

【守什么】计划文档 .claude/handoffs/2026-10-16-成本埋点-计划.md 的验收清单：
  ① from_result 纯函数（A1）：正常 rm、字段缺失、total_cost_usd=None、形状不对 → malformed
  ② summarize / Ledger.snapshot 的 cost 段 schema（A4）
  ③ record() 绝不抛；埋点自身坏了计 record_errors（A3）
  ④ 归属：scope / gather / 兄弟 task / 不开 scope 落 DEFAULT / 多线程（A11）
  ⑤ ★ 七个调用点各自上报，恰好 1 条、usd 对得上（A2；变异 1–7）
  ⑥ ★ 埋点失败不影响主流程：坏 rm（ResultMessage 子类，只让成本属性抛）
     与「from_result 被打桩抛异常」两种，七个调用点返回值与正常时逐字段相同（A3；变异 9）
  ⑦ 单一出口：先收到 rm 再抛异常 / 超时 → 恰 1 条且 usd 不丢；answer 外抛 → interrupted
  ⑧ 英文 query 的 translate_query 不调模型 → 不记账
  ⑨ run.build_record / run.run_graph（A4、变异 8、10）
  ⑩ ★ ContextVar 穿过真 LangGraph：graph.build() + fakes.sealed()（A13）
  ⑪ 向后兼容：旧 run / soak 记录 / 真实读者 decision_eval、report（A10）
  ⑫ cost.py 只 import 标准库（A12）

【坏 rm 为什么必须是 ResultMessage 子类】调用点用 isinstance(m, ResultMessage) 接 rm。
随便一个 __getattr__ 全抛的对象过不了这道筛，rm 仍是 None —— 测到的是「没收到」路径，
断言照样绿，是空测（reviewer r1 Q1）。所以每个坏 rm 用例都同时断言「ledger 里有该 site 的
error event」，证明炸点真的被 record 碰到了。
"""
from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import os
import pathlib
import sys
import tempfile
import threading

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "eval"))

os.environ.setdefault("ESP32_AUTOFLASH_TARGET", "selftest")
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                       # noqa: E402
from fakes import check, section                   # noqa: E402

import claude_agent_sdk                            # noqa: E402
from claude_agent_sdk import (AssistantMessage, ClaudeSDKError,   # noqa: E402
                              ResultMessage, TextBlock, ToolUseBlock)

try:
    import cost                                    # noqa: E402
except Exception as e:                             # 模块还没落地 → 一条明确的红，不是 skip
    check(f"cost.py 可导入（{type(e).__name__}: {e}）", False, True)
    fakes.done()

import diagnose                                    # noqa: E402
import docs_rag                                    # noqa: E402
import fixer                                       # noqa: E402
import review as _rv                               # noqa: E402

USD = 0.0123
USAGE = {"input_tokens": 100, "output_tokens": 20,
         "cache_read_input_tokens": 300, "cache_creation_input_tokens": 50}
TOK = {"input": 100, "output": 20, "cache_read": 300, "cache_creation": 50}
MODEL = "claude-sonnet-x"


def _mu(inp, out, cr, cc, usd):
    return {"inputTokens": inp, "outputTokens": out, "cacheReadInputTokens": cr,
            "cacheCreationInputTokens": cc, "costUSD": usd, "webSearchRequests": 0,
            "contextWindow": 200000, "maxOutputTokens": 8192}


def RM(**kw) -> ResultMessage:
    """真 dataclass —— 字段名变了这里就会红。"""
    base = dict(subtype="success", duration_ms=11, duration_api_ms=7, is_error=False,
                num_turns=1, session_id="s", total_cost_usd=USD, usage=dict(USAGE),
                model_usage={MODEL: _mu(100, 20, 300, 50, USD)})
    base.update(kw)
    return ResultMessage(**base)


def _boom_prop(name):
    def _get(self):
        raise RuntimeError(f"boom:{name}")
    return property(_get, lambda self, v: None)   # setter 吞掉，父类 __init__ 才能赋值


class BadRM(ResultMessage):
    """只让成本相关属性抛；infra_error_from_result 读的 terminal_reason / api_error_status /
    is_error / result / errors 保持正常，否则红在既有代码上而不是埋点上。"""
    usage = _boom_prop("usage")
    total_cost_usd = _boom_prop("total_cost_usd")
    model_usage = _boom_prop("model_usage")


def BAD() -> BadRM:
    return BadRM(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                 num_turns=1, session_id="s")


def quiet(*a, **k):
    pass


def _site_events(led, site):
    return [e for e in led.events if e.get("site") == site]


# ══════════════════════════════════════════ 假 SDK 客户端

def _cli(msgs, *, raise_after: BaseException | None = None, sleep_before: float = 0.0,
         sleep_after: float = 0.0):
    """按顺序吐 msgs；可选：吐之前睡（造超时）、吐完之后抛异常 / 再睡（rm 已到手后失败）。"""
    class _Cli:
        def __init__(self, options=None, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, text):
            pass

        async def receive_response(self):
            if sleep_before:
                await asyncio.sleep(sleep_before)
            for m in msgs:
                yield m
            if sleep_after:
                await asyncio.sleep(sleep_after)
            if raise_after is not None:
                raise raise_after
    return _Cli


_CLI_HOMES = (fixer, diagnose, _rv, claude_agent_sdk)   # docs_rag 是函数内 import，换 SDK 本体
_saved_cli = {m: m.ClaudeSDKClient for m in _CLI_HOMES}


def _install(cli):
    for m in _CLI_HOMES:
        m.ClaudeSDKClient = cli


def _uninstall():
    for m, c in _saved_cli.items():
        m.ClaudeSDKClient = c


def _text(t):
    return AssistantMessage(content=[TextBlock(text=t)], model="fake")


# 诊断要真的能解析出动作；_board_now 会真枚举 USB —— 打桩
diagnose._board_now = lambda: '{"设备": [], "结论": "（桩）"}'
_ACTION = "改代码" if "改代码" in diagnose.ACTIONS else next(iter(diagnose.ACTIONS))

DG_ARGS = dict(fix_round=1, max_rounds=3, reason="R", fix_hint="H",
               details={"k": "v"}, history=[], rounds=[])

_HITS = [{"score": 0.71, "语义": 0.71, "关键词": 0.0, "source": "fake.pdf",
          "text": "GPIO interrupt is configured via GPIO_PINn_INT_TYPE.",
          "查询": "GPIO interrupt configuration"}]
docs_rag.search_multi = lambda qs, k=docs_rag.TOP_K: [dict(h) for h in _HITS]
docs_rag.MULTI_QUERY = False

# 每个 site：(调用它的协程工厂, 正常回复的消息列表（不含 rm）)
SITES = {
    "fixer.fix": (
        lambda: fixer.fix("HINT", log=quiet),
        [AssistantMessage(content=[TextBlock(text="改了一处"),
                                   ToolUseBlock(id="t1", name="Edit",
                                                input={"file_path": "a.ino",
                                                       "old_string": "a", "new_string": "b"})],
                          model="fake")]),
    "fixer.probe_model_alive": (
        lambda: fixer.probe_model_alive(timeout_s=5),
        [_text("好")]),
    "diagnose.decide": (
        lambda: diagnose.decide(log=quiet, **DG_ARGS),
        [_text(json.dumps({"action": _ACTION, "why": "桩"}, ensure_ascii=False))]),
    "review.review": (
        lambda: _rv.review("BOOT_OK\nSTATS n=8", {"k": "v"}, log=quiet),
        [_text("同意: 是\n- 无\n说明: 桩")]),
    "docs_rag.translate_query": (
        lambda: docs_rag.translate_query("GPIO 中断怎么配置"),
        [_text("How to configure GPIO interrupt")]),
    "docs_rag.expand_query": (
        lambda: docs_rag.expand_query("GPIO 中断怎么配置"),
        [_text('["GPIO interrupt configuration", "GPIO interrupt type register", '
               '"how to set up a gpio irq"]')]),
    "docs_rag.answer": (
        lambda: docs_rag.answer("GPIO interrupt configuration"),   # 英文 → 不触发翻译调用
        [_text(json.dumps({"能答": True, "答案": "用 INT_TYPE [1]", "引用": [1],
                           "为什么不能答": ""}, ensure_ascii=False))]),
}


def _call(site, msgs, **cli_kw):
    """在一个新 scope 里跑一次 site；返回 (返回值 | None, 外泄的异常 | None, ledger)。"""
    factory, _ = SITES[site]
    _install(_cli(msgs, **cli_kw))
    try:
        with cost.scope() as led:
            try:
                out, err = asyncio.run(factory()), None
            except BaseException as e:             # noqa: BLE001 —— 要看到任何外泄
                out, err = None, e
    finally:
        _uninstall()
    return out, err, led


def _norm(v):
    """Decision 等 dataclass 转 dict 再比，失败信息可读。"""
    return dataclasses.asdict(v) if dataclasses.is_dataclass(v) else v


# ══════════════════════════════════════════ ① from_result 纯函数

section("① from_result 纯函数")

ev = cost.from_result(RM())
check("正常 rm：usd = total_cost_usd", ev.get("usd"), USD)
check("正常 rm：usd_reported", ev.get("usd_reported"), True)
check("正常 rm：四类 token 取自 usage（snake_case）", ev.get("tokens"), TOK)
check("正常 rm：models 取自 model_usage（camelCase）的 tokens",
      (ev.get("models") or {}).get(MODEL, {}).get("tokens"), TOK)
check("正常 rm：models 的 usd 取自 costUSD",
      (ev.get("models") or {}).get(MODEL, {}).get("usd"), USD)
check("正常 rm：model = model_usage 里的 id（不是 config.AGENT_MODEL）", ev.get("model"), MODEL)
check("正常 rm：malformed 为空", ev.get("malformed"), [])
check("正常 rm：num_turns / duration_ms / duration_api_ms 透传",
      (ev.get("num_turns"), ev.get("duration_ms"), ev.get("duration_api_ms")), (1, 11, 7))
check("正常 rm：subtype / is_error 透传", (ev.get("subtype"), ev.get("is_error")),
      ("success", False))

r0 = RM()
snap_before = dataclasses.asdict(r0)
check("纯函数：同一输入两次结果相同", cost.from_result(r0), cost.from_result(r0))
check("纯函数：不改输入", dataclasses.asdict(r0), snap_before)

ev = cost.from_result(RM(total_cost_usd=None, usage=None, model_usage=None))
check("全 None：usd = 0.0", ev.get("usd"), 0.0)
check("全 None：usd_reported = False（量不到，不是 0 元）", ev.get("usd_reported"), False)
check("全 None：tokens 全 0", ev.get("tokens"), dict.fromkeys(cost.TOKEN_KEYS, 0))
check("全 None：models = {}", ev.get("models"), {})
check("全 None：model = (未上报)", ev.get("model"), "(未上报)")
check("全 None：缺失 ≠ 形状不对，malformed 为空", ev.get("malformed"), [])

ev = cost.from_result(RM(total_cost_usd=None))
check("只有 total_cost_usd=None：usd_reported=False", ev.get("usd_reported"), False)
check("只有 total_cost_usd=None：token 照样取到", ev.get("tokens"), TOK)

ev = cost.from_result(RM(usage={"output_tokens": 7}))
check("usage 缺键：缺的按 0", ev.get("tokens"),
      {"input": 0, "output": 7, "cache_read": 0, "cache_creation": 0})
check("usage 缺键：不算 malformed", ev.get("malformed"), [])

ev = cost.from_result(RM(usage={**USAGE, "input_tokens": "abc"}))
check("usage 值类型不对：记入 malformed（usage.input_tokens）",
      "usage.input_tokens" in (ev.get("malformed") or []), True)
check("usage 值类型不对：该字段按 0，其余照常", ev.get("tokens"), {**TOK, "input": 0})
check("usage 值类型不对：usd_reported 只看 total_cost_usd", ev.get("usd_reported"), True)

ev = cost.from_result(RM(usage=["not", "a", "dict"]))
check("usage 不是 dict：malformed 非空（schema 漂移信号）", bool(ev.get("malformed")), True)
check("usage 不是 dict：tokens 全 0", ev.get("tokens"), dict.fromkeys(cost.TOKEN_KEYS, 0))

ev = cost.from_result(RM(model_usage={
    "claude-haiku-y": _mu(10, 2, 0, 0, 0.001),
    MODEL: _mu(100, 20, 300, 50, 0.0113)}))
check("多模型：models 两个都在", sorted((ev.get("models") or {}).keys()),
      sorted(["claude-haiku-y", MODEL]))
check("多模型：model = usd 最大的那个", ev.get("model"), MODEL)
check("多模型：haiku 的 tokens 分开记", (ev.get("models") or {}).get("claude-haiku-y", {}).get("tokens"),
      {"input": 10, "output": 2, "cache_read": 0, "cache_creation": 0})

check("from_result 是同步函数（不调模型）", asyncio.iscoroutinefunction(cost.from_result), False)


# ══════════════════════════════════════════ ② SITE_STAGE

section("② 七个 site → stage 映射")
SEVEN = list(SITES)
check("SITE_STAGE 覆盖七个 site", sorted(s for s in SEVEN if s in cost.SITE_STAGE), sorted(SEVEN))
check("fixer.fix / probe → 修复",
      (cost.SITE_STAGE.get("fixer.fix"), cost.SITE_STAGE.get("fixer.probe_model_alive")),
      ("修复", "修复"))
check("diagnose.decide → 诊断", cost.SITE_STAGE.get("diagnose.decide"), "诊断")
check("review.review → 读串口", cost.SITE_STAGE.get("review.review"), "读串口")
check("translate / expand → 查文档",
      (cost.SITE_STAGE.get("docs_rag.translate_query"), cost.SITE_STAGE.get("docs_rag.expand_query")),
      ("查文档", "查文档"))


# ══════════════════════════════════════════ ③ snapshot / summarize schema

section("③ cost 段 schema（Ledger.snapshot / summarize）")

with cost.scope() as led:
    cost.record("fixer.fix", RM())
    cost.record("fixer.probe_model_alive", RM(total_cost_usd=None, usage=None, model_usage=None))
    cost.record("diagnose.decide", RM(total_cost_usd=0.02, usage={**USAGE},
                                      model_usage={MODEL: _mu(100, 20, 300, 50, 0.02)}))
    cost.record("review.review", None, "exception:ClaudeSDKError")
    cost.record("docs_rag.translate_query",
                RM(total_cost_usd=0.001, usage={"input_tokens": "abc"}, model_usage=None))
snap = led.snapshot()

REQUIRED = {"schema", "total_usd", "calls", "unreported_usd_calls", "by_outcome",
            "malformed_fields", "record_errors", "tokens", "by_site", "by_stage",
            "by_model", "events"}
check("snapshot 含计划 3.5 的全部键", sorted(REQUIRED - set(snap)), [])
check("schema = 1", snap.get("schema"), 1)
check("calls = 5（含 rm=None 的那条）", snap.get("calls"), 5)
check("total_usd 只累加 usd_reported 的", round(snap.get("total_usd", -1), 6),
      round(USD + 0.02 + 0.001, 6))
check("unreported_usd_calls = 2（total_cost_usd=None + rm=None）",
      snap.get("unreported_usd_calls"), 2)
check("by_outcome 区分 ok / exception", snap.get("by_outcome"),
      {"ok": 4, "exception:ClaudeSDKError": 1})
check("malformed_fields = 1", snap.get("malformed_fields"), 1)
check("record_errors = 0", snap.get("record_errors"), 0)
check("tokens 顶层 = 各 event 之和",
      snap.get("tokens"), {"input": 200, "output": 40, "cache_read": 600, "cache_creation": 100})
bs = snap.get("by_site") or {}
check("by_site[fixer.fix].calls / usd", (bs.get("fixer.fix", {}).get("calls"),
                                          bs.get("fixer.fix", {}).get("usd")), (1, USD))
check("by_site[fixer.fix].tokens", bs.get("fixer.fix", {}).get("tokens"), TOK)
bst = snap.get("by_stage") or {}
check("by_stage[修复] 合并 fix + probe：calls = 2", bst.get("修复", {}).get("calls"), 2)
check("by_stage[修复].usd 只算报了的", round(bst.get("修复", {}).get("usd", -1), 6), USD)
check("by_stage[诊断].usd", round(bst.get("诊断", {}).get("usd", -1), 6), 0.02)
check("by_stage[读串口].calls（rm=None 也计一次调用）", bst.get("读串口", {}).get("calls"), 1)
bm = snap.get("by_model") or {}
check("by_model[真实 model id] 来自 model_usage：calls = 2", bm.get(MODEL, {}).get("calls"), 2)
check("by_model[真实 model id].usd", round(bm.get(MODEL, {}).get("usd", -1), 6), round(USD + 0.02, 6))
check("by_model[真实 model id].tokens 取 camelCase",
      bm.get(MODEL, {}).get("tokens"), {"input": 200, "output": 40, "cache_read": 600,
                                        "cache_creation": 100})
check("by_model 不拿 config.AGENT_MODEL 贴标签", "sonnet" in bm, False)
check("没有 model_usage 的调用归到 (未上报)", "(未上报)" in bm, True)

evs = snap.get("events") or []
check("events 条数 = calls", len(evs), 5)
check("events 按 seq 递增", [e.get("seq") for e in evs] == sorted({e.get("seq") for e in evs})
      and len({e.get("seq") for e in evs}) == 5, True)
check("每条 event 带 site / stage / outcome / usd / usd_reported / tokens / malformed / no_result",
      all({"site", "stage", "outcome", "usd", "usd_reported", "tokens", "malformed", "no_result"}
          <= set(e) for e in evs), True)
check("rm=None 的 event：no_result=True", [e.get("no_result") for e in evs if e.get("site") == "review.review"],
      [True])
check("rm=None 的 event：outcome 记调用方给的值",
      [e.get("outcome") for e in evs if e.get("site") == "review.review"], ["exception:ClaudeSDKError"])
check("有 rm 的 event：no_result=False",
      all(e.get("no_result") is False for e in evs if e.get("site") != "review.review"), True)
try:
    json.dumps(snap, ensure_ascii=False)
    js = True
except Exception:
    js = False
check("snapshot 可 JSON 序列化（要落进 runs/*.json）", js, True)

s2 = cost.summarize(evs, 0)
check("summarize 是 events 的纯折叠：total_usd 与 snapshot 一致",
      round(s2.get("total_usd", -1), 6), round(snap["total_usd"], 6))
check("summarize 是纯函数：两次结果相同", cost.summarize(evs, 0), s2)
check("summarize(events=[]) 不抛且 calls = 0", cost.summarize([], 0).get("calls"), 0)
# 契约直接钉住：usd_reported=False 的 usd 不进 total（from_result 让它恒为 0，变异会被掩盖）
_ev_unrep = {"site": "x", "stage": "y", "outcome": "ok", "usd": 5.0, "usd_reported": False,
             "tokens": dict.fromkeys(cost.TOKEN_KEYS, 0), "models": {}, "malformed": []}
check("summarize：usd_reported=False 的 usd 不计入 total_usd",
      cost.summarize([_ev_unrep], 0).get("total_usd"), 0.0)


# ══════════════════════════════════════════ ④ record 绝不抛

section("④ record() 绝不抛；埋点自身坏了计 record_errors")

with cost.scope() as led:
    try:
        cost.record("fixer.fix", BAD())
        leaked = None
    except BaseException as e:                   # noqa: BLE001
        leaked = e
check("成本属性抛异常的 rm：record 不外泄", leaked, None)
check("record_errors = 1", led.record_errors, 1)
check("留下一条 error event（证明炸点真被碰到）",
      [bool(e.get("error")) for e in _site_events(led, "fixer.fix")], [True])
check("error event 的 usd_reported=False", [e.get("usd_reported") for e in _site_events(led, "fixer.fix")],
      [False])

_orig_add = cost.Ledger.add


def _add_boom(self, ev):
    raise RuntimeError("add 坏了")


cost.Ledger.add = _add_boom
try:
    with cost.scope():
        try:
            cost.record("fixer.fix", RM())
            leaked = None
        except BaseException as e:               # noqa: BLE001
            leaked = e
finally:
    cost.Ledger.add = _orig_add
check("连 Ledger.add 都坏了：record 仍不外泄（兜底写入也包了一层）", leaked, None)


# ══════════════════════════════════════════ ⑤ 归属

section("⑤ 归属：scope / gather / 兄弟 task / DEFAULT / 多线程")

check("不开 scope：current() is DEFAULT", cost.current() is cost.DEFAULT, True)
n0 = len(cost.DEFAULT.events)
cost.record("fixer.fix", RM())
check("不开 scope：落到 DEFAULT，不丢", len(cost.DEFAULT.events) - n0, 1)

with cost.scope() as led:
    check("开 scope：current() is 这本账", cost.current() is led, True)

    async def _two():
        async def one():
            await asyncio.sleep(0)
            cost.record("docs_rag.answer", RM())
        await asyncio.gather(one(), one())
    asyncio.run(_two())
check("同一 scope 下 gather 的两个 record 都进这本账", len(led.events), 2)
check("退出 scope 后 current() 回到 DEFAULT", cost.current() is cost.DEFAULT, True)

n0 = len(cost.DEFAULT.events)
with cost.scope() as outer:
    async def _siblings():
        async def own(site):
            with cost.scope() as mine:
                await asyncio.sleep(0)
                cost.record(site, RM())
                await asyncio.sleep(0)
                cost.record(site, RM())
            return mine
        return await asyncio.gather(own("docs_rag.answer"), own("review.review"))
    a, b = asyncio.run(_siblings())
check("兄弟 task 各开 scope：A 只有自己的 2 条", [e["site"] for e in a.events], ["docs_rag.answer"] * 2)
check("兄弟 task 各开 scope：B 只有自己的 2 条", [e["site"] for e in b.events], ["review.review"] * 2)
check("兄弟 task 各开 scope：外层账不串入", len(outer.events), 0)
check("兄弟 task 各开 scope：DEFAULT 不串入", len(cost.DEFAULT.events) - n0, 0)

with cost.scope() as led:
    async def _thread():
        await asyncio.to_thread(cost.record, "docs_rag.answer", RM())
    asyncio.run(_thread())
check("asyncio.to_thread 里 record 仍进 scope", len(led.events), 1)

# ★ 2026-10-25：压测前后夹 setswitchinterval。
#
# 【为什么要夹】这条压测本来抓不到「Ledger.add 去掉锁」这个变异 —— 实测连跑 10 次全绿。
# add() 的临界区只有几条字节码（几百纳秒），而 CPython 默认 5ms 才考虑换一次线程，
# 切换点落进那个窗口的概率太低，2000 次采样根本采不到。
# 于是这条断言写得对、意图对，却【永远不会红】：锁被删掉、或者有人往 add() 里加了
# await（单线程下的原子性正是靠「add 里没有 await」撑着的），测试照样绿。
#
# 【夹到多少】实测重号次数（8 线程 × 250 次）：
#   5ms（默认） 0 次   ← 抓不到      500µs  0 次  ← 抓不到
#   50µs        4 次                 1µs   34 次
# 取 1e-6。
#
# 【样本量为什么是 16 × 2000】只夹 switchinterval 还不够：在 1e-6 下把原来的
# 8 × 250 跑 20 遍，去锁变异只有 14 遍变红（70%）—— 一个 70% 会红的变异检测器
# 仍然是不可靠的保证。放大到 16 线程 × 2000 次后，实测：
#   带锁  5/5 全绿        去锁  20/20 全红
# 代价 ≈ 0.1s。
#
# 【为什么是 seq 而不是条数】list.append 本身在 GIL 下是原子的，所以「不丢」没锁也过；
# 真正的竞态在它前面那两步：`len(self.events) + 1` 读长度、append 写入是两个动作，
# 两个线程可以都读到 5、都算出 seq=6。所以判据必须是 seq 的唯一性。
_NTH, _ITER = 16, 2000      # 样本量按实测定，见下
_switch0 = sys.getswitchinterval()
sys.setswitchinterval(1e-6)
try:
    with cost.scope() as led:
        def _hammer():
            for _ in range(_ITER):
                led.add({"site": "x", "usd": 0.0, "usd_reported": False,
                         "tokens": dict.fromkeys(cost.TOKEN_KEYS, 0)})
        ths = [threading.Thread(target=_hammer) for _ in range(_NTH)]
        [t.start() for t in ths]
        [t.join() for t in ths]
finally:
    sys.setswitchinterval(_switch0)
check(f"{_NTH} 线程 × {_ITER} 次 add：不丢", len(led.events), _NTH * _ITER)
check(f"{_NTH} 线程 × {_ITER} 次 add：seq 不重复（变异：去掉 self._lock 必红）",
      len({e.get("seq") for e in led.events}), _NTH * _ITER)


# ══════════════════════════════════════════ ⑥ 七个调用点各自上报

section("⑥ ★ 七个调用点各自上报（变异：摘掉任一处 record 必红）")

GOOD_OUT: dict = {}
for site, (_, msgs) in SITES.items():
    out, err, led = _call(site, msgs + [RM()])
    GOOD_OUT[site] = out
    evs = _site_events(led, site)
    check(f"{site}：正常 rm 不外泄异常", repr(err) if err else None, None)
    check(f"{site}：恰好 1 条 event", len(evs), 1)
    if evs:
        check(f"{site}：usd == {USD}", evs[0].get("usd"), USD)
        check(f"{site}：outcome == ok", evs[0].get("outcome"), "ok")
        check(f"{site}：tokens 对得上", evs[0].get("tokens"), TOK)
        check(f"{site}：stage 正确", evs[0].get("stage"), cost.SITE_STAGE.get(site))
    others = [e.get("site") for e in led.events if e.get("site") != site]
    check(f"{site}：没有多记别的 site", others, [])

check("translate_query 正常返回英文翻译", GOOD_OUT.get("docs_rag.translate_query"),
      "How to configure GPIO interrupt")
check("expand_query 正常返回变体列表（不是 [query]）",
      isinstance(GOOD_OUT.get("docs_rag.expand_query"), list)
      and GOOD_OUT.get("docs_rag.expand_query") != ["GPIO 中断怎么配置"], True)
check("answer 正常返回能答", (GOOD_OUT.get("docs_rag.answer") or {}).get("能答"), True)
check("fixer.fix 正常返回 1 处改动", len((GOOD_OUT.get("fixer.fix") or {}).get("edits", [])), 1)
check("diagnose.decide 解析出动作", getattr(GOOD_OUT.get("diagnose.decide"), "action", None), _ACTION)
check("probe 正常返回空串（模型活着）", GOOD_OUT.get("fixer.probe_model_alive"), "")

# fixer.fix 0 处改动 → 会打探针：两条，各归各的 site
_install(_cli([_text("这不是代码问题，不改"), RM()]))
try:
    with cost.scope() as led:
        asyncio.run(fixer.fix("HINT", log=quiet))
finally:
    _uninstall()
check("fix 0 改动触发探针：fix 1 条 + probe 1 条",
      (len(_site_events(led, "fixer.fix")), len(_site_events(led, "fixer.probe_model_alive"))), (1, 1))

# 英文 query 不调模型就不该记账（防「把 record 挪到函数开头」）
_install(_cli([_text("x"), RM()]))
try:
    with cost.scope() as led:
        r = asyncio.run(docs_rag.translate_query("GPIO interrupt configuration"))
finally:
    _uninstall()
check("英文 query：translate_query 原样返回", r, "GPIO interrupt configuration")
check("英文 query：translate_query 不产生 event", len(led.events), 0)

# 空串口：review 早退不调模型 → 不记账
_install(_cli([_text("x"), RM()]))
try:
    with cost.scope() as led:
        asyncio.run(_rv.review("   ", {}, log=quiet))
finally:
    _uninstall()
check("空串口：review 不产生 event", len(led.events), 0)


# ══════════════════════════════════════════ ⑦ 埋点失败不影响主流程

section("⑦ ★ 埋点失败不影响主流程（变异：去掉 record 的 try 必红）")

for site, (_, msgs) in SITES.items():
    out, err, led = _call(site, msgs + [BAD()])
    check(f"{site}：坏 rm 不外泄异常", repr(err) if err else None, None)
    check(f"{site}：坏 rm 返回值与正常时逐字段相同", _norm(out), _norm(GOOD_OUT.get(site)))
    check(f"{site}：坏 rm 真的走到了 record（有 error event）",
          [bool(e.get("error")) for e in _site_events(led, site)], [True])
    check(f"{site}：record_errors == 1", led.record_errors, 1)

_orig_from = cost.from_result


def _from_boom(rm):
    raise RuntimeError("from_result 有 bug")


cost.from_result = _from_boom
try:
    for site, (_, msgs) in SITES.items():
        out, err, led = _call(site, msgs + [RM()])
        check(f"{site}：from_result 抛异常也不外泄", repr(err) if err else None, None)
        check(f"{site}：from_result 抛异常时返回值不变", _norm(out), _norm(GOOD_OUT.get(site)))
        check(f"{site}：from_result 抛异常 → record_errors == 1", led.record_errors, 1)
finally:
    cost.from_result = _orig_from

# 形状不对的 usage：主流程照常，记 malformed 而不是 record_error
for site in ("docs_rag.translate_query", "fixer.fix"):
    _, msgs = SITES[site]
    out, err, led = _call(site, msgs + [RM(usage={"input_tokens": "abc"})])
    evs = _site_events(led, site)
    check(f"{site}：usage 形状不对 → 返回值不变", _norm(out), _norm(GOOD_OUT.get(site)))
    check(f"{site}：usage 形状不对 → malformed 有记录、不算 record_error",
          (bool(evs and evs[0].get("malformed")), led.record_errors), (True, 0))


# ══════════════════════════════════════════ ⑧ 单一出口

section("⑧ 单一出口：rm 到手后再失败，usd 不能丢；一次调用恰一条")

for site in ("fixer.fix", "diagnose.decide", "review.review",
             "docs_rag.translate_query", "docs_rag.expand_query", "fixer.probe_model_alive"):
    _, msgs = SITES[site]
    out, err, led = _call(site, msgs + [RM()], raise_after=ClaudeSDKError("断开时挂了"))
    evs = _site_events(led, site)
    check(f"{site}：先收到 rm 再抛 SDK 异常 → 恰 1 条", len(evs), 1)
    if evs:
        check(f"{site}：usd 不丢（{USD}）", evs[0].get("usd"), USD)
        check(f"{site}：outcome = exception:ClaudeSDKError", evs[0].get("outcome"),
              "exception:ClaudeSDKError")

_, msgs = SITES["docs_rag.answer"]
out, err, led = _call("docs_rag.answer", msgs + [RM()], raise_after=RuntimeError("意外"))
evs = _site_events(led, "docs_rag.answer")
check("answer 抛非 SDK 异常：照旧外抛（不改控制流）", type(err).__name__ if err else None, "RuntimeError")
check("answer 抛异常：仍恰 1 条", len(evs), 1)
check("answer 抛异常：outcome = interrupted（初值不是 ok）",
      evs[0].get("outcome") if evs else None, "interrupted")
check("answer 抛异常：已收到的 usd 不丢", evs[0].get("usd") if evs else None, USD)

_install(_cli([_text("好")], sleep_before=10))
try:
    with cost.scope() as led:
        r = asyncio.run(fixer.probe_model_alive(timeout_s=0.05))
finally:
    _uninstall()
evs = _site_events(led, "fixer.probe_model_alive")
check("probe 超时：返回超时说明", "超时" in (r or ""), True)
check("probe 超时（没收到 rm）：恰 1 条、outcome=timeout、no_result",
      [(e.get("outcome"), e.get("no_result"), e.get("usd_reported")) for e in evs],
      [("timeout", True, False)])

_install(_cli([_text("好"), RM()], sleep_after=10))
try:
    with cost.scope() as led:
        asyncio.run(fixer.probe_model_alive(timeout_s=0.1))
finally:
    _uninstall()
evs = _site_events(led, "fixer.probe_model_alive")
check("probe 收到 rm 后才超时：usd 不丢、outcome=timeout",
      [(e.get("outcome"), e.get("usd")) for e in evs], [("timeout", USD)])


# ══════════════════════════════════════════ ⑨ run.py

section("⑨ run.build_record / run.run_graph")

import run                                         # noqa: E402

COST_SEC = {"schema": 1, "total_usd": 0.5}
FINAL = {"outcome": "PASS", "final_message": "ok", "fix_round": 1,
         "rounds": [{"r": 1}], "decisions": [{"action": "改代码"}]}
rec = run.build_record(FINAL, 12.34, "rid", COST_SEC)
check("build_record：cost 段原样落进记录", rec.get("cost"), COST_SEC)
OLD_KEYS = {"run_id", "outcome", "final_message", "fix_rounds", "elapsed_sec",
            "rounds", "decisions", "actions_taken"}
check("build_record：旧字段一个不少（向后兼容）", sorted(OLD_KEYS - set(rec)), [])
check("build_record：旧字段的值不变",
      (rec.get("run_id"), rec.get("outcome"), rec.get("fix_rounds"), rec.get("elapsed_sec"),
       rec.get("actions_taken")), ("rid", "PASS", 1, 12.3, ["改代码"]))


class _FakeApp:
    """模拟 LangGraph：在新 task 里、在 to_thread 里各记一笔。"""
    async def ainvoke(self, init, config=None):
        async def node():
            cost.record("diagnose.decide", RM())
        await asyncio.create_task(node())
        await asyncio.to_thread(cost.record, "fixer.fix", RM())
        return {"outcome": "PASS", "seen": init}


n0 = len(cost.DEFAULT.events)
final, sec = asyncio.run(run.run_graph(_FakeApp(), {"x": 1}, {"recursion_limit": 5}))
check("run_graph：返回 ainvoke 的 final", final.get("seen"), {"x": 1})
check("run_graph：节点里的 record 进了本次 run 的账（变异：去掉 scope 必红）",
      sorted(e.get("site") for e in sec.get("events", [])), ["diagnose.decide", "fixer.fix"])
check("run_graph：leaked_to_default = 0", sec.get("leaked_to_default"), 0)
check("run_graph：DEFAULT 没被写", len(cost.DEFAULT.events) - n0, 0)
check("run_graph：total_usd", round(sec.get("total_usd", -1), 6), round(2 * USD, 6))


class _LeakyApp:
    """把 record 挪进 run_in_executor（不复制 context）→ 应被 leaked_to_default 看见。"""
    async def ainvoke(self, init, config=None):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, cost.record, "fixer.fix", RM())
        return {}


_, sec = asyncio.run(run.run_graph(_LeakyApp(), {}, {}))
check("run_graph：传播断了 → leaked_to_default = 1（健康信号真能亮）", sec.get("leaked_to_default"), 1)


# ══════════════════════════════════════════ ⑩ 穿过真 LangGraph

section("⑩ ★ ContextVar 穿过真 graph.build()（防 LangGraph 升级后静默失效）")

import graph                                       # noqa: E402

GOOD_SERIAL = "BOOT_OK\n" + "\n".join(["STATS n=8 avg=30.60 min=29.80 max=32.40"] * 6)
mcp = fakes.FakeMCP(
    status=[{"烧录预算": "0/5", "串口占用": "空闲", "需要人工进下载模式": False}],
    compile=[{"编译结果": "失败", "错误输出": "sketch.ino:40:3: error: expected ';'"},
             {"编译结果": "成功", "构建产物": "/tmp/nonexistent"}],
    flash=[{"烧录结果": "成功", "已用预算": "1/5"}],
    serial=[{"行数": 7, "输出": GOOD_SERIAL, "客观统计": {}}])
FIX = {"edits": [{"file": "sketch.ino", "old": "a", "new": "b"}], "说明": "桩", "基础设施失败": ""}

n0 = len(cost.DEFAULT.events)
with fakes.sealed(mcp=mcp, decisions=[diagnose.Decision("改代码", "（测试桩）")],
                  fixes=[FIX], forensics={}) as f:
    _dec, _fix = diagnose.decide, fixer.fix   # sealed 装好的假模型

    async def _dec_rec(*a, **k):
        cost.record("diagnose.decide", RM())
        return await _dec(*a, **k)

    async def _fix_rec(*a, **k):
        cost.record("fixer.fix", RM())
        return await _fix(*a, **k)

    diagnose.decide, fixer.fix = _dec_rec, _fix_rec   # sealed 退出时会还原成真函数
    final, sec = asyncio.run(run.run_graph(
        graph.build(), {"fix_round": 0, "rounds": [], "decisions": [], "run_id": "t"},
        {"recursion_limit": 60}))
    esc = f.escapes()
check("真 graph：跑通（PASS）", final.get("outcome"), "PASS")
check("真 graph：没碰真东西", esc, [])
check("真 graph：诊断、修复两个节点的 record 都进了 run 的账",
      sorted(e.get("site") for e in sec.get("events", [])), ["diagnose.decide", "fixer.fix"])
check("真 graph：by_stage 有 诊断 / 修复", sorted(k for k in (sec.get("by_stage") or {})
                                                if k in ("诊断", "修复")), ["修复", "诊断"])
check("真 graph：leaked_to_default = 0", sec.get("leaked_to_default"), 0)
check("真 graph：DEFAULT 没被写", len(cost.DEFAULT.events) - n0, 0)
check("sealed 退出后 decide / fix 还原（不污染后面）",
      (diagnose.decide is _dec_rec, fixer.fix is _fix_rec), (False, False))


# ══════════════════════════════════════════ ⑪ 向后兼容

section("⑪ 向后兼容：旧 run / soak 记录 / 真实读者")

OLD = {"run_id": "old", "outcome": "PASS", "fix_rounds": 0, "rounds": [],
       "decisions": [{"action": "改代码", "reason_seen": "编译失败：expected ';'", "why": "w"}],
       "actions_taken": ["改代码"]}
SOAK = {"spec": {"name": "x"}, "windows": [], "findings": []}
NEW = {**OLD, "run_id": "new", "cost": snap}

for name, r in (("无 cost 段的旧闭环记录", OLD), ("soak 记录", SOAK), ("空 dict", {})):
    try:
        s = cost.summarize_record(r)
        check(f"summarize_record（{name}）：has_cost=False", s.get("has_cost"), False)
        check(f"summarize_record（{name}）：给出原因", bool(s.get("why")), True)
    except Exception as e:
        check(f"summarize_record（{name}）不抛：{type(e).__name__}: {e}", False, True)
try:
    check("summarize_record（新记录）：has_cost=True", cost.summarize_record(NEW).get("has_cost"), True)
except Exception as e:
    check(f"summarize_record（新记录）不抛：{type(e).__name__}: {e}", False, True)

runs_dir = ROOT / "runs"
real = sorted(runs_dir.glob("*.json")) if runs_dir.is_dir() else []
if real:                                            # runs/ 被 gitignore：别的机器上没有就跳过
    bad = []
    for p in real:
        try:
            cost.summarize_record(json.loads(p.read_text(encoding="utf-8")))
        except Exception as e:
            bad.append(f"{p.name}: {type(e).__name__}")
    check(f"本机 runs/*.json（{len(real)} 个）summarize_record 全不抛", bad, [])
else:
    print("  （本机没有 runs/*.json，跳过全量兼容扫描）")

import decision_eval                               # noqa: E402
import report as _report                           # noqa: E402

with tempfile.TemporaryDirectory() as td:
    po, pn = pathlib.Path(td, "eval-old.json"), pathlib.Path(td, "eval-new.json")
    po.write_text(json.dumps(OLD, ensure_ascii=False), encoding="utf-8")
    pn.write_text(json.dumps({**NEW, "run_id": "old"}, ensure_ascii=False), encoding="utf-8")
    try:
        eo, en = decision_eval.evaluate([po]), decision_eval.evaluate([pn])
        check("decision_eval.evaluate：有无 cost 段结果相同", en, eo)
        check("decision_eval.evaluate：确实数到了决策（不是空比空）", eo.get("总决策数"), 1)
    except Exception as e:
        check(f"decision_eval.evaluate 不抛：{type(e).__name__}: {e}", False, True)

ER = {"expect": "PASS", "outcome": "PASS", "category": "compile", "fix_rounds": 1, "行为正确": True}
try:
    check("report.metrics：多一个 cost 键结果不变",
          _report.metrics([{**ER, "cost": snap}]), _report.metrics([ER]))
except Exception as e:
    check(f"report.metrics 不抛：{type(e).__name__}: {e}", False, True)


# ══════════════════════════════════════════ ⑫ 只依赖标准库

section("⑫ cost.py 只 import 标准库、不 import 项目模块 / SDK")

src = pathlib.Path(cost.__file__).read_text(encoding="utf-8")
mods = set()
for node in ast.walk(ast.parse(src)):
    if isinstance(node, ast.Import):
        mods |= {a.name.split(".")[0] for a in node.names}
    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
        mods.add(node.module.split(".")[0])
mods.discard("__future__")
check("cost.py 的 import 全是标准库", sorted(m for m in mods if m not in sys.stdlib_module_names), [])


fakes.done()
