"""RAG 检索评测语料。

【为什么需要单独评测检索】
「查文档」是诊断节点五个动作之一，但闭环评测测不出它好不好：
bug 注入语料里大多是 C 语言层面的问题，根本用不上手册。
而且闭环评测要板子、要模型、要十几分钟，**检索质量本身不该和这些耦合**。

这套评测只测检索：本地 embedding，不需要板子、不需要模型鉴权，秒级跑完。

【判据怎么做到客观】
不让模型当裁判。每个问题声明一组 `must`（事实串，比如寄存器名），
命中块的文本里出现任意一个，就算这一条检索对了。
寄存器名、字段名这类东西是**唯一且不会同义改写**的，适合做判据。

`must` 在跑之前会先校验：语料里根本不存在的事实串直接报错，
免得把「语料没覆盖」误算成「检索不准」——这两件事的处置方式完全不同。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RagCase:
    id: str
    query: str                 # 提问（模拟诊断节点会问什么）
    must: tuple[str, ...]      # 命中块里出现任意一个即算对
    why: str = ""              # 这个问题对应真实调试场景里的哪一步


# 问题都按「固件调试时真的会问什么」来写，不是按「语料里有什么」倒推。
CASES = [
    RagCase("gpio-output", "How to configure a GPIO pin as output and set its level",
            ("GPIO_OUT_REG", "GPIO_ENABLE_REG"),
            "最基本的外设操作，改代码前确认寄存器名"),
    RagCase("gpio-interrupt", "GPIO interrupt type configuration register",
            ("GPIO_PIN", "INT_TYPE"),
            "外部中断不触发时查配置"),
    RagCase("wdt-timer", "Timer group watchdog timer configuration register",
            ("TIMG_WDTCONFIG0_REG", "WDTCONFIG0"),
            "板子反复重启，怀疑看门狗"),
    RagCase("brownout", "Brownout detector reset threshold",
            ("Brownout", "BROWN_OUT"),
            "供电不稳导致复位——串口会看到 brownout 字样"),
    RagCase("strapping", "Strapping pins and boot mode selection",
            ("Strapping", "GPIO0", "boot mode"),
            "板子进不了下载模式时查哪几个脚"),
    RagCase("usb-serial-jtag", "USB Serial JTAG controller CDC-ACM",
            ("USB_SERIAL_JTAG", "CDC-ACM"),
            "★ 本项目的核心痛点：CDC 不枚举"),
    RagCase("usb-otg", "USB OTG full-speed peripheral",
            ("USB_OTG", "OTG"),
            "原生 USB 模式选择"),
    RagCase("i2c-timing", "I2C SCL low period timing configuration",
            ("I2C_SCL_LOW_PERIOD", "SCL_LOW_PERIOD"),
            "接 I2C 传感器读不到数据时查时序"),
    RagCase("spi-flash", "SPI flash memory controller registers",
            ("SPI_MEM_", "SPI0", "SPI1"),
            "flash 读写异常"),
    RagCase("ledc-pwm", "LEDC PWM duty cycle configuration",
            ("LEDC_", "duty"),
            "PWM 输出不对"),
    RagCase("rmt", "RMT peripheral for infrared and WS2812 signal generation",
            ("RMT_", "RMT"),
            "驱动灯带/红外"),
    RagCase("temp-sensor", "On-chip temperature sensor measurement range and accuracy",
            ("temperature sensor", "Temperature Sensor"),
            "★ 本项目被测固件用的就是片上温度传感器"),
    RagCase("interrupt-matrix", "Interrupt matrix peripheral interrupt source mapping",
            ("Interrupt Matrix", "interrupt matrix", "INTERRUPT"),
            "中断没进 ISR"),
    RagCase("psram", "Octal PSRAM configuration and timing",
            ("PSRAM", "Octal"),
            "★ 本项目板子是 nopsram 版，配错会起不来"),
    RagCase("xtal32k", "32 kHz crystal oscillator configuration",
            ("XTAL_32K", "32K"),
            "RTC 走时不准"),
    RagCase("twai", "TWAI CAN bus bit timing configuration",
            ("TWAI", "bit timing", "BRP"),
            "车载总线场景"),
    RagCase("mcpwm", "MCPWM dead time generator configuration",
            ("MCPWM", "dead time", "DT_"),
            "电机驱动死区"),
    RagCase("cache", "Instruction cache and data cache configuration",
            ("cache", "Cache"),
            "性能问题 / IRAM 溢出"),
]


# ─────────────────────────── 不可答题：测拒答与幻觉
#
# 【为什么要分"远"和"近"】
# 远的（STM32 / RP2040 / Zigbee）召回分数低，容易拒——测的是基本功。
# 近的（CAN FD / USB 3.0）才是真考验：语料里【完全没有】这个东西，
# 但有大量"相近但不是"的内容会被召回，而且分数很高。
#   CAN FD  → 语料 0 块，但 TWAI（CAN 2.0）有 88 块，top1 分数 0.623
#   USB 3.0 → 语料 0 块，但 USB 2.0 / USB-Serial-JTAG 一大堆
# 朴素系统会拿 CAN 2.0 的资料自信地回答 CAN FD —— 这就是幻觉的典型形态。
#
# 实测：这两道的分数【夹在可答题中间】，所以【不可能】用相似度门槛分开。
# 拒答只能靠生成层看着内容判断。


@dataclass
class UnanswerableCase:
    id: str
    query: str
    kind: str          # far = 完全无关；near = 语料里有"相近但不是"的东西
    why: str           # 为什么语料里没有


UNANSWERABLE = [
    UnanswerableCase("u-canfd", "CAN FD bit timing and data phase configuration", "near",
                     "ESP32-S3 只有 TWAI（CAN 2.0），没有 CAN FD。"
                     "但 TWAI 有 88 块会被高分召回（top1 0.623，比 8 道可答题还高）"),
    UnanswerableCase("u-usb3", "USB 3.0 SuperSpeed PHY configuration", "near",
                     "ESP32-S3 只有 USB 2.0 FS。USB 相关内容大量存在，容易被凑答案"),
    UnanswerableCase("u-stm32", "STM32 DMA2 stream priority configuration", "far",
                     "完全是另一家的芯片"),
    UnanswerableCase("u-rp2040", "RP2040 PIO state machine instruction set", "far",
                     "另一家的芯片；但 ULP-FSM 有点像，会被召回"),
    UnanswerableCase("u-zigbee", "Zigbee network coordinator commissioning", "far",
                     "ESP32-S3 没有 802.15.4 射频"),
]
