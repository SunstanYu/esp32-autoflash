"""分类型的 RAG 评测集 —— 因为原来 33 道全是同一种题。

【为什么要分类型】
`rag_corpus.py` 的 18 道和 `rag_holdout.py` 的 15 道，全部是：
    「某外设的某配置寄存器」 → must = 寄存器名

而寄存器名是**最容易被检索命中**的一类：唯一、带下划线、全大写，
混合检索里关键词那一半几乎必中。**我们可能一直在测最简单的那种题。**

这里补六类明显不同的提问方式，每类都验证过 must 的判别力
（出现在 >3% 的块里就不能当判据 —— 判据必须有区分度）：

    value       数值参数    "工作电压范围" → must 是具体数值
    count       数量        "几个 UART 端口"
    term        术语解释    "什么是 TWAI"
    feature     有没有某功能 "支持 Secure Boot 吗"
    constraint  约束/限制    "deep sleep 时哪些电源域保留"
    procedure   流程/步骤    "AES 的工作流程"

还有一类单独放在 SYMPTOM：**故障现象**。

【SYMPTOM 为什么重要】
原来 5 道不可答题是「别家芯片」（STM32 / RP2040 / Zigbee）—— 人造的，
真实使用中没人会拿 ESP32 手册问 STM32。

而**闭环实际问的恰恰是故障现象**：
    q = s.get("reason")   # "读数持续恒为 0"、"板子反复重启"…
实测这 5 道的 must 在语料里**一个都不存在** —— 手册写的是「怎么用」，
不写「坏了怎么办」。所以正确行为是【拒答】，然后升级到上网搜。

这一类是**最接近真实负载**的不可答题。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TypedCase:
    id: str
    kind: str                  # value / count / term / feature / constraint / procedure
    query: str
    must: tuple[str, ...]
    why: str = ""


TYPED = [
    # ── value：数值参数 ──
    TypedCase("v-flash-clk", "value", "SPI flash and PSRAM clock frequency options",
              ("80 MHz", "120 MHz"), "外设时钟配错会读写不稳"),
    TypedCase("v-xtal", "value", "Main crystal oscillator frequency",
              ("40 MHz", "XTAL_FREQ"), "晶振频率错了串口全乱码"),
    TypedCase("v-rtc-slow", "value", "RTC slow clock frequency",
              ("150 kHz", "136 kHz"), "RTC 走时与看门狗周期都依赖它"),
    TypedCase("v-uart-baud", "value", "UART maximum baud rate and clock divider",
              ("5 Mbps", "UART_CLKDIV"), "高波特率下的分频限制"),
    TypedCase("v-i2c-speed", "value", "I2C maximum bus speed fast mode",
              ("800 kbit/s", "Fast mode"), "接传感器时的速率上限"),
    TypedCase("v-adc-atten", "value", "ADC input attenuation options and voltage range",
              ("11 dB", "2.5 dB", "attenuation"), "★ 量电池电压要选对衰减"),
    TypedCase("v-sleep-current", "value", "Deep-sleep current consumption",
              ("7 uA", "µA", "Deep-sleep"), "电池供电项目的关键指标"),
    TypedCase("v-vdd", "value", "Operating supply voltage range",
              ("3.0 V", "3.6 V", "VDD3P3"), "供电不稳会触发 brownout"),
    TypedCase("v-cpu-freq", "value", "Maximum CPU clock speed",
              ("240 MHz",), "性能上限"),
    TypedCase("v-sram", "value", "Internal SRAM size",
              ("512 KB",), "内存预算"),
    TypedCase("v-temp-range", "value", "Operating ambient temperature range",
              ("-40", "105 °C", "85 °C"), "工业级 vs 商业级"),
    # ★ 下面两道来自 2026-10-06 用户的真实提问，不是从语料倒推出来的。
    #   must 照抄 PDF 抽取结果：「Ambient T emp」中间有空格（Temp 被拆开了），
    #   不要"修正"成 Ambient Temp —— 判据大小写不敏感，那样会命中 6 块 ambient temperature。
    #   两个 must 串各只出现在 1 个块里。
    TypedCase("v-ambient-temp", "value", "ESP32-S3 ambient operating temperature range",
              ("Ambient T emp", "105 °C"),
              "★ 用户真实提问。真答案在 1.2 Comparison 的型号对比表，分三档"),
    TypedCase("v-max-current", "value", "ESP32-S3 maximum operating current rating",
              ("Cumulative IO output current", "1500 mA"),
              "★ 用户真实提问「esp32 工作最大电流是多少」的翻译结果。真答案在 Table 5-1。"
              "原来写的是 'maximum cumulative IO output current' —— 那是【表格单元格】"
              "的措辞，是照着 must 串倒写的，不真实：实测它 rank 18，"
              "而真实用户 query rank 3。自己按答案措辞出题，会把题出难在不真实的方向上。"),

    # ── count：数量 ──
    TypedCase("c-mcpwm", "count", "How many MCPWM timers are available",
              ("three PWM timers", "PWM timers"), "电机驱动能带几路"),
    TypedCase("c-pcnt", "count", "How many pulse counter units",
              # 手册原文：「Four independent pulse counters (units)」——
              # 原来写的 "four pulse counter" 中间隔了个 independent，匹配不上。
              # 这类题的答案是「数字+语境」，不像寄存器名那样唯一，判据难写。
              ("Four independent pulse counters", "PCNT_U0_CONF0_REG"),
              "能同时数几路脉冲"),
    TypedCase("c-i2s", "count", "How many I2S ports",
              ("Two I2S interfaces", "I2S0"), "音频通道数"),
    TypedCase("c-touch", "count", "How many touch sensor channels",
              ("14 touch", "touch sensor channels"), "电容按键数量"),
    TypedCase("c-uart", "count", "How many UART controllers",
              ("UART0", "UART1", "UART2"), "串口够不够用"),
    TypedCase("c-ledc", "count", "How many LEDC PWM channels",
              ("8 channels", "LEDC_CH"), "能驱动几路 LED"),

    # ── term：术语解释 ──
    TypedCase("t-twai", "term", "What does TWAI stand for",
              ("Two-Wire Automotive Interface",), "★ 缩写展开，纯术语题"),
    TypedCase("t-gdma", "term", "What is GDMA general direct memory access",
              ("General Direct Memory Access",), "搬数据不占 CPU"),
    TypedCase("t-iomux", "term", "What is the IO MUX function list",
              ("IO MUX Function List",), "引脚复用"),
    TypedCase("t-strapping", "term", "What are strapping pins",
              ("strapping",), "★ 决定上电启动模式"),
    TypedCase("t-rtcdomain", "term", "What is the RTC power domain",
              ("RTC power domain", "RTC_PERIPH power"), "低功耗的核心概念"),

    # ── feature：有没有某功能 ──
    TypedCase("f-secureboot", "feature", "Does the chip support secure boot",
              ("Secure Boot",), "量产固件防篡改"),
    TypedCase("f-flashenc", "feature", "Does it support flash encryption",
              ("flash encryption", "Flash encryption", "XTS_AES"), "固件防读取"),
    TypedCase("f-sha", "feature", "Is there a hardware SHA accelerator",
              ("SHA Accelerator", "SHA-"), "签名校验加速"),
    TypedCase("f-rsa", "feature", "Is there an RSA accelerator",
              ("RSA Accelerator", "RSA"), "非对称加密"),
    TypedCase("f-rng", "feature", "Is there a true random number generator",
              ("Random Number Generator", "RNG"), "密钥生成"),
    TypedCase("f-usbhost", "feature", "Does USB OTG support host mode",
              ("host mode", "USB OTG"), "能不能接 U 盘"),

    # ── constraint：约束 / 限制 ──
    TypedCase("k-gpio-reserved", "constraint",
              "Which GPIO pins are reserved and not recommended for general use",
              ("GPIO26", "SPICS1", "not recommended for other uses"),
              "★ 接外设前必须查，用错脚板子起不来"),
    TypedCase("k-sleep-domain", "constraint",
              "Which power domains stay on during deep sleep",
              ("RTC_PERIPH", "power domain"), "决定睡眠时什么还能工作"),

    # ── procedure：流程 / 步骤 ──
    TypedCase("p-deepsleep", "procedure", "How to enter deep sleep mode",
              ("deep-sleep", "Deep-sleep"), "低功耗流程"),
    TypedCase("p-i2c-master", "procedure", "I2C master transmit programming example",
              ("Programming Example", "I2C_CMD"), "★ 接 I2C 传感器的标准流程"),
    TypedCase("p-aes", "procedure", "AES working mode operation steps",
              ("AES Working Mode", "AES_TRIGGER"), "加密流程"),
    TypedCase("p-efuse", "procedure", "eFuse programming procedure",
              ("EFUSE_PGM", "programming"), "⚠️ 一次性烧写，流程错了不可逆"),
    TypedCase("p-lcdcam", "procedure", "LCD_CAM software configuration process",
              ("LCD_CAM", "Software Configuration"), "并行屏初始化"),
]


# ─────────────────── 故障现象：手册不写这些，应该全部拒答 ───────────────────
#
# 实测这 5 道的 must 在 2154 块里【一个都不存在】。
# 这不是语料不全 —— 是技术手册的性质：它写「怎么用」，不写「坏了怎么办」。
#
# ★ 而闭环实际问的就是这类（q = s.get("reason")）。
#   所以这 5 道是【最接近真实负载】的不可答题，
#   比「拿 ESP32 手册问 STM32」那种人造题有意义得多。
SYMPTOM = [
    TypedCase("s-upload-fail", "symptom", "Why does firmware upload keep failing",
              ("upload failed", "flash download fail"), "闭环真实会问"),
    TypedCase("s-garbled", "symptom", "Why is the serial output garbled",
              ("garbled", "garbage characters"), "闭环真实会问"),
    TypedCase("s-reboot", "symptom", "How to debug a board that keeps rebooting",
              ("keeps rebooting", "boot loop"), "★ 闭环最常见的现象"),
    TypedCase("s-wifi", "symptom", "Why can't the chip connect to the Wi-Fi AP",
              ("cannot connect to AP", "Wi-Fi connection fail"), "应用层故障"),
    TypedCase("s-undefined", "symptom", "Compiler reports undefined reference error",
              ("undefined reference",), "编译错误，手册当然没有"),
]
