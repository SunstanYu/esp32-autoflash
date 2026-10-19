"""图路由契约 + 崩溃也落记录（2026-10-18，haiku · v-oob-02 的 KeyError('等人') 之后补）。全打桩。

【起因】graph.after_diagnose 在预算内遇到「问人」时返回 "等人"（节点名），而 build() 里
「诊断」的边映射只有标签 "问人" → LangGraph 抛 KeyError，整个 run 不落记录、成本一起丢。
5c8227b（9-21）引入；sonnet 从没在预算内选过问人，所以一直没炸。
更糟的是 tests/test_graph.py:38、test_nodes.py:510 断言 `after_diagnose(...) == "等人"`
—— 只验了路由函数的返回值，没验它在边映射里有没有键，把 bug 钉成了契约。

【守什么】
  ① ★ 结构：build() 里每条条件边，其路由函数【可能返回的每个值】都在该边映射的键里。
     静态：AST 收集路由函数 return 表达式里的字符串常量（排除 dict 的键）；
     「等人」的 after_wait_human 返回 State 里的 human_resume → 收集全仓所有待办的「做完之后」取值。
     动态：after_diagnose 对七个动作 + 未知动作 × 预算内/预算用完，返回值都在键里
  ② ★ 端到端：sealed() + 真 graph.build()，[查板子, 问人]（预算内）→ outcome ASK_HUMAN、
     question 进 decisions；经 run.run_graph 也不是 CRASH
  ③ ★ F2：图抛异常 → run_graph 返回 outcome=CRASH + 异常信息 + traceback，成本段保住；
     KeyboardInterrupt 不吞；build_record 带 error_traceback；run.main 照样写 runs/<id>.json
  ④ F3：run_eval.run_one 的记录带子进程 stderr 尾部
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import inspect
import io
import json
import os
import pathlib
import sys
import tempfile
import textwrap

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "eval"))

os.environ.pop("ESP32_AUTOFLASH_MODEL_MAP", None)
os.environ["ESP32_AUTOFLASH_TARGET"] = "selftest"
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                       # noqa: E402
from fakes import check, section, sealed, FakeMCP  # noqa: E402

from claude_agent_sdk import ResultMessage         # noqa: E402

import cost                                        # noqa: E402
import diagnose                                    # noqa: E402
import graph                                       # noqa: E402
import judge                                       # noqa: E402
import run as _run                                 # noqa: E402

def _rg(app, init=None):
    """run.run_graph；异常外泄时转成一条可断言的 outcome（变异「去掉兜底」要红在断言上，不是崩溃）。"""
    init = init if init is not None else {}
    try:
        return asyncio.run(_run.run_graph(app, init, {"recursion_limit": 60}))
    except Exception as e:                         # noqa: BLE001
        return {"outcome": f"<外泄 {type(e).__name__}>"}, {}


APP = graph.build()
BRANCHES = {node: (name, br) for node, d in APP.builder.branches.items() for name, br in d.items()}


# ══════════════════════════════════════════ ① 结构：返回值 ⊆ 边映射的键

section("① 每条条件边：路由函数可能的返回值都在边映射的键里")


def _return_literals(fn) -> set[str]:
    """路由函数 return 表达式里出现的字符串常量；dict 的【键】不算（那是动作名，不是去向）。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    keys = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Dict):
            keys.update(id(k) for k in n.keys if k is not None)
        # s.get("state_key") 的参数是 State 的键，不是去向
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                and isinstance(n.func.value, ast.Name) and n.func.value.id == "s"):
            keys.update(id(a) for a in n.args)
    out = set()
    for r in ast.walk(tree):
        if isinstance(r, ast.Return) and r.value is not None:
            for n in ast.walk(r.value):
                if (isinstance(n, ast.Constant) and isinstance(n.value, str)
                        and id(n) not in keys):
                    out.add(n.value)
    return out


