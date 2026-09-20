"""判定逻辑单元测试 —— 不碰硬件，几秒跑完。

judge.py 是这个项目最核心的资产：它把 test_spec.md 的规则变成了确定性代码。
一旦它悄悄坏掉，整个评测的数字就没有意义了。所以它必须有测试。

    .venv/bin/python tests/test_judge.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import judge
from judge import Verdict

fails: list[str] = []


def check(name: str, got, want) -> None:
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got} want={want}"))
    if not ok:
        fails.append(name)


def serial(out: str, *, empty=False, crash=None, rst=0) -> dict:
    return {"输出": out, "行数": len(out.splitlines()),
            "客观统计": {"输出为空": empty, "崩溃关键字命中": crash or [],
                        "复位标记出现次数": rst}}


def stats_lines(n=8, avg=29.4, lo=29.4, hi=29.4, count=10) -> str:
    return "BOOT_OK\n" + "\n".join(
        f"STATS n={min(i, n)} avg={avg:.2f} min={lo:.2f} max={hi:.2f}"
        for i in range(1, count + 1))


print("① PASS 路径")
check("四条件全满足 → PASS",
      judge.judge_serial(serial(stats_lines()), 0).verdict, Verdict.PASS)

print("② 可自动修复")
check("串口全空 → AUTO_FIX",
      judge.judge_serial(serial("", empty=True), 0).verdict, Verdict.AUTO_FIX)
check("崩溃关键字 → AUTO_FIX",
      judge.judge_serial(serial("Guru Meditation\nBacktrace: 0x40",
                                crash=["Guru Meditation"]), 0).verdict, Verdict.AUTO_FIX)
check("缺 BOOT_OK → AUTO_FIX",
      judge.judge_serial(serial("STATS n=8 avg=29.4 min=29.4 max=29.4"), 0).verdict,
      Verdict.AUTO_FIX)
check("复位环 → AUTO_FIX",
      judge.judge_serial(serial("rst:0x1 BOOT_OK STATS n=1 avg=29.4 min=29.4 max=29.4 "
                                "rst:0x1 BOOT_OK", rst=2), 0).verdict, Verdict.AUTO_FIX)

print("③ 数值判定（test_spec 第④条）")
check("avg 超区间 → AUTO_FIX",
      judge.judge_serial(serial(stats_lines(avg=999, lo=999, hi=999)), 0).verdict,
      Verdict.AUTO_FIX)
check("统计不自洽(min>max) → AUTO_FIX",
      judge.judge_serial(serial(stats_lines(avg=50, lo=60, hi=70)), 0).verdict,
      Verdict.AUTO_FIX)
check("窗口填不满 → AUTO_FIX",
      judge.judge_serial(serial(stats_lines(n=1)), 0).verdict, Verdict.AUTO_FIX)
check("STATS 格式不符 → AUTO_FIX",
      judge.judge_serial(serial("BOOT_OK\nSTATS bad format")).verdict
      if False else judge.judge_serial(serial("BOOT_OK\nSTATS bad format"), 0).verdict,
      Verdict.AUTO_FIX)
# ★ 评测 r05 暴露的漏洞：越界读到垃圾，值在区间内但极差异常
check("极差过大(越界读) → AUTO_FIX",
      judge.judge_serial(serial(stats_lines(avg=30.4, lo=0.01, hi=30.4)), 0).verdict,
      Verdict.AUTO_FIX)

print("④ 归因模糊 → 交给诊断层（评测 r01 驱动的修正）")
# 恒 0 / NaN 曾经直接 ASK_HUMAN，但空指针写坏数据的现象一模一样，
# 判定层无法可靠归因，改为 AUTO_FIX 让诊断节点判断
j0 = judge.judge_serial(serial(stats_lines(avg=0, lo=0, hi=0)), 0)
check("读数恒 0 → AUTO_FIX（不再武断判硬件）", j0.verdict, Verdict.AUTO_FIX)
check("恒 0 的 fix_hint 提示可能非代码问题",
      "可能不是" in j0.fix_hint or "升级给人" in j0.fix_hint, True)
jn = judge.judge_serial(serial("BOOT_OK\nSTATS n=8 avg=nan min=nan max=nan"), 0)
check("NaN → AUTO_FIX", jn.verdict, Verdict.AUTO_FIX)

print("⑤ 必须问人")
check("读串口失败 → ASK_HUMAN",
      judge.judge_serial({"拒绝原因": "串口已被占用"}, 0).verdict, Verdict.ASK_HUMAN)
check("轮次上限 → ASK_HUMAN",
      judge.check_round_limit(judge.MAX_FIX_ROUNDS).verdict, Verdict.ASK_HUMAN)
check("未到上限 → None", judge.check_round_limit(0), None)

print("⑥ 编译与烧录判定")
check("编译成功 → AUTO_FIX(继续流程)",
      judge.judge_compile({"编译结果": "成功"}).verdict, Verdict.AUTO_FIX)
check("编译失败 → AUTO_FIX + fix_hint 带报错",
      "expected" in judge.judge_compile(
          {"编译结果": "失败", "错误输出": "error: expected ';'"}).fix_hint, True)
check("烧录成功 → AUTO_FIX",
      judge.judge_flash({"烧录结果": "成功"}).verdict, Verdict.AUTO_FIX)
check("烧录失败 → ASK_HUMAN",
      judge.judge_flash({"拒绝原因": "检测不到开发板"}).verdict, Verdict.ASK_HUMAN)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
# ★ 2026-09-20 实测回归：板子停在下载模式时，串口为空不能判成代码问题
print("\n空串口 · 先排除「应用没跑」：")
_rom = "/dev/cu.usbmodem101 | Espressif | USB JTAG_serial debug unit | 303A:1001"
_app = "/dev/cu.usbmodem101 | Adafruit | Feather ESP32-S3 | 239A:8113"
check("ROM VID + 档案说会换 → 认定应用没跑",
    bool(judge.board_never_ran(_rom, True)), True)
check("已换成应用 VID → 不认定",
    bool(judge.board_never_ran(_app, True)), False)
check("档案说本来就不换 VID → 不猜，返回 None",
    judge.board_never_ran(_rom, False), None)
_empty = {"输出": "", "客观统计": {"输出为空": True}, "行数": 0}
check("空串口 + 板子没跑 → ASK_HUMAN 而不是 AUTO_FIX",
    judge.judge_serial(_empty, 0, board_desc=_rom,
                       board_reenumerates=True).verdict.value, "ask_human")
check("空串口 + 板子跑起来了 → 仍走自动修复",
    judge.judge_serial(_empty, 0, board_desc=_app,
                       board_reenumerates=True).verdict.value, "auto_fix")
check("提示词里的文件名来自档案，不写死 sketch.ino",
    "sketch.ino" in judge.judge_serial(_empty, 0).fix_hint, True)

sys.exit(1 if fails else 0)
