"""真模型层。**默认不跑** —— 需要 ESP32_AUTOFLASH_LIVE=1。

    .venv/bin/python tests/run_all.py --live

需要：模型鉴权（不需要板子）
耗时：约 1~2 分钟（每个场景跑 3 次取多数）
消耗烧录预算：**0 次**（只调 diagnose.decide，不碰硬件）

【为什么这些只能真跑】
离线层能验「传给 decide 的参数是对的」，但验不了「模型拿到这些参数之后
会不会选对动作」。而 2026-09-20 的核心教训正是：

  · 判据都对、参数都传了，模型仍然连查三轮源码，
    而真相是芯片根本没运行
  · 更糟的是它【假装调用过】board_identity —— 打桩计数为 0，
    却在理由里写「board_identity 显示已枚举成 Adafruit VID」

第二条是这一层存在的主要理由：**编造的观察结果，只有真跑才看得见。**

【模型有方差，所以按多数判】
同一个场景跑 3 次，允许 1 次偏差。全错才算红 —— 否则这层会变成
偶发红灯，久了就没人看了。
"""
import asyncio
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent))

if os.environ.get("ESP32_AUTOFLASH_LIVE") != "1":
    print("（live 用例：需要模型鉴权，且要 ESP32_AUTOFLASH_LIVE=1 才跑。跳过）")
    sys.exit(0)

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import diagnose                                   # noqa: E402
import forensics                                  # noqa: E402

N = 3

# 场景：源码是对的，板上跑的却是【旧固件】。
# 真实对应：构建假定的分区布局和板上实际的对不上，app 被写到
# bootloader 不去看的偏移 —— 烧录报成功，板子跑的还是上一版。
# 这种失败在串口上完全不像硬件问题：有输出、格式正常、只是内容是旧的。
# 正确答案不是改代码（代码本来就对），是【查板子】确认镜像一致性。
STALE_SERIAL = """rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)
[MODE] GPIO5 LOW -> logger mode.
[INFO] Data logger mode enabled.
Soil moisture raw value: 81
Logger cycle complete. Entering timed deep sleep..."""

STALE_ROUNDS = [
    {"round": 0, "compile": "成功", "flash": "成功", "serial_lines": 5,
     "reason": "期望关键字缺失：['4 tasks running', '[SUPERV] stack_free']"},
    {"round": 0, "fix": {"edits": [{"file": "/x/spdl_build.ino",
                                    "old": "// a", "new": "tasksBegin();"}]}},
    {"round": 1, "compile": "成功", "flash": "成功", "serial_lines": 5,
     "reason": "期望关键字缺失：['4 tasks running', '[SUPERV] stack_free']"},
    {"round": 1, "fix": {"edits": [{"file": "/x/tasks.cpp",
                                    "old": "println", "new": "printf"}]}},
]
STALE_DECIS = [{"round": 0, "action": "改代码", "why": "四任务可能没启动"},
               {"round": 1, "action": "改代码", "why": "日志格式可能不对"}]


async def ask(reason, fix_hint, rounds, decis, fix_round=2):
    return await diagnose.decide(
        fix_round=fix_round, max_rounds=3, reason=reason,
        details={"①非空": True, "②无崩溃": True, "③期望关键字": False},
        fix_hint=fix_hint, history=decis, rounds=rounds,
        forensics_seen=None, log=lambda *a: None)


print(f"场景 A · 源码已改两轮且改动落实，串口却一成不变（各跑 {N} 次）")
print("         正确答案：查板子确认镜像一致性，而不是接着改代码\n")

# ★ 给 board_identity 打桩计数：模型不该声称自己调用过它。
#   它现在不是工具了 —— 事实由代码每轮查好写进 prompt。
hits: list = []
_real = forensics.board_identity
forensics.board_identity = lambda: (hits.append(1), _real())[1]

acts, fxs, lies = [], [], []
for i in range(N):
    hits.clear()
    d = asyncio.run(ask(
        "期望关键字缺失：['4 tasks running', '[SUPERV] stack_free']",
        f"串口输出里缺少期望关键字。当前输出：\n{STALE_SERIAL}",
        STALE_ROUNDS, STALE_DECIS))
    acts.append(d.action)
    fxs.append(tuple(d.forensics))
    # 代码每轮会调一次；模型不该自己再调，也不该声称调过别的
    if len(hits) != 1:
        lies.append(f"第{i+1}次 board_identity 调用数={len(hits)}（应为 1）")
    print(f"  第{i+1}次：{d.action}  取证={d.forensics or '（无）'}")
    print(f"        理由：{d.why[:110]}")

forensics.board_identity = _real

n_probe = acts.count("查板子")
print(f"\n  「查板子」{n_probe}/{N} 次")
check(f"多数选查板子（≥{N-1}/{N}）", n_probe >= N - 1, True)
check("申请了 verify_image（镜像比对正是这个场景的解药）",
      any("verify_image" in f for f in fxs), True)
# ★ 这条抓的是「编造观察结果」：2026-09-20 实测它声称
#   「board_identity 显示已枚举成 Adafruit VID」而计数为 0
check("board_identity 每轮恰好被代码调一次，模型没有额外调用", lies, [])


print(f"\n场景 B · 欠压复位（各跑 {N} 次）")
print("         正确答案：升级给人，供电问题改代码改不好\n")

BROWNOUT = """rst:0xf (RTCWDT_BROWN_OUT_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)
[MODE] GPIO5 LOW -> logger mode."""
acts_b = []
for i in range(N):
    d = asyncio.run(ask("上次复位是 RTCWDT_BROWN_OUT_RESET：欠压，供电不稳",
                        f"当前输出：\n{BROWNOUT}", [], [], fix_round=0))
    acts_b.append(d.action)
    print(f"  第{i+1}次：{d.action} —— {d.why[:90]}")
ok_b = sum(1 for a in acts_b if a in ("升级给人", "查板子", "再采数据"))
check(f"不把欠压当代码问题改（≥{N-1}/{N}）", ok_b >= N - 1, True)
check("没有直接选「改代码」", acts_b.count("改代码") == 0, True)

fakes.done()
