"""成本埋点：把每次模型调用的 ResultMessage 成本字段接住，按 run 汇成 runs/*.json 的 cost 段。

    .venv/bin/python cost.py --report runs/a.json runs/b.json   # 读数，不花钱

【为什么要有它】
2026-10-16 之前成本完全没被记录：七个调用点都拿得到 ResultMessage，
fixer / diagnose 甚至已经接住了它，但只用来做基础设施错误检测，成本字段原样丢弃。
需求原文要「记录改造前后成本对比」—— 没有「改造前」就没有对比。
本模块的产出就是「改造前」这个基线本身。**它只读、只记，不改任何调用的行为。**

【七个调用点 → 一本账】
    fixer.fix / fixer.probe_model_alive / diagnose.decide / review.review /
    docs_rag.translate_query / docs_rag.expand_query / docs_rag.answer
每处只调一次 record(site, rm, outcome)，放在会话 try 的 finally 里（理由见 record）。

【为什么是「调用点上报到账本」，而不是「节点返回值带成本、graph 聚合」】
  · translate_query 返回 str、expand_query 返回 list、decide 返回 Decision ——
    三处返回类型装不下成本，改签名会牵动 sealed() 的 FakeModel 和一串测试
  · 成本进了 rounds[i]["fix"] 就有被 memory.working_memory 带进下一轮 prompt 的风险；
    不进任何返回值，prompt 就不可能因为埋点而变
  · 代价是多一个模块级状态（账本），归属问题用下面的 ContextVar 解决

【并发归属：ContextVar scope + 进程默认账 DEFAULT】
run.py 在 app.ainvoke 外面 `with cost.scope()` 一次，LangGraph 为节点建的 task
按 PEP 567 复制 context，继承这本账 → graph.py 一行不用改。
  · scope 里放的是【可变的 Ledger 对象】，调用点只 add（mutate）、从不 set：
    子 task 里的 set 传不回父级，mutate 可以。所以本模块除了 scope() 没有任何 _scope.set
  · 没开 scope 的调用方（今天的 eval/run_gen_eval.py、手动调 answer）落到 DEFAULT，不丢数
局限（如实写）：
  · 隔离单位是 task，不是「一次 answer()」。同一 task 连调两次进同一本账，按题拆靠 seq 或各开 scope
  · loop.run_in_executor 不复制 context（asyncio.to_thread 复制）。谁把模型调用挪进
    executor，成本会落进 DEFAULT —— run.py 因此记 leaked_to_default，非 0 即传播断了
  · DEFAULT 是进程级累加器，只涨不清。本项目每个 run 一个进程，不处理

【为什么不做 token 单价表】
usd 直接取 total_cost_usd（CLI 已按模型定价算好）。自己维护单价表 = 多一份会过期的数据。
代价：total_cost_usd 为 None 时就是量不到，记 usd_reported=False，不估算。

【为什么不做差分】
七个调用点每次都 `async with ClaudeSDKClient(...)` 开【新会话】，
所以 ResultMessage 的 total_cost_usd / usage 就是这一次调用的量。
⚠️ 将来谁改成复用会话，这里必须改成「本次 − 上次」的差分，否则会重复累计。

只 import 标准库，不 import SDK、不 import 项目模块（避免 config → target 的导入链进测试）。
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import sys
import threading
import time

SCHEMA = 1
TOKEN_KEYS = ("input", "output", "cache_read", "cache_creation")

# ★ 两套键名都要认，而且不能只留一套：
#   rm.usage           来自 CLI result.usage，snake_case（API 原样；eval/run_longctx_eval.py 已在用）
#   rm.model_usage[m]  来自 CLI modelUsage，camelCase（SDK 的 ModelUsage TypedDict 注释写明原样透传）
# 2026-10-16 本机没有任何真实 modelUsage 样本，哪套键在真跑里出现要等基线测量才知道 ——
# 所以对每个 token 类两套都试，谁先命中用谁。
_USAGE_KEYS = {
    "input": ("input_tokens", "inputTokens"),
    "output": ("output_tokens", "outputTokens"),
    "cache_read": ("cache_read_input_tokens", "cacheReadInputTokens"),
    "cache_creation": ("cache_creation_input_tokens", "cacheCreationInputTokens"),
}
_USD_KEYS = ("costUSD", "cost_usd")

# 调用点 → 所属的 graph 节点【函数】。
# ⚠️ 是节点函数，不是节点实例：graph 里「读串口」「再采数据」两个实例复用 n_read_serial，
# 「再采数据」后的复审也记在「读串口」名下；translate_query 在评测里被 answer() 调时也记「查文档」。
# 按实例精确归属要在每个 graph 节点里设 ContextVar，本轮不做 —— 报告以 by_site 为主表。
SITE_STAGE = {
    "fixer.fix": "修复",
    "fixer.probe_model_alive": "修复",      # 独立 site：看得出探针打了几次、花多少；by_stage 再合并
    "diagnose.decide": "诊断",
    "review.review": "读串口",
    "docs_rag.translate_query": "查文档",
    "docs_rag.expand_query": "查文档",
    "docs_rag.answer": "答题（评测）",      # 不在闭环里，只有 eval 调
}

_NO_COST_WHY = "记录早于成本埋点（2026-10-16）或不是闭环记录"


# ═══════════════════════════════════════════ 纯函数：ResultMessage → event

def _zero_tokens() -> dict:
    return dict.fromkeys(TOKEN_KEYS, 0)


def _num(v, cast):
    """→ (值, 形状是否不对)。None 是合法的「没给」，按 0 且不算 malformed。
    bool 是 int 的子类，但 True 当 1 个 token 显然是 schema 漂移，单独拒掉。"""
    if v is None:
        return cast(0), False
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return cast(0), True
    return cast(v), False


def _tok(d, prefix: str) -> tuple[dict, list[str]]:
    """从一个 usage 风格的 dict 里取四类 token，两套键名都认。→ (tokens, malformed 列表)。

    ★「缺失」和「有但不对」分开：缺失是合法的量不到（按 0），有但不对是 schema 漂移，
    必须记进 malformed —— 两者混在一起，SDK 哪天改了 usage 形状，报告会写出
    「缓存读 0」这种错误结论，而健康数全绿。"""
    toks, bad = _zero_tokens(), []
    if d is None:
        return toks, bad
    if not isinstance(d, dict):
        return toks, [prefix]
    for k, names in _USAGE_KEYS.items():
        for name in names:
            if name in d:
                toks[k], wrong = _num(d[name], int)
                if wrong:
                    bad.append(f"{prefix}.{name}")
                break
    return toks, bad


def _scalar(v):
    """事件里的元数据字段要能 json.dump；不是基本类型就转 str，不让它拖垮落盘。"""
    return v if v is None or isinstance(v, (str, int, float, bool)) else str(v)


def from_result(rm) -> dict:
    """纯函数。ResultMessage（或任何带同名属性的对象）→ 一条 event。

    不碰全局、不 import SDK，离线可测。**可能抛异常**（例如属性是会抛的 property）——
    兜底由 record() 负责，调用点永远不直接调这个函数。

    返回：
      usd / usd_reported   total_cost_usd；None → 0.0 + False（计入 unreported_usd_calls）
      tokens               来自 rm.usage（snake_case），缺键为 0
      models               {model_id: {"usd", "tokens"}}，来自 rm.model_usage（camelCase）；缺 → {}
      model                usd 最大的 model_id；没有 model_usage → "(未上报)"
      malformed            字段存在但类型/形状不对的路径列表
      num_turns / duration_ms / duration_api_ms / subtype / is_error   原样（数值字段校验类型）
    """
    malformed: list[str] = []

    raw_usd = getattr(rm, "total_cost_usd", None)
    usd, wrong = _num(raw_usd, float)
    if wrong:
        malformed.append("total_cost_usd")
    usd_reported = raw_usd is not None and not wrong

    tokens, bad = _tok(getattr(rm, "usage", None), "usage")
    malformed += bad

    models: dict = {}
    mu = getattr(rm, "model_usage", None)
    if mu is not None and not isinstance(mu, dict):
        malformed.append("model_usage")
    elif mu:
        for mid, mv in mu.items():
            mid = str(mid)
            if not isinstance(mv, dict):
                malformed.append(f"model_usage.{mid}")
                continue
            m_usd, m_wrong = 0.0, False
            for name in _USD_KEYS:
                if name in mv:
                    m_usd, m_wrong = _num(mv[name], float)
                    if m_wrong:
                        malformed.append(f"model_usage.{mid}.{name}")
                    break
            m_tok, m_bad = _tok(mv, f"model_usage.{mid}")
            malformed += m_bad
            models[mid] = {"usd": m_usd, "tokens": m_tok}

    ev = {"usd": usd, "usd_reported": usd_reported, "tokens": tokens, "models": models,
          "model": max(models, key=lambda m: models[m]["usd"]) if models else "(未上报)",
          "malformed": malformed, "no_result": False}
    for f in ("num_turns", "duration_ms", "duration_api_ms"):
        v = getattr(rm, f, None)
        n, wrong = _num(v, int)
        if wrong:
            malformed.append(f)
        ev[f] = None if v is None or wrong else n
    ev["subtype"] = _scalar(getattr(rm, "subtype", None))
    ev["is_error"] = _scalar(getattr(rm, "is_error", None))
    return ev


def _empty_event() -> dict:
    """没收到 ResultMessage（异常、超时、取消）。钱可能花了也可能没花 —— 量不到，如实记。"""
    return {"usd": 0.0, "usd_reported": False, "tokens": _zero_tokens(), "models": {},
            "model": "(未上报)", "malformed": [], "no_result": True,
            "num_turns": None, "duration_ms": None, "duration_api_ms": None,
            "subtype": None, "is_error": None}


# ═══════════════════════════════════════════ 纯函数：events → cost 段

def _bucket() -> dict:
    return {"calls": 0, "usd": 0.0, "unreported_usd_calls": 0, "tokens": _zero_tokens(),
            "num_turns": 0, "duration_api_ms": 0}


def _add(b: dict, ev: dict) -> None:
    b["calls"] += 1
    if ev.get("usd_reported"):
        b["usd"] += ev.get("usd") or 0.0
    else:
        b["unreported_usd_calls"] += 1
    for k in TOKEN_KEYS:
        b["tokens"][k] += (ev.get("tokens") or {}).get(k, 0) or 0
    b["num_turns"] += ev.get("num_turns") or 0
    b["duration_api_ms"] += ev.get("duration_api_ms") or 0


def summarize(events: list[dict], record_errors: int = 0) -> dict:
    """纯函数：events（事实源）→ cost 段的全部聚合。不含 events 本身和 leaked_to_default。"""
    total = _bucket()
    by_site: dict = {}
    by_stage: dict = {}
    by_model: dict = {}
    by_outcome: dict = {}
    malformed = 0
    for ev in events:
        _add(total, ev)
        _add(by_site.setdefault(ev.get("site", "?"), _bucket()), ev)
        _add(by_stage.setdefault(ev.get("stage", "?"), _bucket()), ev)
        oc = ev.get("outcome", "?")
        by_outcome[oc] = by_outcome.get(oc, 0) + 1
        malformed += len(ev.get("malformed") or [])
        models = ev.get("models") or {}
        if not models:
            # ★ 只计次数，不把顶层 usd/tokens 挪进来：by_model 的数【只能】来自 model_usage。
            # 拿顶层数（或 config.AGENT_MODEL）贴标签会让「顶层 vs by_model」的交叉核对
            # 永远相等，SDK 口径不一致就看不出来了
            by_model.setdefault("(未上报)", {"calls": 0, "usd": 0.0, "tokens": _zero_tokens()})
            by_model["(未上报)"]["calls"] += 1
        for mid, mv in models.items():
            b = by_model.setdefault(mid, {"calls": 0, "usd": 0.0, "tokens": _zero_tokens()})
            b["calls"] += 1
            b["usd"] += mv.get("usd") or 0.0
            for k in TOKEN_KEYS:
                b["tokens"][k] += (mv.get("tokens") or {}).get(k, 0) or 0
    return {"schema": SCHEMA,
            "total_usd": total["usd"],
            "calls": total["calls"],
            "unreported_usd_calls": total["unreported_usd_calls"],
            "by_outcome": by_outcome,
            "malformed_fields": malformed,
            "record_errors": record_errors,
            "tokens": total["tokens"],
            "by_site": by_site,
            "by_stage": by_stage,
            "by_model": by_model}


def cache_ratio(tokens: dict) -> float | None:
    """缓存命中比 = cache_read / (input + cache_read + cache_creation)。分母为 0 → None（量不到）。"""
    den = sum(tokens.get(k, 0) or 0 for k in ("input", "cache_read", "cache_creation"))
    return (tokens.get("cache_read", 0) or 0) / den if den else None


def summarize_record(record) -> dict:
    """纯函数：一份 runs/*.json → 可打印摘要。绝不抛：旧闭环记录、soak 记录、坏文件都返回 has_cost=False。"""
    try:
        c = record.get("cost") if isinstance(record, dict) else None
        if not isinstance(c, dict):
            return {"has_cost": False, "why": _NO_COST_WHY,
                    "run_id": record.get("run_id") if isinstance(record, dict) else None}
        return {"has_cost": True, "run_id": record.get("run_id"),
                "outcome": record.get("outcome"), "fix_rounds": record.get("fix_rounds"),
                **{k: c.get(k) for k in ("total_usd", "calls", "unreported_usd_calls",
                                         "by_outcome", "malformed_fields", "record_errors",
                                         "leaked_to_default", "tokens", "by_site",
                                         "by_stage", "by_model")}}
    except Exception as e:
        return {"has_cost": False, "why": f"摘要失败：{type(e).__name__}: {e}"[:200]}


# ═══════════════════════════════════════════ 有副作用：账本、scope、record

class Ledger:
    """一本账 = 一个 run（或一个显式 scope）。线程安全：add 与 record_errors 计数都在锁内。"""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.record_errors = 0
        self._lock = threading.Lock()

    def add(self, event: dict, *, error: bool = False) -> None:
        with self._lock:
            if error:
                self.record_errors += 1
            event["seq"] = len(self.events) + 1
            event["ts"] = time.time()
            self.events.append(event)

    def snapshot(self) -> dict:
        with self._lock:
            events = [dict(e) for e in self.events]
            errs = self.record_errors
        return {**summarize(events, errs), "events": events}


_scope: contextvars.ContextVar = contextvars.ContextVar("cost_scope", default=None)
DEFAULT = Ledger()       # 没开 scope 时的落点。公开名：run.py 直接数它算 leaked_to_default


def current() -> Ledger:
    return _scope.get() or DEFAULT


@contextlib.contextmanager
def scope():
    """with cost.scope() as ledger: ... —— 期间（含其中创建的 task）的 record 都进这本账。"""
    led = Ledger()
    tok = _scope.set(led)
    try:
        yield led
    finally:
        _scope.reset(tok)


def record(site: str, rm, outcome: str = "ok") -> None:
    """唯一的上报入口。**绝不抛。**

    调用点约定（每处都一样）：
        rm = None; outcome = "interrupted"
        try:
            ...  循环里 if isinstance(m, ResultMessage): rm = m
            outcome = "ok"                      ← try 体最后一行
        except X as e:
            outcome = f"exception:{type(e).__name__}"   （或 "timeout"）
        finally:
            cost.record(site, rm, outcome)      ← 传变量 rm，不写字面 None

    ★ 为什么在 finally：ResultMessage 是流的最后一条，SDK 异常或 wait_for 超时完全可能
    发生在收到 rm【之后】（如 __aexit__ 断开时）—— 钱已花、rm 在手，except 里写 record(None)
    会把它记成「量不到」；而 record 后面若还有会抛的语句，except 里再记一次就是双记。
    finally 恰好一次，两个问题一起解决。
    ★ 为什么 outcome 初值是 "interrupted" 而不是 "ok"：answer() 没有 except、异常直接外抛，
    CancelledError 也不进 except —— 初值是 ok 的话这些都会被记成成功。

    ★ 为什么保护必须在这里、不能依赖调用点外层的 try：七处外层覆盖面各不相同。
    fixer / diagnose / review 只捕 ClaudeSDKError，answer 没有 try —— 埋点抛非 SDK 异常
    会把闭环掀翻；translate_query / expand_query 的 except Exception 更糟：会【静默】
    把翻译结果丢掉、退回原 query，检索结果随之改变，RAG 基线被污染而且没有任何报错。
    """
    try:
        ev = from_result(rm) if rm is not None else _empty_event()
        ev["site"] = site
        ev["stage"] = SITE_STAGE.get(site, "(未知调用点)")
        ev["outcome"] = str(outcome)
        current().add(ev)
    except Exception as e:
        # 埋点自己坏了：计数 + 留一条 error event（报告能看见），不外泄
        try:
            current().add({"site": site, "stage": SITE_STAGE.get(site, "(未知调用点)"),
                           "outcome": "record_error",
                           "error": f"{type(e).__name__}: {e}"[:200],
                           **{**_empty_event(), "no_result": rm is None,
                              "model": "(埋点失败)"}},
                          error=True)
        except Exception:
            pass


# ═══════════════════════════════════════════ 读数：cost.py --report

def _fmt_usd(v) -> str:
    return "—" if v is None else f"${v:.4f}"


def _fmt_ratio(r) -> str:
    return "量不到（分母 0）" if r is None else f"{r:.1%}"


def report(paths: list[str], out=sys.stdout) -> int:
    """逐个文件打印 cost 段摘要。不花钱、不调模型。返回读不了的文件数。"""
    bad = 0
    for p in paths:
        print(f"\n━━━ {p}", file=out)
        try:
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
        except Exception as e:
            print(f"  读不了：{type(e).__name__}: {e}", file=out)
            bad += 1
            continue
        s = summarize_record(rec)
        if not s["has_cost"]:
            print(f"  无 cost 段：{s['why']}", file=out)
            continue
        print(f"  run_id={s['run_id']} outcome={s['outcome']} 修复 {s['fix_rounds']} 轮", file=out)
        print(f"  总计 {_fmt_usd(s['total_usd'])} | 调用 {s['calls']} 次 | "
              f"usd 未上报 {s['unreported_usd_calls']} 次", file=out)
        tot = s["total_usd"] or 0.0
        for title, key in (("by_site", "by_site"), ("by_stage", "by_stage")):
            print(f"  {title}:", file=out)
            for name, b in sorted((s[key] or {}).items(), key=lambda kv: -kv[1].get("usd", 0)):
                share = f"{b['usd'] / tot:.1%}" if tot else "—"
                t = b.get("tokens", {})
                print(f"    {name:<28} {_fmt_usd(b['usd'])} {share:>6} | {b['calls']} 次 "
                      f"{b.get('num_turns', 0)} turns | in {t.get('input', 0)} out {t.get('output', 0)} "
                      f"cache_read {t.get('cache_read', 0)} cache_creation {t.get('cache_creation', 0)} "
                      f"| 缓存命中比 {_fmt_ratio(cache_ratio(t))}", file=out)
        print("  by_model:", file=out)
        for mid, b in (s["by_model"] or {}).items():
            print(f"    {mid:<28} {_fmt_usd(b['usd'])} | {b['calls']} 次 | {b['tokens']}", file=out)
        # 交叉核对：顶层（来自 usage）vs by_model 合计（来自 model_usage），不一致如实列。
        # ★ 只拿【带 model_usage 的】event 求顶层合计再比：rm=None（超时/异常）的调用
        # by_model 那边必然是 0，拿全量比会让 ⚠ 每次都亮，而那不是 SDK 口径问题
        bm = s["by_model"] or {}
        m_usd = sum(b["usd"] for b in bm.values())
        m_tok = {k: sum(b["tokens"].get(k, 0) for b in bm.values()) for k in TOKEN_KEYS}
        evs = [e for e in (rec["cost"].get("events") or []) if e.get("models")]
        t_usd = sum(e.get("usd") or 0.0 for e in evs if e.get("usd_reported"))
        t_tok = {k: sum((e.get("tokens") or {}).get(k, 0) or 0 for e in evs) for k in TOKEN_KEYS}
        miss = (bm.get("(未上报)") or {}).get("calls", 0)
        print(f"  交叉核对（只含带 model_usage 的 {len(evs)} 次调用）："
              f"usd {_fmt_usd(t_usd)} vs by_model {_fmt_usd(m_usd)}"
              f"{'' if abs(t_usd - m_usd) <= 1e-9 else '  ⚠ USD 不一致'}；"
              f"tokens {t_tok} vs by_model {m_tok}"
              f"{'' if m_tok == t_tok else '  ⚠ tokens 不一致'}", file=out)
        if miss:
            print(f"  交叉核对不完整：{miss} 次调用没有 model_usage（未计入上面的比较）", file=out)
        print(f"  健康数：malformed_fields={s['malformed_fields']} record_errors={s['record_errors']} "
              f"leaked_to_default={s['leaked_to_default']} by_outcome={s['by_outcome']}", file=out)
    return bad


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] != "--report" or len(args) < 2:
        print(__doc__.splitlines()[2].strip())
        raise SystemExit(2)
    raise SystemExit(1 if report(args[1:]) else 0)