def _all_resume_values() -> set[str]:
    """全仓待办的「做完之后」取值：judge.todo(..., resume=) 调用 + dict 字面量里的 "做完之后"。"""
    vals = set()
    default = inspect.signature(judge.todo).parameters["resume"].default
    for path in (ROOT / "graph.py", ROOT / "judge.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "todo":
                arg = (n.args[2] if len(n.args) > 2 else
                       next((k.value for k in n.keywords if k.arg == "resume"), None))
                if arg is None:
                    vals.add(default)
                elif isinstance(arg, ast.Constant):
                    vals.add(arg.value)
                else:
                    vals.add("<非字面量>")
            if isinstance(n, ast.Dict):
                for k, v in zip(n.keys, n.values):
                    if isinstance(k, ast.Constant) and k.value == "做完之后":
                        # judge.todo 自己的 {"做完之后": resume} 是形参，取值已在上面按调用点收集
                        if isinstance(v, ast.Name) and v.id == "resume":
                            continue
                        vals.add(v.value if isinstance(v, ast.Constant) else "<非字面量>")
    return vals


check("图里有 9 条条件边（编译/烧录/读串口/诊断/取证/查文档/再采数据/修复/等人）",
      sorted(BRANCHES), sorted(["编译", "烧录", "读串口", "诊断", "取证", "查文档", "再采数据",
                                "修复", "等人"]))
for node, (name, br) in sorted(BRANCHES.items()):
    fn = getattr(graph, name)
    keys = set(br.ends)
    if name == "after_wait_human":
        rets = _return_literals(fn) | (_all_resume_values() - {"", None})
    else:
        rets = _return_literals(fn)
    check(f"{node} → {name}：静态可见的返回值非空（不是空过）", bool(rets), True)
    check(f"{node} → {name}：返回值 {sorted(rets)} ⊆ 边映射键 {sorted(keys)}",
          sorted(rets - keys), [])
    check(f"{node} → {name}：边映射的目标都是真实节点",
          sorted(set(br.ends.values()) - set(APP.builder.nodes)), [])
check("待办「做完之后」没有非字面量（否则静态核不了）", "<非字面量>" in _all_resume_values(), False)

# 动态：诊断是唯一由【模型】决定返回值的边，七个动作 + 胡写 × 预算内 / 预算用完 全部过一遍
ends = BRANCHES["诊断"][1].ends
budget = judge.MAX_DECISIONS
bad = []
for act in list(diagnose.ACTIONS) + ["瞎编的", ""]:
    for n_dec in (0, budget - 1, budget, budget + 3):
        r = graph.after_diagnose({"action": act, "decisions": [{}] * n_dec})
        if r not in ends:
            bad.append((act, n_dec, r))
check(f"after_diagnose：{len(diagnose.ACTIONS)} 个动作 + 未知 × 4 种预算状态，返回值全在边映射里", bad, [])
check("问人（预算内）→ 标签「问人」→ 节点「等人」",
      ends.get(graph.after_diagnose({"action": "问人", "decisions": []})), "等人")


# ══════════════════════════════════════════ ② 端到端：预算内问人

section("② 端到端：[查板子, 问人]（预算内）→ ASK_HUMAN，question 落进 decisions")
OKC = {"编译结果": "成功", "构建产物": "/nonexistent"}
OKF = {"烧录结果": "成功", "端口": "/dev/cu.fake"}
EMPTY = {"输出": "", "行数": None, "端口": "/dev/cu.fake"}
STATUS = {"检测到的板子": "Adafruit"}
Q = "串口一直为空、源码看过没问题，板子 USB 线是不是接在数据口上？"


def D(a, fx=None, q=""):
    d = diagnose.Decision(a, "（桩）")
    d.forensics = fx or []
    d.question = q
    return d


def _mcp():
    return FakeMCP(status=[STATUS], compile=[OKC], flash=[OKF], serial=[EMPTY])


with sealed(mcp=_mcp(), decisions=[D("查板子", ["verify_image"]), D("问人", q=Q)],
            forensics={}, max_rounds=99) as f:
    try:
        st, err = f.run_graph(), None
    except Exception as e:                         # noqa: BLE001
        st, err = {}, f"{type(e).__name__}: {e}"
    check("图不抛异常（原来是 KeyError('等人')）", err, None)
    check("outcome == ASK_HUMAN", st.get("outcome"), "ASK_HUMAN")
    acts = [d.get("action") for d in st.get("decisions", [])]
    check("决策序列 = [查板子, 问人]（问人在预算内）", acts, ["查板子", "问人"])
    check("预算确实没用完（排除走预算分支绕开 bug）", len(acts) < judge.MAX_DECISIONS, True)
    check("question 原文落进 decisions", [d.get("question") for d in st.get("decisions", [])
                                          if d.get("action") == "问人"], [Q])
    check("经过了「等人」节点（非交互的提问日志）", "agent 有问题" in f.log.text(), True)
    check("问题原文进了收尾待办", (st.get("human_todo") or {}).get("动作"), Q)

with sealed(mcp=_mcp(), decisions=[D("问人", q=Q)], forensics={}, max_rounds=99) as f:
    final, sec = _rg(graph.build(), {"fix_round": 0, "rounds": [], "decisions": [], "run_id": "t"})
    check("经 run.run_graph：第一次决策就问人 → ASK_HUMAN，不是 CRASH", final.get("outcome"), "ASK_HUMAN")
    check("经 run.run_graph：正常结束时没有 error_traceback", final.get("error_traceback"), None)

with sealed(mcp=_mcp(), decisions=[D("升级给人")], forensics={}, max_rounds=99) as f:
    st = f.run_graph()
    check("升级给人（预算内）→ ASK_HUMAN", st.get("outcome"), "ASK_HUMAN")


# ══════════════════════════════════════════ ③ F2：图抛异常也落记录

section("③ F2：图抛异常 → outcome=CRASH，成本段保住")


def RM(usd=0.0123):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id="s", total_cost_usd=usd,
                         usage={"input_tokens": 10, "output_tokens": 2},
                         model_usage={"m": {"inputTokens": 10, "outputTokens": 2, "costUSD": usd}})


