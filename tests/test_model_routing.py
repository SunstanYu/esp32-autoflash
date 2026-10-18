"""per-site 模型路由的契约测试（2026-10-18）。全打桩：不调模型、不碰板子、断网也该绿。

【守什么】计划 .claude/handoffs/2026-10-18-查文档路由-计划.md 的 A5 / A17 / §3.4 / §6：
  ① config 接口：MODEL_SITES == cost.SITE_STAGE 的键；_parse_model_map 的合法/非法输入；
     model_for 未知 site 抛错
  ② ★ 默认等价：不设 ESP32_AUTOFLASH_MODEL_MAP 时，七个调用点传给 ClaudeAgentOptions
     的 model 与 config.AGENT_MODEL 逐字相同（并且就是改动前的字面值 "sonnet"）
  ③ ★ 运行时读取：改 config.AGENT_MODEL → 七处同步变（不是 import 时拷贝）
  ④ ★ 只动指定的 site：7×7 矩阵，每次只覆盖一个 site，断言只有它变、其余六个不变
  ⑤ ★ 源码层：每个模块里 model_for("X") 的字面量与 cost.record("X") 的字面量逐一对应；
     不再残留 model=config.AGENT_MODEL。
     为什么需要这条（reviewer Q7）：docs_rag.translate_query / expand_query 外层是
     `except Exception`，site 写错时 model_for 抛的 KeyError 会被静默吞掉 ——
     翻译退回原 query、记一笔 exception 0 美元，正好伪装成「查了文档但 translate_query 不花钱」
  ⑥ 环境变量：未知 site 在 import config 时就失败（子进程验证）；合法覆盖经子进程透传生效
  ⑦ run.build_record 带 model_map（默认 {}，覆盖时如实记录）

【坏味道提醒】④ 是真正有分辨力的那条：② 在「七处全写死 AGENT_MODEL」时也是绿的。
"""
from __future__ import annotations

import ast
import asyncio
import collections
import inspect
import json
import os
import pathlib
import subprocess
import sys
import textwrap

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

# ★ 必须在 import config 之前清掉：终端里若残留 MODEL_MAP，默认等价那组会测到错的东西。
# （run_all.py 的 HERMETIC 没有设死这个变量，所以这里自己负责。）
os.environ.pop("ESP32_AUTOFLASH_MODEL_MAP", None)
os.environ.setdefault("ESP32_AUTOFLASH_TARGET", "selftest")
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                       # noqa: E402
from fakes import check, section                   # noqa: E402

import claude_agent_sdk                            # noqa: E402
from claude_agent_sdk import (AssistantMessage, ResultMessage,   # noqa: E402
                              TextBlock, ToolUseBlock)

import config                                      # noqa: E402
import cost                                        # noqa: E402

_missing = [n for n in ("MODEL_SITES", "MODEL_BY_SITE", "model_for", "_parse_model_map")
            if not hasattr(config, n)]
check(f"config 提供 per-site 接口（缺：{_missing}）", _missing, [])
if _missing:
    fakes.done()

import diagnose                                    # noqa: E402
import docs_rag                                    # noqa: E402
import fixer                                       # noqa: E402
import review as _rv                               # noqa: E402

SITES_ALL = tuple(cost.SITE_STAGE)


# ══════════════════════════════════════════ ① config 接口

section("① config 接口")
check("MODEL_SITES 与 cost.SITE_STAGE 的键集合一致（七个）",
      sorted(config.MODEL_SITES), sorted(SITES_ALL))
check("MODEL_SITES 恰好 7 个、无重复", (len(config.MODEL_SITES), len(set(config.MODEL_SITES))), (7, 7))
check("默认 MODEL_BY_SITE == {}（终端变量已清）", config.MODEL_BY_SITE, {})
check("AGENT_MODEL 仍是改动前的字面值 'sonnet'", config.AGENT_MODEL, "sonnet")


def _raises(fn, *a):
    """SystemExit 也算（config 和 target.current 一样用 SystemExit 大声失败是允许的）。"""
    try:
        fn(*a)
    except BaseException as e:                     # noqa: BLE001
        return type(e).__name__
    return None


check("_parse_model_map('') == {}", config._parse_model_map(""), {})
check("_parse_model_map('  ') == {}（只有空白）", config._parse_model_map("  "), {})
check("_parse_model_map 单项",
      config._parse_model_map("diagnose.decide=haiku"), {"diagnose.decide": "haiku"})
