"""档案驱动判据的回归：fail_markers 与通用数值判据。

串口样本是 2026-09-20 四任务上板实测的真实输出，不是编的。
"""
import os, sys, pathlib
os.environ["ESP32_AUTOFLASH_TARGET"] = "starved-tasks"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import judge

ok = fail = 0


def chk(name, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  ✅ {name}")
    else:
        fail += 1; print(f"  ❌ {name}\n     得到 {got!r}\n     期望 {want!r}")


REAL = ("rst:0x16 (USB_JTAG_CHIP_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)\n"
        "[TASK] 4 tasks running (sensor/storage/net/supervisor)\n"
        "[SUPERV] stack_free sensor=1500 storage=4996 net=6892 superv=1224"
        "  heap=183124 min=179264")


def v(out):
    return judge.judge_serial(
        {"输出": out, "客观统计": {}, "行数": out.count("\n") + 1}, 0).verdict.value


print("档案驱动判据（starved-tasks）：")
chk("实测的好输出 → PASS", v(REAL), "pass")

# ★ 核心回归：这一行今天在串口里刷了一整屏，而四条判据一条都没碰到它，
#   代码判 PASS、闭环成功结束、模型根本没被叫醒。
#   它当时只写在档案的 notes 里 —— 自由文本，没人读。
chk("出现 task stalled → 不再悄悄 PASS",
    v(REAL + "\n[SUPERV] ⚠ sensor task stalled (75s silent)"), "auto_fix")

# ★ 通用数值判据。上一版 judge 写死了 avg/min/max（占位固件的 schema），
#   换到本档案直接 KeyError —— 声明的判据从来没被执行过。
chk("sensor 栈低于下限 → 抓到", v(REAL.replace("sensor=1500", "sensor=300")), "auto_fix")
chk("堆低于下限 → 抓到", v(REAL.replace("heap=183124", "heap=20000")), "auto_fix")
chk("栈刚好到下限 → 不误报", v(REAL.replace("sensor=1500", "sensor=512")), "pass")

# 启动横幅的分层，优先于崩溃关键字
chk("欠压复位 → 问人，不当代码问题修",
    v("rst:0xf (RTCWDT_BROWN_OUT_RESET),boot:0x8 (X)\n" + REAL.split("\n", 1)[1]),
    "ask_human")
chk("停在下载模式 → 问人",
    v("rst:0x1 (POWERON),boot:0x0 (DOWNLOAD(USB/UART0))\nwaiting"), "ask_human")
chk("esptool 复位属正常（每轮烧完都会出现），不影响 PASS", v(REAL), "pass")

# ★ 深睡复位的忽略规则跟着档案走（starved-tasks 是常驻模式，不该睡）
print("\n复位环 · 深睡按档案判：")
_SLEEP = ("rst:0x5 (DEEPSLEEP_RESET),boot:0x8 (X)\nx\n"
          "rst:0x5 (DEEPSLEEP_RESET),boot:0x8 (X)\ny")
_r = judge.judge_serial(
    {"输出": _SLEEP, "客观统计": {"复位标记出现次数": 2}, "行数": 3}, 0)
chk("starved-tasks（常驻）下深睡复位 → 判复位环", "复位环" in _r.reason, True)
chk("该档案没声明会深睡", judge.SLEEPS_BY_DESIGN, False)

print(f"\n  {ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)


