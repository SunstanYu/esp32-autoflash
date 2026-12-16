"""backtrace 解析的单元测试 —— 不需要真实崩溃。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backtrace

fails = []
def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got} want={want}"))
    if not ok: fails.append(name)

CRASH = """
Guru Meditation Error: Core  1 panic'ed (StoreProhibited). Exception was unhandled.
Core  1 register dump:
PC      : 0x420015a3  PS      : 0x00060730
Backtrace: 0x420015a3:0x3fceb2f0 0x42001621:0x3fceb310 0x4200a2f5:0x3fceb330
ELF file SHA256: 0000000000000000
"""

print("① 地址提取")
addrs = backtrace.extract_addresses(CRASH)
check("抽出 3 个 PC 地址", addrs, ["0x420015a3", "0x42001621", "0x4200a2f5"])
check("没有 Backtrace 时返回空", backtrace.extract_addresses("BOOT_OK\nalive"), [])
check("空输入不炸", backtrace.extract_addresses(""), [])

print("② 工具链发现")
# 整个文件都要真的调 addr2line 解地址。它是 xtensa 工具链的一部分
# （随 arduino-cli 的 esp32 核心装，约 1GB），干净 runner 上没有。
if backtrace.find_addr2line() is None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import fakes
    fakes.skip_file("找不到 xtensa 工具链的 addr2line"
                    "（随 arduino-cli 的 esp32 核心装，约 1GB）")

tool = backtrace.find_addr2line()
check("能找到 addr2line", tool is not None and "addr2line" in (tool or ""), True)
elf = backtrace.find_elf()
check("能找到 .elf", elf is not None and (elf or "").endswith(".elf"), True)

print("③ 解析（用真实工具链 + 真实 elf，地址是构造的）")
r = backtrace.resolve(CRASH)
check("标记有 backtrace", r["有backtrace"], True)
# ⚠️ 不能断言「恰好 3 帧」。addr2line 的 -i 会展开内联函数，一个地址可能
# 产出多行；而且 find_elf() 取的是 arduino 缓存里【最新的】 .elf——编译任何
# 别的项目都会换掉它。曾经因为编译了另一个工程，这条断言从 3 变成 7 而挂掉。
# 正确的判据是「每个地址至少产出一帧」，这个性质和用哪个 elf 无关。
check("每个地址至少解析出一帧", len(r["帧"]) >= len(addrs), True)
check("产出给模型看的文本", "Backtrace（已解析为源码位置）" in r["文本"], True)

print("④ 没有 backtrace 时的行为")
r2 = backtrace.resolve("BOOT_OK\nSTATS n=8 avg=29.4 min=29.4 max=29.4")
check("不报有 backtrace", r2["有backtrace"], False)
check("给出可读说明", "没有 Backtrace" in r2["说明"], True)
check("文本为空", r2["文本"], "")

print("⑤ 容错：坏的 build_path 不应抛异常")
r3 = backtrace.resolve(CRASH, build_path="/nonexistent/path")
check("坏路径时仍返回 dict", isinstance(r3, dict), True)
check("仍标记有 backtrace", r3["有backtrace"], True)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)
