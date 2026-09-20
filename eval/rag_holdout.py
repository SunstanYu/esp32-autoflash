"""RAG held-out 评测集 —— 检验 78%→94% 到底是不是过拟合。

【为什么必须有这个】
混合检索的权重（VEC 0.8 / KW 0.2）是在 `rag_corpus.py` 那 18 条上
扫出来的：我试了 0.0→1.0，挑了 Hit@1 最高的那个。

**在同一套题上调参、又在同一套题上报成绩，这是教科书级的过拟合。**
当时我在代码注释和 vault 里都标了这个风险，但标注不等于验证。

这套 15 条的主题**与调参集零重叠**：
    调参集：GPIO / I2C / SPI flash / LEDC / RMT / USB / PSRAM / 看门狗 /
            温度传感器 / 中断矩阵 / 32K 晶振 / TWAI / MCPWM / cache / brownout
    本集  ：UART 分频 / GDMA / AES / eFuse / ULP / 触摸 / SAR ADC / DAC /
            PCNT / SYSTIMER / I2S / LCD_CAM / 电源域 / 时钟毛刺检测 / RTC_CNTL

判据和调参集一致：命中块里必须出现该问题的事实串（寄存器名这类
唯一且不会同义改写的东西），不让模型当裁判。
"""
from __future__ import annotations

from eval.rag_corpus import RagCase

CASES = [
    RagCase("uart-baud", "UART clock divider and baud rate configuration register",
            ("UART_CLKDIV",), "串口波特率对不上时查分频"),
    RagCase("gdma", "GDMA channel configuration for peripheral DMA transfers",
            ("GDMA", "DMA_"), "外设搬数据不占 CPU"),
    RagCase("aes-accel", "AES hardware accelerator block mode registers",
            ("AES_",), "固件加密 / 安全通信"),
    RagCase("efuse", "eFuse programming and read protection bits",
            ("EFUSE", "eFuse"), "★ flash 加密与 secure boot 的基础"),
    RagCase("ulp", "ULP coprocessor program memory and wake-up from deep sleep",
            ("ULP", "RTC_CNTL"), "★ 低功耗项目：主核睡着时让 ULP 采样"),
    RagCase("touch-sensor", "Touch sensor channel threshold configuration",
            ("Touch Sensor", "TOUCH_PAD", "touch_pad"), "电容触摸按键"),
    RagCase("sar-adc", "SAR ADC attenuation and sampling configuration",
            ("SAR ADC", "ADC1", "APB_SARADC"), "★ 本项目的土壤湿度与电池电压都走 ADC"),
    RagCase("dac", "DAC output channel configuration",
            ("DAC_", "RTC_IO_PDAC"), "模拟输出"),
    RagCase("pcnt", "Pulse counter unit configuration and threshold events",
            ("PCNT",), "转速 / 流量计数"),
    RagCase("systimer", "System timer alarm configuration",
            ("SYSTIMER",), "高精度定时"),
    RagCase("i2s", "I2S peripheral clock and data format configuration",
            ("I2S",), "音频采集"),
    RagCase("lcd-cam", "LCD_CAM peripheral for parallel camera and display interfaces",
            ("LCD_CAM",), "并行摄像头 / RGB 屏"),
    RagCase("power-domain", "Power domain control during light and deep sleep",
            ("power domain", "PD_EN", "RTC_CNTL"), "★ 低功耗：哪些域能断电"),
    RagCase("clock-glitch", "Clock glitch detection and reset",
            ("Clock Glitch", "GLITCH"), "供电不稳导致时钟异常"),
    RagCase("rtc-cntl", "RTC controller sleep and wake source registers",
            ("RTC_CNTL",), "★ 唤醒源配置的寄存器层"),
]