class _CrashApp:
    """先花一笔钱（诊断），再抛 —— 和 haiku · v-oob-02 的形状一样。"""
    def __init__(self, exc):
        self.exc = exc

    async def ainvoke(self, init, config=None):
        async def node():
            cost.record("diagnose.decide", RM())
        await asyncio.create_task(node())
        raise self.exc


final, sec = _rg(_CrashApp(KeyError("等人")))
check("outcome == CRASH", final.get("outcome"), "CRASH")
check("final_message 带异常类型与内容", final.get("final_message"), "KeyError: '等人'")
check("error_traceback 里有 KeyError", "KeyError" in (final.get("error_traceback") or ""), True)
check("error_traceback 有长度上限（≤ 3000）", len(final.get("error_traceback") or "") <= 3000, True)
check("★ 成本段保住：崩溃前的那笔诊断在账上",
      [e.get("site") for e in sec.get("events", [])], ["diagnose.decide"])
check("★ 成本段保住：total_usd", round(sec.get("total_usd", -1), 6), 0.0123)
check("leaked_to_default 照样算（= 0）", sec.get("leaked_to_default"), 0)

# 真图里的异常（不只是假 app）：诊断节点自己抛 —— run_graph 照样兜住
with sealed(mcp=_mcp(), decisions=[RuntimeError("诊断炸了")], forensics={}, max_rounds=99) as f:
    final2, _ = _rg(graph.build(), {"fix_round": 0, "rounds": [], "decisions": [], "run_id": "t"})
check("真 graph 里节点抛异常 → CRASH", final2.get("outcome"), "CRASH")
check("真 graph：final_message 指向原异常", "诊断炸了" in (final2.get("final_message") or ""), True)

for exc in (KeyboardInterrupt(), asyncio.CancelledError()):
    try:
        asyncio.run(_run.run_graph(_CrashApp(exc), {}, {"recursion_limit": 5}))
        leaked = None
    except BaseException as e:                     # noqa: BLE001
        leaked = type(e).__name__
    check(f"{type(exc).__name__} 不被吞（照常中止）", leaked, type(exc).__name__)

rec = _run.build_record(final, 1.0, "crash-t", sec)
check("build_record：outcome CRASH 原样落", rec.get("outcome"), "CRASH")
check("build_record：error_traceback 落进记录", "KeyError" in (rec.get("error_traceback") or ""), True)
check("build_record：decisions / actions_taken 为空列表（State 随异常丢失，不是缺字段）",
      (rec.get("decisions"), rec.get("actions_taken")), ([], []))
