"""从 ROM 启动横幅里解出复位原因和启动模式。

【为什么值得单独做一层】
ESP32 每次启动，ROM 都会打一行：

    rst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)

这一行里有两个平时被完全浪费掉的事实：

  · rst  —— 【上一次为什么复位】。上电 / 深睡唤醒 / 欠压 / 看门狗 /
             软件重启 / 主机通过 USB 复位，全在这一个码里。
  · boot —— 【这次进的是哪种启动模式】。正常从 flash 启动，
             还是停在下载模式等 esptool。

板型档案里早就有 `reset_marker=r"rst:0x[0-9a-fA-F]+"`，但 judge.py
只拿它数「有没有反复复位」（复位环检测），**从来没解码过那个码**。

这是本项目里成本最低的一次观察力提升：数据一直就在串口里，
不需要新增任何探针、不占串口、不打断被测对象。

【为什么这个区分很重要】
串口上看，下面这几种情况长得几乎一样 —— 都是「跑着跑着重启了」：

    固件 panic     → 代码问题，该自动修
    Task WDT 超时  → 代码卡住了，该自动修
    欠压 brown-out → 【供电问题】，改代码改不好
    深睡唤醒       → 固件自己要睡的，根本不是故障

前两种和后两种的处理方式完全相反。不解码就只能猜，
而猜错的代价是拿三轮修复去修一个不在代码里的问题。
"""
from __future__ import annotations

import re

# 码表来自 ESP-IDF 头文件，不是凭记忆写的：
#   .../esp_rom/esp32s3/include/esp32s3/rom/rtc.h  的 RESET_REASON 枚举
#
# 第三列是【指向哪一层】—— 这才是判定层真正要用的：
#   firmware = 代码的问题，可以自动修
#   env      = 环境/供电的问题，改代码没用
#   host     = 主机（esptool / 拨 DTR）自己复位的
#   normal   = 根本不是故障
#
# ★ host 必须和 env 分开。写第一版时我把 USB_*_CHIP_RESET 归进 env，
#   结果是【每一轮都会误报一次环境故障】——因为烧录完 esptool 复位板子，
#   走的就是这条码。一个每轮都喊的告警等于没有告警。
#   它只在「没人动过板子却出现了」的时候才有意义，而闭环自己知道
#   刚刚烧过录，所以这个判断留给调用方，解码层只如实标注来源。
_RESET = {
    1:  ("POWERON_RESET",          "上电复位", "normal"),
    3:  ("RTC_SW_SYS_RESET",       "软件重启数字核心（esp_restart）", "firmware"),
    5:  ("DEEPSLEEP_RESET",        "深睡唤醒 —— 固件自己要睡的，不是故障", "normal"),
    7:  ("TG0WDT_SYS_RESET",       "定时器组0 看门狗超时", "firmware"),
    8:  ("TG1WDT_SYS_RESET",       "定时器组1 看门狗超时", "firmware"),
    9:  ("RTCWDT_SYS_RESET",       "RTC 看门狗超时", "firmware"),
    10: ("INTRUSION_RESET",        "入侵检测复位", "env"),
    11: ("TG0WDT_CPU_RESET",       "定时器组0 看门狗复位 CPU（Task WDT 常走这条）", "firmware"),
    12: ("RTC_SW_CPU_RESET",       "软件复位 CPU", "firmware"),
    13: ("RTCWDT_CPU_RESET",       "RTC 看门狗复位 CPU", "firmware"),
    15: ("RTCWDT_BROWN_OUT_RESET", "★ 欠压 —— 供电电压不稳，改代码改不好", "env"),
    16: ("RTCWDT_RTC_RESET",       "RTC 看门狗复位数字核心与 RTC", "firmware"),
    17: ("TG1WDT_CPU_RESET",       "定时器组1 看门狗复位 CPU", "firmware"),
    18: ("SUPER_WDT_RESET",        "超级看门狗复位", "firmware"),
    19: ("GLITCH_RTC_RESET",       "★ 时钟毛刺 —— 硬件/供电问题", "env"),
    20: ("EFUSE_RESET",            "eFuse CRC 校验失败", "env"),
    21: ("USB_UART_CHIP_RESET",    "主机经 USB-UART 复位（esptool / 拨 DTR）", "host"),
    22: ("USB_JTAG_CHIP_RESET",    "主机经 USB-JTAG 复位（esptool / 拨 DTR）", "host"),
    23: ("POWER_GLITCH_RESET",     "★ 电源毛刺 —— 硬件/供电问题", "env"),
}

# 启动模式。ROM 通常会把名字打在括号里，所以优先用它打的；
# 这张表只在括号缺失时兜底。低 4 位是模式，高位是 strapping 采样值。
_BOOT_MODE = {
    0x0: ("DOWNLOAD(USB/UART0)", "★ 停在下载模式 —— 应用不会运行"),
    0x1: ("SPI_FLASH_BOOT",      "从 SPI flash 启动"),
    0x2: ("SPI_FLASH_BOOT",      "从 SPI flash 启动"),
    0x4: ("DOWNLOAD_BOOT",       "★ 下载模式"),
    0x7: ("DOWNLOAD_BOOT",       "★ 下载模式"),
    0x8: ("SPI_FAST_FLASH_BOOT", "正常：从 flash 快速启动"),
}