check("_parse_model_map 多项 + 空白容忍",
      config._parse_model_map(" diagnose.decide = haiku , fixer.fix=sonnet "),
      {"diagnose.decide": "haiku", "fixer.fix": "sonnet"})
check("_parse_model_map 未知 site 抛错", _raises(config._parse_model_map, "a.b=c") is not None, True)
check("_parse_model_map 拼错一个字母的 site 抛错（diagnose.decid）",
      _raises(config._parse_model_map, "diagnose.decid=haiku") is not None, True)
check("_parse_model_map 缺 '=' 抛错", _raises(config._parse_model_map, "diagnose.decide") is not None, True)
check("_parse_model_map 空模型名抛错（'diagnose.decide='）",
      _raises(config._parse_model_map, "diagnose.decide=") is not None, True)
check("model_for 未知 site 抛 KeyError", _raises(config.model_for, "nope"), "KeyError")
for s in SITES_ALL:
    check(f"model_for({s!r}) 默认 is AGENT_MODEL", config.model_for(s) is config.AGENT_MODEL, True)


# ══════════════════════════════════════════ 捕获 options.model 的假客户端

SEEN: list[str] = []


def _rm():
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s", total_cost_usd=0.001,
                         usage={"input_tokens": 1, "output_tokens": 1},
                         model_usage={})


def _cli(msgs):
    class _Cli:
        def __init__(self, options=None, **kw):
            SEEN.append(getattr(options, "model", "<无 options>"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, text):
            pass

        async def receive_response(self):
            for m in msgs:
                yield m
            yield _rm()
    return _Cli


_CLI_HOMES = (fixer, diagnose, _rv, claude_agent_sdk)    # docs_rag 是函数内 import，换 SDK 本体
_saved_cli = {m: m.ClaudeSDKClient for m in _CLI_HOMES}


def _install(cli):
    for m in _CLI_HOMES:
        m.ClaudeSDKClient = cli


def _uninstall():
    for m, c in _saved_cli.items():
        m.ClaudeSDKClient = c


def _text(t):
    return AssistantMessage(content=[TextBlock(text=t)], model="fake")


def quiet(*a, **k):
    pass


diagnose._board_now = lambda: '{"设备": [], "结论": "（桩）"}'
_ACTION = "改代码" if "改代码" in diagnose.ACTIONS else next(iter(diagnose.ACTIONS))
DG_ARGS = dict(fix_round=1, max_rounds=3, reason="R", fix_hint="H",
               details={"k": "v"}, history=[], rounds=[])
_HITS = [{"score": 0.71, "语义": 0.71, "关键词": 0.0, "source": "fake.pdf",
          "text": "GPIO interrupt is configured via GPIO_PINn_INT_TYPE.",
          "查询": "GPIO interrupt configuration"}]
docs_rag.search_multi = lambda qs, k=docs_rag.TOP_K: [dict(h) for h in _HITS]
docs_rag.MULTI_QUERY = False

SITES = {
    "fixer.fix": (
        lambda: fixer.fix("HINT", log=quiet),
        [AssistantMessage(content=[TextBlock(text="改了一处"),
                                   ToolUseBlock(id="t1", name="Edit",
                                                input={"file_path": "a.ino",
                                                       "old_string": "a", "new_string": "b"})],
                          model="fake")]),
    "fixer.probe_model_alive": (lambda: fixer.probe_model_alive(timeout_s=5), [_text("好")]),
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
        lambda: docs_rag.answer("GPIO interrupt configuration"),   # 英文 → 不触发翻译
        [_text(json.dumps({"能答": True, "答案": "用 INT_TYPE [1]", "引用": [1],
                           "为什么不能答": ""}, ensure_ascii=False))]),
}
check("SITES 覆盖全部七个调用点", sorted(SITES), sorted(SITES_ALL))


def model_seen(site) -> list[str]:
    """跑一次 site，返回它构造的所有 ClaudeSDKClient 收到的 options.model。"""
    factory, msgs = SITES[site]
    SEEN.clear()
    _install(_cli(msgs))
    try:
        with cost.scope():
            try:
                asyncio.run(factory())
            except BaseException as e:             # noqa: BLE001
                SEEN.append(f"<外泄 {type(e).__name__}: {e}>")
    finally:
        _uninstall()
    return list(SEEN)


def snapshot() -> dict:
    return {s: model_seen(s) for s in SITES_ALL}


# ══════════════════════════════════════════ ② 默认等价

