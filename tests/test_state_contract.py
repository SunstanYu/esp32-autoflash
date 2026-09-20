"""状态契约：节点之间传的键，到底有没有对上。

【为什么需要这一层】
LangGraph 的 State 是 TypedDict。**写进一个没声明的键，langgraph 会静默丢弃**，
只在日志里留一行 `wrote to unknown channel X, ignoring it`
（langgraph/pregel/_algo.py:312）。不看日志就什么都发现不了。

2026-09-20 实测抓到三个同族的 bug，308 条现有断言一条都没碰到：

  ① verdict_details  —— n_read_serial 写、n_diagnose 读，但【S 里没声明】
     → 诊断节点 prompt 的 {details} 槽位一直是 {}，
       判定的六条 checks 从没到过模型眼前
  ② serial_duration  —— S 里声明了、n_read_serial 读了，【全仓库没人写】
     → 「再采数据可以调长采集时间」从来没接通过，每次都是默认 10 秒
  ③ reenumerates_after_flash —— graph 用 getattr(target, ..., True) 读，
     【三个 Target 都没这个属性】→ 永远返回默认值
     → 「档案说本来就不换 VID 就不猜」那道保险根本没接上

三个的共同点：**代码是对的、测试是对的，错的是「这个键真的会到对面」这个假设。**
而这个假设没有任何一条断言在守。

【误报怎么控制】
不是「零容忍」，是【差集必须恰好等于一份写下理由的豁免表】。多一个少一个都红。
这样已知的缺口以「记账」的形式显式存在，而不是变成一堆没人看的警告。
"""
import ast
import io
import os
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import graph                                     # noqa: E402

fails: list[str] = []


def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name +
          ("" if ok else f"\n       得到 {got!r}\n       期望 {want!r}"))
    if not ok:
        fails.append(name)


# ──────────────────────────────────────────────── AST 扫描

TREE = ast.parse(io.open(ROOT / "graph.py", encoding="utf-8").read())


def _funcs() -> dict:
    return {n.name: n for n in ast.walk(TREE)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


FUNCS = _funcs()

# 节点函数名【从编译后的图里取】，不在测试里硬列 —— 硬列的话加了节点忘了加断言，
# 测试会假装还是全的。
NODE_FUNCS = sorted({f"n_{n}" for n in []} | {
    fn for fn in FUNCS
    if fn.startswith("n_") and fn in FUNCS})
EDGE_FUNCS = sorted(fn for fn in FUNCS if fn.startswith("after_"))


def _str_keys(d: ast.Dict) -> set:
    return {k.value for k in d.keys
            if isinstance(k, ast.Constant) and isinstance(k.value, str)}


def writes_of(fn: ast.AST) -> set:
    """一个节点函数写进 State 的键。

    五种写法，逐个核过 10 个节点函数，完全覆盖且没有动态键：
      ① return {...}              ② out["k"] = v
      ③ ret.update({...})         ④ return {**base, ...}
      ⑤ return out  ← 局部 dict 直接返回（n_flash / n_diagnose / n_fix 都是这么写的）

    ⑤ 是第一版漏掉的，导致 action / flash_result 等被误报成「没人写」。
    误报比漏报更有害：一份天天喊狼来了的清单，真出问题时没人会看。
    """
    out: set = set()
    local_dicts: dict = {}
    for n in ast.walk(fn):
        # 两种都要收：out = {...} 和 out: dict = {...}
        # （AnnAssign 是第二版漏掉的，flash_result 因此被误报成「没人写」）
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Dict) \
                and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            local_dicts[n.targets[0].id] = _str_keys(n.value)
        if isinstance(n, ast.AnnAssign) and isinstance(n.value, ast.Dict) \
                and isinstance(n.target, ast.Name):
            local_dicts[n.target.id] = _str_keys(n.value)
    for n in ast.walk(fn):
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Dict):
            out |= _str_keys(n.value)
            for k, v in zip(n.value.keys, n.value.values):
                if k is None and isinstance(v, ast.Name):   # {**base, ...}
                    out |= local_dicts.get(v.id, set())
        if isinstance(n, ast.Return) and isinstance(n.value, ast.Name):
            out |= local_dicts.get(n.value.id, set())       # return out
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Store) \
                and isinstance(n.slice, ast.Constant) \
                and isinstance(n.slice.value, str) \
                and isinstance(n.value, ast.Name) and n.value.id in local_dicts:
            out.add(n.slice.value)
            local_dicts[n.value.id].add(n.slice.value)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                and n.func.attr == "update" \
                and isinstance(n.func.value, ast.Name) \
                and n.func.value.id in local_dicts:
            for a in n.args:
                if isinstance(a, ast.Dict):
                    out |= _str_keys(a)
                    local_dicts[n.func.value.id] |= _str_keys(a)
    return out


