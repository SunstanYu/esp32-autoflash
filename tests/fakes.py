"""测试用的共享桩层。**不是测试**（文件名不带 test_ 前缀，runner 不会 glob 到）。

【为什么要有它 —— 问题不是「桩打得不够」】
2026-09-20 审计 tests/test_graph_e2e.py 发现，它宣称「不要板子、不要鉴权、秒级」，
实际上：

  · review 没打桩且【默认开启】（两个环境变量都不设时 review.enabled() 返回 True）
    → 四个 PASS 用例各起一次【真模型会话】
  · forensics 没打桩 → n_wait_human 真枚举 USB，实测跑一次泄漏 6 个临时目录，
    机器上已累积 119 个
  · ESP32_AUTOFLASH_INTERACTIVE 没设 → _interactive() 走 sys.stdin.isatty()，
    在终端手跑会在 select.select(..., 600) 【真卡最多 10 分钟】
  · judge.MAX_FIX_ROUNDS 被改了【从不还原】

这些不是「忘了写某一行」，是**没有任何机制告诉你漏了哪个**。
所以核心不是提供桩，是【先把所有出口焊死，再按需开门】：
未注入的出口一调用就抛 NotStubbed，红得快、红得明确。

【三层】
  L1 seam   —— graph 实际用到的 14 个出口，逐个点名，默认拒绝
  L2 backstop —— 防将来新增代码路径绕过 L1：subprocess / 串口枚举 /
                 SDK 客户端 / mkdtemp 全部计数 + 拒绝
  L3 env     —— 冻结环境变量与 judge/graph 的预算常量，退出时还原
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import pathlib
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))


# ─────────────────────────────────────────────── 断言（与现有风格一致）

fails: list[str] = []


def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name +
          ("" if ok else f"\n       得到 {got!r}\n       期望 {want!r}"))
    if not ok:
        fails.append(name)


chk = check          # test_memory / test_bootinfo 那几个文件用的名字


# ── 环境不具备时的跳过 ──────────────────────────────────────────
#
# 【为什么需要这个】有几个测试依赖【本机资产】，在干净的 CI runner 上
# 不可能存在，但在本机必须跑：
#     docs_cache/chunks.json   44MB 嵌入缓存，从 ESP32 PDF 生成
#     addr2line                xtensa 工具链的一部分，随 arduino-cli 装
#     隔壁仓库的固件源码         Starved_Power_Data_Logger
#
# 【判据】缺的是【环境】还是【代码】。缺环境 → 跳过并说清缺什么；
# 缺代码 → 照常红。两者混为一谈，CI 就只能在「永远红」和
# 「删掉测试」之间二选一。
#
# 【为什么用 ⏭ 不用 ✅】run_all.py 的断言计数器是 re.compile(r"[✅❌]")，
# 跳过行不该被算成「通过了一条」—— 绿色必须说实话。
SKIP_EXIT = 77       # run_all.py 认这个退出码为「跳过」，不是失败


def skip_file(reason: str):
    """整个文件都依赖这项资产：打印原因并以 SKIP_EXIT 退出。"""
    print(f"⏭ 跳过：{reason}")
    sys.exit(SKIP_EXIT)


def skipped(name: str, reason: str):
    """只有这一条依赖：文件照常跑完，这条记为跳过，不计入断言数。"""
    print(f"  ⏭ {name}  跳过：{reason}")


def section(title):
    print(f"\n{title}")


def done():
    print(f"\n结果：{len(fails)} 项失败" if fails else "\n结果：全部通过 ✅")
    sys.exit(1 if fails else 0)


# ─────────────────────────────────────────────── 拒绝桩

class NotStubbed(AssertionError):
    """未注入的出口被调用了。"""


def _deny(what: str):
    def _f(*a, **k):
        raise NotStubbed(
            f"{what} —— 这个用例没给桩。\n"
            f"        如果本意就是要真跑，请把用例写成 tests/live_*.py。")
    return _f


def _adeny(what: str):
    async def _f(*a, **k):
        raise NotStubbed(
            f"{what} —— 这个用例没给桩（async）。\n"
            f"        如果本意就是要真跑，请把用例写成 tests/live_*.py。")
    return _f


# ─────────────────────────────────────────────── 假 MCP

class FakeMCP:
    """脚本化的 embedded-mcp。每个方法给一个返回值序列，用完重复最后一个。

    记录调用顺序与参数 —— 「传给 flash 的 reason 长度 ≥10」这类契约
    只有记录了参数才验得了。
    """

    def __init__(self, *, status=None, compile=None, flash=None, serial=None):
        self._q = {"status": list(status or []), "compile": list(compile or []),
                   "flash": list(flash or []), "read_serial": list(serial or [])}
        self.calls: list[str] = []
        self.kwargs: dict = {k: [] for k in self._q}

    def _next(self, name, **kw):
        self.calls.append(name)
        self.kwargs[name].append(kw)
        q = self._q[name]
        if not q:
            raise NotStubbed(f"FakeMCP.{name} 没有预置返回值")
        return q.pop(0) if len(q) > 1 else q[0]

    def args(self, name):
        return self.kwargs[name]

    async def status(self):
        r = self._next("status")
        if isinstance(r, Exception):
            raise r
        return r

    async def compile(self):
        r = self._next("compile")
        if isinstance(r, Exception):
            raise r
        return r

    async def flash(self, reason):
        r = self._next("flash", reason=reason)
        if isinstance(r, Exception):
            raise r
        return r

    async def read_serial(self, duration=10):
        r = self._next("read_serial", duration=duration)
        if isinstance(r, Exception):
            raise r
        return r


# ─────────────────────────────────────────────── 假模型

class FakeModel:
    """替掉 diagnose.decide / fixer.fix，并【捕获全部 kwargs】。

    捕获参数是关键：像「verdict_details 有没有真的传到 decide」这种 bug，
    只断言返回值是看不出来的 —— 必须看传进去的是什么。
    """

    def __init__(self, decisions=None, fixes=None):
        self._d = list(decisions or [])
        self._f = list(fixes or [])
        self.decide_kwargs: list[dict] = []
        self.fix_kwargs: list[dict] = []

    async def decide(self, **kw):
        self.decide_kwargs.append(kw)
        if not self._d:
            raise NotStubbed("FakeModel.decide 没有预置决策")
        d = self._d.pop(0) if len(self._d) > 1 else self._d[0]
        if isinstance(d, Exception):
            raise d
        return d

    async def fix(self, hint, memory_block="", log=print):
        self.fix_kwargs.append({"hint": hint, "memory_block": memory_block})
        if not self._f:
            raise NotStubbed("FakeModel.fix 没有预置修复结果")
        f = self._f.pop(0) if len(self._f) > 1 else self._f[0]
        if isinstance(f, Exception):
            raise f
        return f


class FakeForensics:
    """替掉 forensics.run，并记录申请了什么、拿到什么端口。"""

    def __init__(self, results=None):
        self._r = dict(results or {})
        self.calls: list[dict] = []

    def run(self, names, *, port=None, build_bin=None, log=print):
        self.calls.append({"names": list(names), "port": port,
                           "build_bin": build_bin})
        return {n: self._r.get(n, {"结论": f"（桩）{n}"}) for n in names}


class LogSink:
    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, *a, **k):
        self.lines.append(" ".join(str(x) for x in a))

    def text(self):
        return "\n".join(self.lines)


# ─────────────────────────────────────────────── seal

class Sealed:
    def __init__(self, mcp, model, forensics, log, tmproot, escapes):
        self.mcp, self.model, self.forensics = mcp, model, forensics
        self.log, self._tmproot, self._escapes = log, tmproot, escapes

    # -- 跑法 --------------------------------------------------------

    def run_node(self, fn, state):
        """跑单个节点函数。用 asyncio.run，不复用事件循环。"""
        return asyncio.run(fn(state))

    def run_graph(self, initial=None, recursion_limit=60):
        import graph
        st = {"fix_round": 0, "rounds": [], "decisions": [], "run_id": "t"}
        st.update(initial or {})
        return asyncio.run(graph.build().ainvoke(
            st, config={"recursion_limit": recursion_limit}))

    # -- 事后审计 ----------------------------------------------------

    def escapes(self) -> list[str]:
        """L2 层被碰过的出口。抓的是「L1 桩打了，但另有小路」。"""
        return sorted(k for k, v in self._escapes.items() if v["n"])

    def leaked_tmp(self) -> list[str]:
        return sorted(p.name for p in pathlib.Path(self._tmproot).iterdir()) \
            if os.path.isdir(self._tmproot) else []


@contextlib.contextmanager
def sealed(*, mcp=None, decisions=None, fixes=None, forensics=None,
           board_identity=None, docs=None, review=None, review_enabled=False,
           interactive=False, ask_human=None, ask_question=None, find_elf=None,
           nudge=True, target="selftest",
           max_rounds=None, max_decisions=None, max_flash_retry=None,
           max_human_retry=None):
    """把所有出口焊死，按需开门。必须在 import graph 之后用。"""
    os.environ["ESP32_AUTOFLASH_INTERACTIVE"] = "0"
    os.environ["ESP32_AUTOFLASH_REVIEW"] = "0"
    os.environ.setdefault("ESP32_AUTOFLASH_TARGET", target)

    import backtrace
    import diagnose
    import docs_rag
    import fixer
    import forensics as fmod
    import graph
    import judge
    import recover_board
    import review as rmod

    saved: list = []

    def patch(obj, name, value):
        saved.append((obj, name, getattr(obj, name, _MISSING)))
        setattr(obj, name, value)

    # ---- L3 预算常量 ----
    for mod, attr, val in ((judge, "MAX_FIX_ROUNDS", max_rounds),
                           (judge, "MAX_DECISIONS", max_decisions),
                           (judge, "MAX_FLASH_RETRY", max_flash_retry),
                           (graph, "MAX_HUMAN_RETRY", max_human_retry)):
        saved.append((mod, attr, getattr(mod, attr)))
        if val is not None:
            setattr(mod, attr, val)

    # ---- L1 seam ----
    log = LogSink()
    patch(graph, "_log", log)

    fake_mcp = mcp if isinstance(mcp, FakeMCP) else (mcp or _DeniedMCP())
    graph.bind(fake_mcp)

    # ★ 2026-09-21 补的 seam。
    #
    # graph.bind() 只管 graph._mcp 那条路。soak.py 是【独立入口】，
    # 它自己 `from mcp_tools import EmbeddedMCP` 建连接 ——
    # 于是第一版 soak 的循环测试【真的起了 server、真的连了板子、
    # 真的跑了 9 分钟】，而且因为它「通过」了，差点就这么留下来。
    #
    # 这正是 fakes.py 存在的理由（忘了打桩就跑真东西），
    # 只不过它从一个新入口溜了过去。新增入口 = 新增 seam。
    import mcp_tools as _mt

    class _FakeConn:
        def __init__(self, inner):
            self._inner = inner

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *exc):
            return False

    patch(_mt, "EmbeddedMCP", lambda *a, **k: _FakeConn(fake_mcp))

    model = FakeModel(decisions, fixes)
    patch(diagnose, "decide",
          model.decide if decisions is not None else _adeny("diagnose.decide"))
    patch(fixer, "fix",
          model.fix if fixes is not None else _adeny("fixer.fix"))
    patch(diagnose, "_board_now", lambda: '{"设备": [], "结论": "（桩）"}')

    ff = FakeForensics(forensics) if forensics is not None else None
    patch(fmod, "run", ff.run if ff else _deny("forensics.run"))
    patch(fmod, "board_identity",
          (lambda: board_identity) if board_identity is not None
          else _deny("forensics.board_identity"))

    # nudge 要计数：「首次烧录不该戳板子、重试才戳」这条契约
    # 只有数调用次数才验得了（不是看 L2 的 escapes —— nudge 是 L1 出口）
    _nudge_calls: list = []

    def _fake_nudge(*a, **k):
        _nudge_calls.append({"args": a, "kwargs": k})
        return True
    patch(recover_board, "nudge",
          _fake_nudge if nudge else _deny("recover_board.nudge"))

    # ask_human 收到的 todo 要能被看到 —— 「破坏性取证后待办追加 RESET 提示」
    # 这条，追加发生在 n_wait_human 的局部变量上，只能从这里观察
    _ask_seen: list = []

    def _wrap_ask(fn):
        def _f(todo):
            _ask_seen.append(dict(todo))
            return fn(todo)
        return _f
    # docs_rag.lookup 是 async —— 桩成同步的话节点里的 await 会炸
    _docs_calls: list = []

    async def _fake_lookup(q, context=""):
        _docs_calls.append({"q": q, "context": context})
        if isinstance(docs, Exception):
            raise docs
        return docs
    patch(docs_rag, "lookup",
          _fake_lookup if docs is not None else _adeny("docs_rag.lookup"))
    patch(rmod, "enabled", lambda: review_enabled)
    patch(rmod, "review",
          (_areturn(review)) if review is not None else _adeny("review.review"))
    patch(graph, "_interactive", lambda: interactive)
    patch(graph, "_ask_human",
          _wrap_ask(ask_human) if ask_human is not None
          else _deny("graph._ask_human（会真的 select.select 等 10 分钟）"))
    # ★ 提问形态走的是【另一个函数】。不单独打桩的话，L1 只覆盖了 _ask_human，
    # 提问那条路会真的 select.select 等 10 分钟 ——
    # 这正是「新增入口 = 新增 seam」那条（soak.py 上踩过一次）。
    patch(graph, "_ask_question",
          _wrap_ask(ask_question) if ask_question is not None
          else _deny("graph._ask_question（会真的 select.select 等 10 分钟）"))
    patch(backtrace, "find_elf", find_elf or (lambda *a, **k: None))

    # ---- L2 backstop ----
    #
    # L1 是按【今天的代码】列的。明天某个节点新调了 subprocess，L1 拦不住。
    # 所以再压一层：把会碰外部世界的底层设施全部换成「计数 + 拒绝」。
    # 它抓的是「L1 桩打了，但另有小路」。
    escapes: dict = {}
    tmproot = tempfile.mkdtemp(prefix="sealed-")     # 这一次是真的，在打桩之前

    def counted(label, inner):
        escapes[label] = {"n": 0}

        def _f(*a, **k):
            escapes[label]["n"] += 1
            return inner(*a, **k)
        return _f

    # forensics / recover_board 里的 subprocess 是模块级 import 进来的，
    # 所以要在【它们各自的命名空间】里换，换全局的 subprocess 没用。
    for m in (fmod, recover_board):
        if hasattr(m, "subprocess"):
            patch(m, "subprocess", _DeniedSubprocess(escapes, m.__name__))

    # mkdtemp 重定向到测试自建的根下，退出时整个删掉 ——
    # 顺手把 forensics 泄漏临时目录这件事从「没人发现」变成「可断言」。
    _real_mkdtemp = tempfile.mkdtemp
    patch(tempfile, "mkdtemp",
          counted("tempfile.mkdtemp",
                  lambda *a, **k: _real_mkdtemp(dir=tmproot)))

    # ClaudeSDKClient 在 diagnose/fixer/review 里都是 from ... import 进来的，
    # 三个命名空间各换一次。
    for m in (diagnose, fixer, rmod):
        if hasattr(m, "ClaudeSDKClient"):
            patch(m, "ClaudeSDKClient",
                  counted(f"{m.__name__}.ClaudeSDKClient",
                          _deny(f"{m.__name__} 起了真 SDK 会话")))

    # 串口枚举
    try:
        from serial.tools import list_ports as _lp
        patch(_lp, "comports",
              counted("serial.list_ports.comports", _deny("真的枚举了串口")))
    except Exception:
        pass

    try:
        sealed_obj = Sealed(fake_mcp, model, ff, log, tmproot, escapes)
        sealed_obj.docs_calls = _docs_calls
        sealed_obj.nudge_calls = _nudge_calls
        sealed_obj.ask_seen = _ask_seen
        yield sealed_obj
    finally:
        for obj, name, old in reversed(saved):
            if old is _MISSING:
                delattr(obj, name)
            else:
                setattr(obj, name, old)
        shutil.rmtree(tmproot, ignore_errors=True)


class _MISSING:
    pass


def _areturn(val):
    async def _f(*a, **k):
        if isinstance(val, Exception):
            raise val
        return val
    return _f


class _DeniedMCP:
    def __getattr__(self, name):
        return _adeny(f"graph._mcp.{name}")


class _DeniedSubprocess:
    def __init__(self, escapes, who):
        self._e, self._who = escapes, who
        escapes.setdefault(f"{who}.subprocess", {"n": 0})

    def __getattr__(self, name):
        self._e[f"{self._who}.subprocess"]["n"] += 1
        return _deny(f"{self._who} 调了 subprocess.{name}")