check("build_record：记录可 JSON 序列化", json.loads(json.dumps(rec, ensure_ascii=False))["outcome"],
      "CRASH")
rec_ok = _run.build_record({"outcome": "PASS"}, 1.0, "t", {})
check("build_record：正常结束 error_traceback 是 None", rec_ok.get("error_traceback", "<缺字段>"), None)

# run.main 端到端：图崩了也写 runs/<id>.json、退出码 1
section("③b run.main：崩溃也写 runs/<id>.json")


class _FakeConn:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *a):
        return False


_saved = {"build": _run.graph.build, "bind": _run.graph.bind, "EmbeddedMCP": _run.EmbeddedMCP,
          "RUNS_DIR": _run.RUNS_DIR, "argv": sys.argv, "max_rounds": judge.MAX_FIX_ROUNDS}
import target as _tgt                              # noqa: E402
_saved_ebd = _tgt.ensure_build_dir
with tempfile.TemporaryDirectory() as td:
    try:
        _run.graph.build = lambda: _CrashApp(KeyError("等人"))
        _run.graph.bind = lambda m: None
        _run.EmbeddedMCP = lambda *a, **k: _FakeConn()
        _run.RUNS_DIR = td
        _tgt.ensure_build_dir = lambda *a, **k: None
        sys.argv = ["run.py", "--run-id", "crash-main"]
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = asyncio.run(_run.main())
        except Exception as e:                     # noqa: BLE001
            rc = f"<外泄 {type(e).__name__}>"
        p = pathlib.Path(td) / "crash-main.json"
        check("main：退出码 1", rc, 1)
        check("main：runs/<id>.json 写了", p.is_file(), True)
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8"))
            check("main：记录 outcome CRASH", d.get("outcome"), "CRASH")
            check("main：记录带 traceback", "KeyError" in (d.get("error_traceback") or ""), True)
            check("main：记录带成本段（崩溃前那笔）", round(d.get("cost", {}).get("total_usd", -1), 6),
                  0.0123)
            check("main：model_map 字段照旧", d.get("model_map"), {})
    finally:
        _run.graph.build, _run.graph.bind = _saved["build"], _saved["bind"]
        _run.EmbeddedMCP, _run.RUNS_DIR = _saved["EmbeddedMCP"], _saved["RUNS_DIR"]
        sys.argv, judge.MAX_FIX_ROUNDS = _saved["argv"], _saved["max_rounds"]
        _tgt.ensure_build_dir = _saved_ebd


# ══════════════════════════════════════════ ④ F3：stderr 尾部

section("④ F3：run_eval 记录带子进程 stderr 尾部")
import corpus                                      # noqa: E402
import run_eval                                    # noqa: E402

ERR = "Traceback (most recent call last):\n  ...\nKeyError: '等人'\n"


class _P:
    def __init__(self, err):
        self.stdout, self.stderr, self.returncode = "stdout 尾巴", err, 1


_s = {n: getattr(run_eval, n) for n in ("inject", "restore_golden", "reset_budget")}
_sub = run_eval.subprocess.run
import recover_board                               # noqa: E402
_fp = recover_board.find_port
try:
    run_eval.inject = run_eval.restore_golden = run_eval.reset_budget = lambda *a, **k: None
    recover_board.find_port = lambda *a, **k: "/dev/fake"
    for err, want in ((ERR, ERR), ("x" * 5000, "x" * 1500), ("", ""), (None, "")):
        run_eval.subprocess.run = lambda *a, _e=err, **k: _P(_e)
        with contextlib.redirect_stdout(io.StringIO()):
            rec = asyncio.run(run_eval.run_one(corpus.by_id("r01-null-deref"), 3, False,
                                               run_id_prefix="routetest-"))
        check(f"stderr={'None' if err is None else len(err)} 字 → stderr_tail 长 {len(want)}",
              rec.get("stderr_tail", "<缺字段>"), want)
finally:
    for n, v in _s.items():
        setattr(run_eval, n, v)
    run_eval.subprocess.run = _sub
    recover_board.find_port = _fp

fakes.done()