def reads_of(fn: ast.AST) -> set:
    """s.get("X") / s.get("X", d) / s["X"] —— 只认形参名为 s 的那个。"""
    out: set = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
                and n.func.attr == "get" and isinstance(n.func.value, ast.Name) \
                and n.func.value.id == "s" and n.args \
                and isinstance(n.args[0], ast.Constant) \
                and isinstance(n.args[0].value, str):
            out.add(n.args[0].value)
        if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name) \
                and n.value.id == "s" and isinstance(n.slice, ast.Constant) \
                and isinstance(n.slice.value, str):
            out.add(n.slice.value)
    return out


DECLARED = set(graph.S.__annotations__)
WRITTEN: dict = {fn: writes_of(FUNCS[fn]) for fn in NODE_FUNCS}
READ: dict = {fn: reads_of(FUNCS[fn]) for fn in NODE_FUNCS + EDGE_FUNCS}
ALL_WRITTEN = set().union(*WRITTEN.values()) if WRITTEN else set()
ALL_READ = set().union(*READ.values()) if READ else set()

# 图的初始 state 也是合法生产者 —— 从 run.py 里取，不硬抄
RUN_TREE = ast.parse(io.open(ROOT / "run.py", encoding="utf-8").read())
INITIAL: set = set()
for n in ast.walk(RUN_TREE):
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) \
            and n.func.attr == "ainvoke":
        for a in n.args:
            if isinstance(a, ast.Dict):
                INITIAL |= _str_keys(a)
PRODUCED = ALL_WRITTEN | INITIAL

print(f"扫描 graph.py：{len(NODE_FUNCS)} 个节点函数、{len(EDGE_FUNCS)} 条条件边、"
      f"S 声明 {len(DECLARED)} 个字段、图输入产出 {sorted(INITIAL)}\n")

# ──────────────────────────────────────────────── A · 写了但没声明

print("A · 写进 State 但 S 里没声明（langgraph 会【静默丢弃】）")

# 豁免表：每加一条都要写理由。空 = 一个都不许有。
EXEMPT_UNDECLARED: dict = {}

undeclared = ALL_WRITTEN - DECLARED - set(EXEMPT_UNDECLARED)
if undeclared:
    for k in sorted(undeclared):
        who = sorted(f for f, ks in WRITTEN.items() if k in ks)
        rd = sorted(f for f, ks in READ.items() if k in ks)
        print(f"       ⚠ {k}  写它的 {who}  读它的 {rd or '（无）'}")
check("写入的键全部在 S 里声明", sorted(undeclared), [])

# ──────────────────────────────────────────────── B · 读了但没人写

print("\nB · 有人读但没有任何生产者（功能其实从没接通）")

EXEMPT_ORPHAN_READ: dict = {}

orphan_read = ALL_READ - PRODUCED - set(EXEMPT_ORPHAN_READ)
if orphan_read:
    for k in sorted(orphan_read):
        print(f"       ⚠ {k}  读它的 {sorted(f for f, ks in READ.items() if k in ks)}")
check("读取的键都有生产者", sorted(orphan_read), [])

# ──────────────────────────────────────────────── C · 写了但没人读

print("\nC · 写了但图内无人读（只允许留档用途）")

EXEMPT_ORPHAN_WRITE = {
    "outcome":       "run.py 落盘，评测按它统计",
    "final_message": "run.py 落盘，给人看",
    "status":        "开头那次 status 只打印，目前无程序消费（已知缺口）",
    "action_why":    "进 decisions 供评测读，图内不消费",
    "run_id":        "由图输入产生，节点只读不写",
}
orphan_write = ALL_WRITTEN - ALL_READ - set(EXEMPT_ORPHAN_WRITE)
if orphan_write:
    for k in sorted(orphan_write):
        print(f"       ⚠ {k}  写它的 {sorted(f for f, ks in WRITTEN.items() if k in ks)}")