section("② 默认：七处都用 AGENT_MODEL（== 改动前的 'sonnet'）")
base = snapshot()
for s in SITES_ALL:
    check(f"{s}：恰好起 1 个会话且 model == AGENT_MODEL", base[s], [config.AGENT_MODEL])
    check(f"{s}：model 字面值 == 'sonnet'（与改动前一致）", base[s], ["sonnet"])


# ══════════════════════════════════════════ ③ 运行时读取 AGENT_MODEL

section("③ 改 config.AGENT_MODEL → 七处同步变（运行时读取，不是 import 时拷贝）")
_orig_agent = config.AGENT_MODEL
config.AGENT_MODEL = "probe-agent-model"
try:
    alt = snapshot()
finally:
    config.AGENT_MODEL = _orig_agent
for s in SITES_ALL:
    check(f"{s}：跟随 AGENT_MODEL", alt[s], ["probe-agent-model"])


# ══════════════════════════════════════════ ④ 7×7 矩阵：只动指定 site

section("④ 每次只覆盖一个 site → 只有它变，其余六个不变")
_orig_map = dict(config.MODEL_BY_SITE)
for target_site in SITES_ALL:
    config.MODEL_BY_SITE.clear()
    config.MODEL_BY_SITE[target_site] = "probe-small"
    try:
        got = snapshot()
    finally:
        config.MODEL_BY_SITE.clear()
        config.MODEL_BY_SITE.update(_orig_map)
    changed = sorted(s for s in SITES_ALL if got[s] != base[s])
    check(f"覆盖 {target_site}：变化的恰好是它自己", changed, [target_site])
    check(f"覆盖 {target_site}：它拿到 probe-small", got[target_site], ["probe-small"])

# 计划里真正要跑的那一种组合：diagnose.decide=haiku（经 _parse_model_map 解析，不手写 dict）
config.MODEL_BY_SITE.clear()
config.MODEL_BY_SITE.update(config._parse_model_map("diagnose.decide=haiku"))
try:
    got = snapshot()
finally:
    config.MODEL_BY_SITE.clear()
    config.MODEL_BY_SITE.update(_orig_map)
check("diagnose.decide=haiku：诊断用 haiku", got["diagnose.decide"], ["haiku"])
check("diagnose.decide=haiku：其余六处仍是 sonnet",
      {s: got[s] for s in SITES_ALL if s != "diagnose.decide"},
      {s: ["sonnet"] for s in SITES_ALL if s != "diagnose.decide"})

# 覆盖 + 改 AGENT_MODEL：覆盖的 site 不跟 AGENT_MODEL 走，未覆盖的跟
config.MODEL_BY_SITE["diagnose.decide"] = "probe-small"
config.AGENT_MODEL = "probe-agent-model"
try:
    got = snapshot()
finally:
    config.AGENT_MODEL = _orig_agent
    config.MODEL_BY_SITE.clear()
    config.MODEL_BY_SITE.update(_orig_map)
check("覆盖优先于 AGENT_MODEL", got["diagnose.decide"], ["probe-small"])
check("未覆盖的跟 AGENT_MODEL", got["fixer.fix"], ["probe-agent-model"])


# ══════════════════════════════════════════ ⑤ 源码层：字面量对应

section("⑤ 源码层：model_for(\"X\") 与 cost.record(\"X\") 逐一对应")


def _literals(tree, attr_owner, attr_name):
    """收集 <owner>.<name>("字面量", ...) 的第一个参数；非字面量记成 '<非字面量>'。"""
    out = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == attr_name
                and isinstance(node.func.value, ast.Name) and node.func.value.id == attr_owner):
            a0 = node.args[0] if node.args else None
            out.append(a0.value if isinstance(a0, ast.Constant) and isinstance(a0.value, str)
                       else "<非字面量>")
    return out


def _agent_model_kw(tree):
    """model=config.AGENT_MODEL 这种残留（改漏了一处）。"""
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "model":
            v = node.value
            if isinstance(v, ast.Attribute) and v.attr == "AGENT_MODEL":
                n += 1
    return n


all_mf: list[str] = []
for mod in (diagnose, fixer, _rv, docs_rag):
    tree = ast.parse(inspect.getsource(mod))
    mf = _literals(tree, "config", "model_for")
    rec = _literals(tree, "cost", "record")
    all_mf += mf
    check(f"{mod.__name__}：model_for 字面量多重集 == cost.record 字面量多重集",
          sorted(collections.Counter(mf).items()), sorted(collections.Counter(rec).items()))
    check(f"{mod.__name__}：model_for 至少出现一次（不是空过）", len(mf) >= 1, True)
    check(f"{mod.__name__}：不再残留 model=config.AGENT_MODEL", _agent_model_kw(tree), 0)
