"""soak 的 live 层。**默认不跑** —— 需要 ESP32_AUTOFLASH_LIVE=1。

    .venv/bin/python tests/run_all.py --live

需要：一块插着、正在跑固件的 ESP32-S3
耗时：约 3 分钟
消耗烧录预算：**0 次**（只读串口，不编译不烧录）

【只放「只有现实能回答」的问题】
离线层能验判据逻辑；这里验的是那些【假设】：

  L1 开关端口会不会复位板子 —— **这条决定整个 soak 成不成立**。
     如果每个窗口都复位，「一小时的累积变化」这个观察对象根本不存在，
     整份报告作废。所以它是第一条。
  L2 窗口间隙实际有多大 —— 它直接进报告的覆盖率公式
  L3 4000 字符什么时候开始截断 —— 决定 window_s 该取多少
  L4 意图文件里声明的 periodic 在真实输出下到底命中不命中
"""
import os
import pathlib
import sys
import time

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

if os.environ.get("ESP32_AUTOFLASH_LIVE") != "1":
    print("（live 用例：需要插着板子，且要 ESP32_AUTOFLASH_LIVE=1 才跑。跳过）")
    sys.exit(0)

os.environ.setdefault("ESP32_AUTOFLASH_TARGET", "starved-tasks")

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import soak_spec                                  # noqa: E402

SPEC = soak_spec.load(str(ROOT / "soak_specs" / "starved-tasks.yaml"))


def main() -> None:
    import asyncio
    import soak_judge as sj
    from mcp_tools import EmbeddedMCP

    async def go():
        wins = []
        async with EmbeddedMCP() as mcp:
            st = await mcp.status()
            print(f"  板子：{st.get('检测到的板子')}")
            if st.get("串口占用") not in (None, "", "空闲"):
                print(f"  ⚠ 串口被占着（{st.get('串口占用')}），跳过")
                return None
            prev_end = None
            gaps = []
            for i, secs in enumerate((8, 8, 8, 60), 1):
                t0 = time.monotonic()
                if prev_end is not None:
                    gaps.append(t0 - prev_end)
                r = await mcp.read_serial(duration=secs)
                t1 = time.monotonic()
                prev_end = t1
                w = sj.observe(r, idx=i, phase="steady",
                               requested_s=secs, wall_s=t1 - t0)
                wins.append(w)
                print(f"  窗口{i}: {secs:3d}s → {w.shape}"
                      + (f"  {w.lines:3d} 行 / {len(w.body):5d}B"
                         f"  复位×{w.n_reset}"
                         f"{'  【已截断】' if w.truncated else ''}"
                         if w.shape == "ok" else f"  {w.note[:50]}"))
            return wins, gaps

    out = asyncio.run(go())
    if out is None:
        fakes.done()
        return
    wins, gaps = out
    ok = [w for w in wins if w.shape == "ok"]

    print("\n★ L1 · 开关端口会不会复位板子")
    print("   （这条决定整个 soak 成不成立：如果每窗口都复位，")
    print("     「一小时的累积变化」这个观察对象根本不存在）")
    check("全部窗口都读到了", len(ok), len(wins))
    check("每个窗口的复位标记都是 0", [w.n_reset for w in ok],
          [0] * len(ok))
    check("端口全程没变", len({w.port for w in ok if w.port}) <= 1, True)

    print("\nL2 · 窗口间隙")
    if gaps:
        print(f"   实测 {['%.2fs' % g for g in gaps]}")
        check("间隙小于 20s（覆盖率公式要用它）", max(gaps) < 20, True)

    print("\nL3 · 4000 字符的截断线")
    big = [w for w in ok if w.requested_s >= 60]
    if big:
        b = big[-1]
        rate = len(b.body) / b.requested_s
        print(f"   60s 窗口正文 {len(b.body)} B → 约 {rate*60:.0f} B/min")
        print(f"   → 120s 窗口约 {rate*120:.0f} B（服务端上限 4000）")
        check("当前 window_s 下不会截断", b.truncated, False)
        check("离 4000 上限有余量（否则该缩短 window_s）",
              len(b.body) < 3000, True)

    print("\nL4 · 意图文件声明的 periodic 在真实输出下命中吗")
    print("   （声明了却匹配不上 = 这条判据永远不会触发）")
    for p in SPEC.periodic:
        hits = sum(p.hits(w.body) for w in big) if big else 0
        expect = int(60 / p.period_s) if big else 0
        print(f"   {p.name:14s} 60s 窗口内命中 {hits} 次（按周期 {p.period_s:g}s 该有约 {expect} 次）")
        check(f"「{p.name}」在真实输出里命中得到", hits > 0, True)

    fakes.done()


main()