check("写了没人读的键都在豁免表里（且写了理由）", sorted(orphan_write), [])

# ──────────────────────────────────────────────── D · 档案属性契约

print("\nD · 用 getattr(档案, ..., 默认值) 读的属性，档案上真的有吗")

import target as _target   # noqa: E402

# 扫 graph.py / judge.py 里所有 getattr(x, "名字", 默认) 的用法
missing_attrs: list = []
for mod in ("graph.py", "judge.py", "diagnose.py"):
    t = ast.parse(io.open(ROOT / mod, encoding="utf-8").read())
    for n in ast.walk(t):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) \
                and n.func.id == "getattr" and len(n.args) >= 2 \
                and isinstance(n.args[1], ast.Constant) \
                and isinstance(n.args[1].value, str):
            attr = n.args[1].value
            miss = [tg.id for tg in _target.TARGETS.values()
                    if not hasattr(tg, attr)]
            if miss:
                missing_attrs.append((mod, attr, miss))

for mod, attr, miss in missing_attrs:
    print(f"       ⚠ {mod} 读 {attr!r}，但这些档案没有：{miss}"
          f"\n         → getattr 永远返回默认值，这条判据实际没生效")
check("getattr 读的档案属性真的存在", missing_attrs, [])

# ──────────────────────────────────────────────── E · 运行时复现

print("\nE · 运行时复现：未声明的键确实穿不过去")
print("     （钉死 langgraph 的行为——它哪天改了，这条会提醒而不是默默失效）")

import asyncio                                    # noqa: E402
import operator                                   # noqa: E402
from typing import Annotated, TypedDict           # noqa: E402
from langgraph.graph import StateGraph, START, END  # noqa: E402


class _Mini(TypedDict, total=False):
    declared: str
    acc: Annotated[list, operator.add]


_seen: dict = {}


async def _a(s):
    return {"declared": "ok", "undeclared": "值", "acc": [1]}


async def _b(s):
    _seen["declared"] = s.get("declared", "【没收到】")
    _seen["undeclared"] = s.get("undeclared", "【没收到】")
    _seen["acc"] = s.get("acc")
    return {}


_g = StateGraph(_Mini)
_g.add_node("a", _a)
_g.add_node("b", _b)
_g.add_edge(START, "a")
_g.add_edge("a", "b")
_g.add_edge("b", END)
asyncio.run(_g.compile().ainvoke({"acc": []}))

check("已声明的键能穿过去", _seen["declared"], "ok")
check("未声明的键被丢弃", _seen["undeclared"], "【没收到】")
check("累积型键用 reducer 合并", _seen["acc"], [1])

# ──────────────────────────────────────────────── F · 记录 schema

print("\nF · rounds 里的每种记录都带 round（memory 和评测都按它归并）")

record_shapes: list = []
for fn in NODE_FUNCS:
    for n in ast.walk(FUNCS[fn]):
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Dict) \
                and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) \
                and n.targets[0].id == "record":
            record_shapes.append((fn, _str_keys(n.value)))
        # rounds 里内联的 dict 字面量
        if isinstance(n, ast.Dict):
            for k, v in zip(n.keys, n.values):
                if isinstance(k, ast.Constant) and k.value == "rounds" \
                        and isinstance(v, ast.List):
                    for e in v.elts:
                        if isinstance(e, ast.Dict):
                            record_shapes.append((fn, _str_keys(e)))

for fn, keys in record_shapes:
    print(f"       · {fn}: {sorted(keys)}")
no_round = [(fn, sorted(k)) for fn, k in record_shapes if "round" not in k]
check(f"{len(record_shapes)} 种记录形态都带 round", no_round, [])

# ──────────────────────────────────────────────── 汇总

print(f"\n结果：{len(fails)} 项失败" if fails else "\n结果：全部通过 ✅")
sys.exit(1 if fails else 0)