check("四个模块的 model_for 字面量恰好覆盖七个 site 各一次",
      sorted(all_mf), sorted(SITES_ALL))

# 同一函数里两者都出现时，必须完全一致（translate / expand / answer / probe 是这种形状）
for fn, site in ((docs_rag.translate_query, "docs_rag.translate_query"),
                 (docs_rag.expand_query, "docs_rag.expand_query"),
                 (docs_rag.answer, "docs_rag.answer"),
                 (fixer.probe_model_alive, "fixer.probe_model_alive")):
    t = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    check(f"{fn.__qualname__}：函数内 model_for 与 cost.record 都是 {site!r}",
          (_literals(t, "config", "model_for"), _literals(t, "cost", "record")), ([site], [site]))

# _options() 形状的三个：options 构造在 _options 里，记账在 decide/fix/review 里
for mod, opt_fn, rec_fn, site in ((diagnose, "_options", "decide", "diagnose.decide"),
                                  (fixer, "_options", "fix", "fixer.fix"),
                                  (_rv, "_options", "review", "review.review")):
    t_opt = ast.parse(textwrap.dedent(inspect.getsource(getattr(mod, opt_fn))))
    t_rec = ast.parse(textwrap.dedent(inspect.getsource(getattr(mod, rec_fn))))
    check(f"{mod.__name__}.{opt_fn}() 用 model_for({site!r})",
          _literals(t_opt, "config", "model_for"), [site])
    check(f"{mod.__name__}.{rec_fn}() 记账 site == {site!r}",
          _literals(t_rec, "cost", "record"), [site])


# ══════════════════════════════════════════ ⑥ 环境变量（子进程）

section("⑥ 环境变量 ESP32_AUTOFLASH_MODEL_MAP（子进程）")


def _py(code, mm):
    env = {**os.environ, "ESP32_AUTOFLASH_TARGET": "selftest"}
    if mm is None:
        env.pop("ESP32_AUTOFLASH_MODEL_MAP", None)
    else:
        env["ESP32_AUTOFLASH_MODEL_MAP"] = mm
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


PROBE = ("import json, config; print(json.dumps({s: config.model_for(s) "
         "for s in config.MODEL_SITES}, sort_keys=True))")
r = _py(PROBE, None)
check("不设变量：子进程退出 0", r.returncode, 0)
if r.returncode == 0:
    check("不设变量：七处都是 sonnet", set(json.loads(r.stdout.strip().splitlines()[-1]).values()),
          {"sonnet"})
r = _py(PROBE, "diagnose.decide=haiku")
check("diagnose.decide=haiku：子进程退出 0", r.returncode, 0)
if r.returncode == 0:
    m = json.loads(r.stdout.strip().splitlines()[-1])
    check("diagnose.decide=haiku：只有诊断变", {k: v for k, v in m.items() if v != "sonnet"},
          {"diagnose.decide": "haiku"})
r = _py("import config", "diagnose.decid=haiku")
check("拼错 site：import config 就失败（退出码非 0）", r.returncode != 0, True)
check("拼错 site：报错里点名了写错的 site", "diagnose.decid" in (r.stderr + r.stdout), True)
r = _py("import config", "")
check("空字符串：等同不设，退出 0", r.returncode, 0)


# ══════════════════════════════════════════ ⑦ run.build_record 带 model_map

section("⑦ run.build_record 的 model_map 字段")
import run as _run                                 # noqa: E402

rec = _run.build_record({"outcome": "PASS", "decisions": []}, 1.0, "t", {})
check("默认 model_map == {}", rec.get("model_map", "<缺字段>"), {})
config.MODEL_BY_SITE["diagnose.decide"] = "haiku"
try:
    rec = _run.build_record({"outcome": "PASS", "decisions": []}, 1.0, "t", {})
    snap = rec.get("model_map", "<缺字段>")
finally:
    config.MODEL_BY_SITE.clear()
    config.MODEL_BY_SITE.update(_orig_map)
check("覆盖时 model_map 如实记录，且是拷贝（config 事后清空不影响已生成的记录）",
      snap, {"diagnose.decide": "haiku"})
check("既有键一个不少", all(k in rec for k in ("run_id", "outcome", "decisions",
                                              "actions_taken", "cost")), True)
check("model_map 可 JSON 序列化（覆盖时）", json.loads(json.dumps(rec)).get("model_map"),
      {"diagnose.decide": "haiku"})

fakes.done()