# ROM 打的是 `boot:0x0 (DOWNLOAD(USB/UART0))` —— 括号【套了一层】。
# 非贪婪 [^)]* 会在第一个 ) 截断成 "DOWNLOAD(USB/UART0"；
# 贪婪 (.*) 又会把同一行后面的 boot:... 整段吞掉。
# 所以显式写一个「允许一层嵌套」的平衡括号。
_PAREN = r"\((?:[^()]|\([^()]*\))*\)"
_RST_RE = re.compile(r"rst:0x([0-9a-fA-F]+)\s*(" + _PAREN + r")?", re.I)
_BOOT_RE = re.compile(r"boot:0x([0-9a-fA-F]+)\s*(" + _PAREN + r")?", re.I)


def _inner(p: str) -> str:
    """把捕获到的 "(NAME)" 剥成 "NAME"。没捕获到就空串。"""
    return p[1:-1] if p else ""


def all_resets(serial_text: str) -> list[dict]:
    """解出文本里【每一次】复位，不只是最后一次。

    ★ 为什么需要它（2026-09-20）
    `parse()` 只取最后一次 —— 对「这次启动是怎么来的」够用，但对
    「这个窗口里复位了几次、都是什么原因」不够。而复位环判定要的正是后者：

        rst:0x1  POWERON_RESET       → normal    上电，不算
        rst:0x5  DEEPSLEEP_RESET     → normal    深睡唤醒，不算
        rst:0xb  TG0WDT_CPU_RESET    → firmware  看门狗，算
        rst:0x16 USB_JTAG_CHIP_RESET → host      esptool 拨 DTR，不算

    logger 模式每次深睡唤醒都会产生一次 rst，只数次数必然误报；
    按【指向】分类之后才判得准。

    实测三次复位的文本里 parse() 只返回最后那个 0xb，前两次的原因丢了。
    """
    out: list[dict] = []
    for m in _RST_RE.finditer(serial_text or ""):
        code = int(m.group(1), 16)
        name, why, layer = _RESET.get(
            code, (f"UNKNOWN_0x{code:x}", "码表里没有这个值", "unknown"))
        out.append({"复位码": f"0x{code:x}",
                    "复位原因": _inner(m.group(2)) or name,
                    "复位含义": why, "指向": layer})
    return out


def parse(serial_text: str) -> dict:
    """返回本次串口窗口里能解出的启动信息。解不出来就返回空 dict —— 不猜。"""
    if not serial_text:
        return {}

    out: dict = {}
    rsts = _RST_RE.findall(serial_text)
    if rsts:
        out["复位次数"] = len(rsts)
        code = int(rsts[-1][0], 16)          # 取最后一次，那是当前这次启动
        name, why, layer = _RESET.get(
            code, (f"UNKNOWN_0x{code:x}", "码表里没有这个值", "unknown"))
        out.update({"复位码": f"0x{code:x}", "复位原因": _inner(rsts[-1][1]) or name,
                    "复位含义": why, "指向": layer})

    boots = _BOOT_RE.findall(serial_text)
    if boots:
        raw = int(boots[-1][0], 16)
        name, why = _BOOT_MODE.get(
            raw & 0xF, (f"UNKNOWN_0x{raw:x}", "码表里没有这个值"))
        out.update({"启动模式": _inner(boots[-1][1]) or name, "启动含义": why,
                    "strapping": f"0x{raw >> 4:x}",   # 高位是复位瞬间的引脚采样
                    "在下载模式": "DOWNLOAD" in (_inner(boots[-1][1]) or name).upper()})
    return out


def blames_environment(info: dict) -> str | None:
    """复位原因是否指向【环境而非代码】。是就返回人话，否则 None。

    只在有把握时开口。码表里没有的值返回 None —— 宁可不判，
    也不要给一个错误的理由（今天 agent 结论对但理由错，栽的就是这个）。
    """
    if info.get("指向") != "env":
        return None
    return (f"上次复位是 {info.get('复位原因')}（{info.get('复位码')}）："
            f"{info.get('复位含义')}。这不是固件代码的问题，自动修复改不好它。")


if __name__ == "__main__":
    cases = [
        ("正常启动", "ESP-ROM:esp32s3-20210327\nrst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)\n[MODE] ..."),
        ("欠压", "rst:0xf (RTCWDT_BROWN_OUT_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)"),
        ("Task WDT", "rst:0xb (TG0WDT_CPU_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)"),
        ("深睡唤醒", "rst:0x5 (DEEPSLEEP_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)"),
        ("停在下载模式", "rst:0x1 (POWERON),boot:0x0 (DOWNLOAD(USB/UART0))"),
        ("esptool 复位", "rst:0x16 (USB_JTAG_CHIP_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)"),
        ("什么都没有", "[MODE] GPIO12 HIGH -> display mode."),
    ]
    for name, txt in cases:
        info = parse(txt)
        blame = blames_environment(info)
        print(f"\n{name}:")
        if not info:
            print("   （横幅里没有 rst/boot，返回空——不猜）")
            continue
        print(f"   复位 {info.get('复位码','?')} {info.get('复位原因','?')} "
              f"→ 指向 {info.get('指向')}")
        print(f"   {info.get('复位含义','')}")
        if "启动模式" in info:
            print(f"   启动 {info['启动模式']} | strapping={info['strapping']} "
                  f"| 在下载模式={info['在下载模式']}")
        if blame:
            print(f"   ⚠ {blame}")
