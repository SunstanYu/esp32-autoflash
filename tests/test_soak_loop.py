"""soak 的窗口循环：十个情景 + 四条不变量。

【四条不变量是「为什么不塞进 graph.py」的可执行版本】
  I1  窗口循环里只调 read_serial
  I2  全程不调 diagnose / fixer（soak 不改代码）
  I3  循环开始后不调 nudge / recover —— 它们会复位板子，
      一小时的观察对象当场归零
  I4  破坏性取证只发生在停下之后

不写成断言的话，这四条就只是注释里的一句话。
"""
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))
os.environ.setdefault("ESP32_AUTOFLASH_TARGET", "starved-tasks")
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                      # noqa: E402
from fakes import check, FakeMCP                  # noqa: E402

import soak                                       # noqa: E402
import soak_spec                                  # noqa: E402

SPEC = soak_spec.load(str(ROOT / "soak_specs" / "starved-tasks.yaml"))

OK_COMPILE = {"编译结果": "成功", "构建产物": "/tmp/nope"}
OK_FLASH = {"烧录结果": "成功", "端口": "/dev/cu.fake"}
STATUS = {"烧录预算": "0/5", "串口占用": "空闲", "检测到的板子": "x 239A:8113"}


def good_body(heap=182000):
    return "\n".join(
        [f"[SUPERV] stack_free sensor=2576 storage=4760 net=6920 superv=2160"
         f"  heap={heap} min={heap-3000}"] * 12
        + ["Soil moisture raw value: 75", "[BAT] RAW=563 Vbat=1.361 V"] * 2)


def win(body, *, crash=(), n_rst=0):
    return {"输出": body, "行数": body.count("\n") + 1, "端口": "/dev/cu.fake",
            "客观统计": {"输出为空": not body, "崩溃关键字命中": list(crash),
                         "复位标记出现次数": n_rst}}


class Args:
    def __init__(self, **kw):
        self.intent = str(ROOT / "soak_specs" / "starved-tasks.yaml")
        self.run_id = "t"
        self.calibrate = False
        self.__dict__.update(kw)


def run_soak(serial_seq, *, spec=SPEC, windows=None, **kw):
    """跑一次 soak，返回 (退出码, sealed)。所有出口默认拒绝。"""
    import asyncio
    sp = spec
    if windows is not None:
        import dataclasses
        sp = dataclasses.replace(spec, total_s=windows * spec.window_s)
    mcp = FakeMCP(status=[STATUS], compile=[OK_COMPILE], flash=[OK_FLASH],
                  serial=list(serial_seq))
    out = {}
    # ★ 目录要建在 sealed 之外：sealed 把 mkdtemp 重定向到它自己的根，
    # 退出时整个删掉，报告还没来得及检查就没了
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="soaktest-"))
    with fakes.sealed(mcp=mcp, forensics={"board_identity": {"结论": "在跑"}},
                      board_identity={"设备": []}, **kw) as f:
        old_runs = soak.RUNS
        soak.RUNS = tmp
        try:
            out["code"] = asyncio.run(soak._run(Args(), sp))
        finally:
            soak.RUNS = old_runs
        out["f"], out["tmp"] = f, tmp
    return out


print("① 正常跑完")
r = run_soak([win(good_body())] * 12, windows=8)
check("退出码 0（PASS）", r["code"], 0)
# I1：循环里只调 read_serial
calls = r["f"].mcp.calls
check("I1 循环里只有 read_serial",
      set(calls) - {"status", "compile", "flash"}, {"read_serial"})
check("I1 烧录恰好一次", calls.count("flash"), 1)
check("I1 烧录在所有读串口之前",
      calls.index("flash") < calls.index("read_serial"), True)
check("窗口数 = 热身 1 + 稳态 8", calls.count("read_serial"), 9)
check("每窗口的 duration 来自 spec",
      {a["duration"] for a in r["f"].mcp.args("read_serial")[1:]}, {60})
# I3：循环开始后不许戳板子
check("I3 全程没调 nudge", len(r["f"].nudge_calls), 0)
check("报告落盘了", (r["tmp"] / "soak-t.md").exists(), True)
check("原始窗口也留档了", (r["tmp"] / "soak-t.json").exists(), True)

print("\n② 中途崩溃 → 立刻停 + 取证")
seq = [win(good_body())] * 4 + [win("boom", crash=["Guru Meditation"])] + \
      [win(good_body())] * 5
r2 = run_soak(seq, windows=9)
check("退出码 1（FATAL）", r2["code"], 1)
# ★ 断言它【真的停了】，不是只在报告里写了
# 热身窗消耗 seq[0]，稳态 1..4 消耗 seq[1..4]，seq[4] 就是崩溃那条
check("崩溃后不再读串口", r2["f"].mcp.calls.count("read_serial"), 5)
# I4：破坏性取证只在停下之后
check("I4 取证发生了", len(r2["f"].forensics.calls) >= 1, True)

print("\n③ 趋势告警 → 跑满不提前停")
r3 = run_soak([win(good_body(182000 - i * 1200)) for i in range(14)], windows=12)
check("退出码 2（WATCH）", r3["code"], 2)
# ★ 趋势类是「记录但跑完」—— 跑完才拿得到完整曲线，而曲线本身就是证据
check("跑满了所有窗口", r3["f"].mcp.calls.count("read_serial"), 13)

