"""coredump 取证的单元测试 —— 不需要板子，用构造的 esp-coredump 输出。

这一层守的是：**串口拿不到 backtrace 时，判定层能不能改从 flash 取证**。
硬件在环评测证明 ESP32-S3 原生 USB 上真实 backtrace 数为 0，
所以这条替代路径不是锦上添花，是唯一可行的路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import coredump
import judge

fails = []
def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


RAW = """Crashed task handle: 0x3fcebd10, name: 'loopTask', GDB name: 'process 1070284560'
Guru Meditation Error: Core 1 panic'ed (StoreProhibited). Exception was unhandled.
#0  0x42001234 in stats (avg=0x0) at sketch.ino:47
#1  0x42001621 in loop () at sketch.ino:72
==================== THREADS INFO =========================
"""

print("① 摘要器：把长输出压成诊断层能用的几行")
s = coredump.summarize(RAW)
check("认出崩溃任务", "loopTask" in s, True)
check("认出崩溃原因", "StoreProhibited" in s, True)
check("带出源码行号", "sketch.ino:47" in s, True)
check("摘要显著短于原文", len(s) < len(RAW), True)
check("空输入不炸", isinstance(coredump.summarize(""), str), True)

print("② 没有现场时要明确说「没有」，不能当成失败")
for msg in ("No core dump partition found", "Core dump image not found"):
    hit = any(m.lower() in msg.lower() for m in coredump._NO_DUMP)
    check(f"识别为「无现场」：{msg[:28]}", hit, True)

print("③ 参数缺失时返回 dict 而不是抛异常（取证失败不该让判定崩掉）")
r1 = coredump.read("/dev/null", "/nonexistent.elf")
check("坏 elf 路径返回 dict", isinstance(r1, dict), True)
check("并标记无现场", r1["有现场"], False)
check("给出可读说明", "elf" in r1["说明"].lower(), True)

print("④ judge_serial 向后兼容：不传 coredump 参数照常工作")
j = judge.judge_serial({"行数": 3, "输出": "Guru Meditation Error: Core 1 panic'ed"}, 0)
check("仍判为可自动修复", j.verdict, judge.Verdict.AUTO_FIX)
check("不传参时不产生 coredump 字段", "coredump" in j.details, False)

print("⑤ 工具发现")
check("available() 返回 bool", isinstance(coredump.available(), bool), True)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)
