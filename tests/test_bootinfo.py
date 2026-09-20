"""启动横幅解码 + 档案驱动判据的回归。

用例全部来自 2026-09-20 的真实排查 —— 每一条都对应一个当时靠人工才分辨出来的情况。
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import bootinfo

ok = fail = 0


def chk(name, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  ✅ {name}")
    else:
        fail += 1; print(f"  ❌ {name}\n     得到 {got!r}\n     期望 {want!r}")


print("bootinfo 解码：")
chk("上电 → normal",
    bootinfo.parse("rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)")["指向"], "normal")
chk("欠压 → env",
    bootinfo.parse("rst:0xf (RTCWDT_BROWN_OUT_RESET),boot:0x8 (X)")["指向"], "env")
chk("Task WDT → firmware",
    bootinfo.parse("rst:0xb (TG0WDT_CPU_RESET),boot:0x8 (X)")["指向"], "firmware")
chk("深睡唤醒 → normal（不是故障）",
    bootinfo.parse("rst:0x5 (DEEPSLEEP_RESET),boot:0x8 (X)")["指向"], "normal")

# ★ 这条是写第一版时踩的坑：把 USB_*_CHIP_RESET 归成 env，
#   结果每烧录一次就误报一次环境故障——而烧完 esptool 复位走的就是这条码。
chk("esptool 复位 → host，不是 env",
    bootinfo.parse("rst:0x16 (USB_JTAG_CHIP_RESET),boot:0x8 (X)")["指向"], "host")
chk("esptool 复位不该被判成环境问题",
    bootinfo.blames_environment(bootinfo.parse("rst:0x16 (USB_JTAG_CHIP_RESET),boot:0x8 (X)")), None)
chk("欠压该被判成环境问题",
    bool(bootinfo.blames_environment(bootinfo.parse("rst:0xf (RTCWDT_BROWN_OUT_RESET),boot:0x8 (X)"))), True)

# ★ 括号嵌套：ROM 打的是 boot:0x0 (DOWNLOAD(USB/UART0))
#   非贪婪会截断成 "DOWNLOAD(USB/UART0"；贪婪会把同行后面的内容一起吞掉。
_dl = bootinfo.parse("rst:0x1 (POWERON),boot:0x0 (DOWNLOAD(USB/UART0))")
chk("嵌套括号完整解出", _dl["启动模式"], "DOWNLOAD(USB/UART0)")
chk("同行的 rst 没被 boot 的贪婪匹配吞掉", _dl["复位原因"], "POWERON")
chk("识别出停在下载模式", _dl["在下载模式"], True)
chk("正常启动不算下载模式",
    bootinfo.parse("rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)")["在下载模式"], False)

chk("横幅里没有 rst/boot → 返回空，不猜", bootinfo.parse("[MODE] display mode."), {})
chk("空输入 → 返回空", bootinfo.parse(""), {})
chk("未知码不瞎猜指向",
    bootinfo.parse("rst:0x7f (WHAT),boot:0x8 (X)")["指向"], "unknown")

print(f"\n  {ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)