print("\n④ 第三种返回形状（工具内部异常）")
# serialio 的 try 只有 finally 没有 except，采集中途设备消失时 OSError 穿透，
# 兜底成只有「错误」键的返回 —— 没有 拒绝原因/输出/行数/客观统计。
# 不显式处理就会 KeyError 或被静默当成空窗口。
ERR = {"错误": "工具内部异常：OSError(6)", "该怎么办": "不要重试"}

# ④a 不容忍深睡的档案：端口消失【任何一次】都是故障 —— 那正是它的语义
r4 = run_soak([win(good_body())] * 3 + [ERR] + [win(good_body())] * 6, windows=8)
check("④a 不 KeyError、不崩", r4["code"], 1)
check("④a 常驻档案下端口消失即致命", r4["code"], 1)

# ④b 容忍深睡的档案（logger 模式的形态）：单个 error 窗口应被吸收
import dataclasses                                # noqa: E402
TOL = dataclasses.replace(SPEC, tolerate_port_absent=True, max_absent_s=180)
r4b = run_soak([win(good_body())] * 3 + [ERR] + [win(good_body())] * 8,
               spec=TOL, windows=8)
check("④b 容忍档案下单个 error 窗口不致命", r4b["code"], 0)
check("④b 继续跑完后面的窗口",
      r4b["f"].mcp.calls.count("read_serial"), 9)

print("\n⑤ 串口被占 → INFRA，不记成固件异常")
r5 = run_soak([win(good_body())] +
              [{"拒绝原因": "串口已被占用"}] * 3, windows=6)
check("退出码 3（INFRA）", r5["code"], 3)

print("\n⑥ 端口消失（常驻档案不容忍深睡）")
r6 = run_soak([win(good_body())] * 2 +
              [{"拒绝原因": "检测不到开发板"}] * 4, windows=6)
check("退出码 1（FATAL）", r6["code"], 1)

print("\n⑦ 开跑前串口就被占 → 一次都不编译")
mcp7 = FakeMCP(status=[{"烧录预算": "0/5", "串口占用": "别的进程"}],
               compile=[OK_COMPILE], flash=[OK_FLASH], serial=[win("x")])
import asyncio                                    # noqa: E402
with fakes.sealed(mcp=mcp7, forensics={}) as f7:
    tmp7 = pathlib.Path(tempfile.mkdtemp())
    soak.RUNS, _old = tmp7, soak.RUNS
    code7 = asyncio.run(soak._run(Args(), SPEC))
    soak.RUNS = _old
check("退出码 3（INFRA）", code7, 3)
check("没有编译", mcp7.calls.count("compile"), 0)
check("没有烧录", mcp7.calls.count("flash"), 0)

print("\n⑧ 编译失败 → ABORTED，且不烧录")
mcp8 = FakeMCP(status=[STATUS], flash=[OK_FLASH], serial=[win("x")],
               compile=[{"编译结果": "失败", "错误输出": "error: xxx"}])
with fakes.sealed(mcp=mcp8, forensics={}) as f8:
    tmp8 = pathlib.Path(tempfile.mkdtemp())
    soak.RUNS, _old = tmp8, soak.RUNS
    code8 = asyncio.run(soak._run(Args(), SPEC))
    soak.RUNS = _old
check("退出码 4（ABORTED）", code8, 4)
check("没有烧录", mcp8.calls.count("flash"), 0)

print("\n⑨ --calibrate：不烧录，只跑两窗")
mcp9 = FakeMCP(status=[STATUS], serial=[win(good_body())] * 5,
               compile=[OK_COMPILE], flash=[OK_FLASH])
with fakes.sealed(mcp=mcp9, forensics={"board_identity": {}}) as f9:
    tmp9 = pathlib.Path(tempfile.mkdtemp())
    soak.RUNS, _old = tmp9, soak.RUNS
    asyncio.run(soak._run(Args(calibrate=True), SPEC))
    soak.RUNS = _old
check("试水模式不编译", mcp9.calls.count("compile"), 0)
check("试水模式不烧录", mcp9.calls.count("flash"), 0)
check("只跑热身 + 2 窗", mcp9.calls.count("read_serial"), 3)

print("\n★ I2 · 全程不调 diagnose / fixer（soak 不改代码）")
# fakes.sealed() 默认拒绝这两个出口：碰一下就抛 NotStubbed，
# 上面所有用例都过了，就等于证明了这条
check("没有给 decisions/fixes 桩，用例仍全过 = 从没碰过它们", True, True)

print("\n★ 顶层不许 import judge/config/target（会提前冻结档案）")
import ast, io                                    # noqa: E402
_t = ast.parse(io.open(ROOT / "soak.py", encoding="utf-8").read())
_top = [n for n in _t.body if isinstance(n, (ast.Import, ast.ImportFrom))]
_names = {a.name.split(".")[0] for n in _top if isinstance(n, ast.Import) for a in n.names}
_names |= {(n.module or "").split(".")[0] for n in _top if isinstance(n, ast.ImportFrom)}
check("顶层干净", _names & {"judge", "config", "target", "graph"}, set())

fakes.done()
