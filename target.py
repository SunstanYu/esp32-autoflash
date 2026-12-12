"""被测工程档案 —— 把「这个闭环在测什么」从代码里抽出来。

【为什么需要这一层】
judge.py 里散着一堆只对占位固件成立的常量：`EXPECT_KEYWORDS=("BOOT_OK","STATS")`、
`AVG_RANGE=(0,85)`、`WINDOW_TARGET=8`、`SPREAD_MAX=15`。
它们混在判定逻辑里，意味着这个闭环**只能测自带的那个 sketch**。

而 B8 要问的正是：**这套工具对别的项目管不管用？**
一个只在自己的玩具固件上有效的调试工具，价值要打很大折扣。

所以把「判据」和「判定逻辑」分开：
  · 判定逻辑（顺序、短路、归因边界）—— 代码，所有项目共用
  · 判据（期望关键字、数值区间、输出格式）—— 数据，每个工程一份

切换方式：
    ESP32_AUTOFLASH_TARGET=starved-logger .venv/bin/python run.py
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Target:
    """一个被测工程的全部「项目特有」信息。"""
    id: str
    display_name: str
    sketch_dir: str                       # arduino-cli 能编的目录
    board: str
    expect_keywords: tuple[str, ...]      # 串口里必须出现的关键字
    stats_re: re.Pattern | None = None    # 数值判定用；None = 跳过数值检查
    numeric_checks: dict = field(default_factory=dict)
    boot_window_s: float = 3.0

    # ★ 判据词汇表的两处补齐（2026-09-20）
    #
    # 以前只有 expect_keywords（必须出现），没有「不许出现」，
    # 于是我把「串口里出现 task stalled 即判失败」写进了 notes ——
    # 而 notes 是自由文本，judge.py 和 graph.py 一次都没读过它。
    # 想到了、写下来了、写在了一个不会被执行的地方。
    fail_markers: tuple[str, ...] = ()

    # 台面事实：这块板【实际】接了什么、明知没接什么。
    #
    # 为什么需要它：同一行 `[DHT11] Failed to read`，
    # 在台面板上是预期之内，在田里的节点上是严重故障。
    # 区分这两者的信息【不在日志里】，日志里一个字都没有。
    # 不声明的话，无论是代码还是模型，都只能猜。
    hardware_present: tuple[str, ...] = ()
    expected_absent: tuple[str, ...] = ()
    allow_root: str = ""                  # 授予 embedded-mcp 的目录边界；空 = 用 PROJECT_ROOT

    # ★ 2026-09-20 补。graph.py 一直用 getattr(target, "reenumerates_after_flash", True)
    # 读它，但【三个档案都没有这个属性】—— getattr 永远返回默认 True。
    # 也就是说「档案说这块板本来就不换 VID，那就别拿 VID 判，返回 None 不猜」
    # 那道保险【根本没接上】。对这块原生 USB 的板子结论碰巧是对的，
    # 但换一块外挂 USB 转串口芯片的板子就会给出错误的理由。
    #
    # 含义：烧录后应用接管 USB、重新枚举成厂商 VID。
    # 原生 USB（ESP32-S3 TinyUSB）为 True；外挂 CP2102 那类为 False —— 那种板子
    # VID 恒定，这个信号不存在，判定层必须放弃用它归因。
    reenumerates_after_flash: bool = True

    # ★ 这个固件【按设计】会深睡吗？
    #
    # 复位环判定要用它。ESP32 每次深睡唤醒都会产生一次 rst，
    # 所以对 logger 那类固件，重复的 DEEPSLEEP_RESET 是正常节律；
    # 而对常驻固件，【出现深睡本身就是故障】—— 2026-09-20 的 A5 bug
    # （悬空 ADC 让节点误判没电、进无唤醒源深睡）正是这个形态。
    #
    # 注意不能笼统地把「正常类」复位都排除：上电复位重复出现说明
    # 板子在反复掉电，那是故障不是正常。
    sleeps_by_design: bool = False

    # ★ 「怎么读这个工程的串口输出」—— 给模型的阅读提示。
    #
    # 2026-09-20 的通用词汇扫描（TS4）抓到：diagnose 的 PROMPT 里写着
    # 「STATS n=<N> 的 N 是滑动窗口已填充数」，而这是【占位固件】的语义。
    # 换成别的被测工程之后，每一个诊断节点都会被告知一条
    # 和它的串口毫无关系的读数规则 —— 这是「写死占位固件」的第八处。
    #
    # 判据放 expect_keywords / numeric_checks / fail_markers；
    # 【怎么读】放这里。两者都跟着档案走。
    reading_notes: str = ""

    # 源工程根目录。sketch_dir 对 PlatformIO 工程是 sync_pio_project()
    # 生成的【派生物】（/tmp/spdl_build/...），重跑就没；而 README、
    # soak.yaml 这类意图文件跟着源码走，要用这个路径找。
    # 空 = 回落到 sketch_dir（Arduino 布局下两者本来就是一个）。
    source_root: str = ""

    # ★ 承载【意图】的文档，相对 source_root。会被同步进构建目录，
    # 于是诊断和修复节点都读得到。
    #
    # 为什么不是把 source_root 整个加进 add_dirs：那样 fixer 就有权改
    # 真实仓库了，而它的改动下次 sync 就会被覆盖 —— 一个改了等于没改
    # 的权限，比没有权限更糟。复制进构建目录则两边都读得到、都改不坏。
    #
    # 判据回答「验收标准是什么」，这些文档回答「它本来想做什么」。
    # 两者冲突时以判据为准，但【冲突本身要报出来】——
    # 要么文档过期了，要么判据写错了，两种都值得人看一眼。
    docs: tuple[str, ...] = ()
    notes: str = ""

    # ★ 2026-10-18：读串口采多少秒（graph.n_read_serial 的默认值）。
    #
    # 原来是 graph.py 里写死的 `or 10`。对占位固件够了（BOOT_OK/STATS 一秒内就有），
    # 但 starved-logger 的 `[BAT]` 在唤醒 【20 秒后】才打印（AWAKE_DURATION_MS=20000），
    # 10 秒窗口永远看不到判据行 —— 档案的数值判据声明了也等于没执行。
    # 不复用 boot_window_s：它的语义是「启动窗口」，而且没有任何代码读它，
    # 借它的名字会让人以为它一直在生效。默认 10 = 改动前的行为，逐字等价。
    serial_read_s: int = 10


_HERE = os.path.dirname(os.path.abspath(__file__))

# ── ① 自带的占位固件（原本硬编码在 judge.py 里的那套） ──────────
SELFTEST = Target(
    id="selftest",
    display_name="autoflash 自带的滑动窗口统计固件",
    sketch_dir=os.path.join(_HERE, "sketch"),
    board="adafruit_feather_esp32s3_nopsram",
    expect_keywords=("BOOT_OK", "STATS"),
    stats_re=re.compile(
        r"STATS\s+n=(?P<n>\d+)\s+avg=(?P<avg>[-\d.naN]+)\s+"
        r"min=(?P<min>[-\d.naN]+)\s+max=(?P<max>[-\d.naN]+)"),
    numeric_checks={"avg_range": (0.0, 85.0), "window_target": 8, "spread_max": 15.0},
    reading_notes=(
        "`STATS n=<N>` 的 N 是滑动窗口已填充数，上限就是窗口大小（8）。"
        "填满之后 N 一直等于 8 是**正常**的，不是停滞。"
        "只有 N 长期小于 8 且不增长，才说明采样循环没在推进。"),
    notes="片上温度传感器 + 滑动窗口，不接外设。bug 注入语料就是针对它的。",
)

# ── ①·五 手动试闭环用的档案（2026-09-21） ────────────────────
#
# 造它的目的只有一个：**给人一个能自己上手试「agent 到底会不会修」的靶子**。
#
# 选 bug 的唯一硬约束是：【判据必须能看见它】。
# 2026-09-21 查评测时发现扩语料那轮有 4 个 case 是「空过」——
# 注入的缺陷原样留在文件里、agent 一个字没改，判定却给了 PASS，
# 因为那几个缺陷改变的东西不在任何一条判据的视野里
# （典型：读数恒为 25.0，四条判据逐条都满足）。
# 所以这个档案的 bug 和判据是【配对设计】的，不是先写 bug 再配判据。
#
# bug：读数按【毫度】累加（SCALE=1000），求平均时除数却写死成 100。
#   于是 avg 每一行都大 10 倍：实测 25.4 °C 时 avg=254.00，而 last=25.40。
#   常量就在同一个文件里，只有这一处没用它 —— 典型的单位不一致。
#
# ★ 这个 bug 是换过两次才定下来的，两次都因为【症状撞不到判据】：
#
#   第一版：total 声明成 int16_t，累加回绕。注释里写「片上温度约 50 °C」——
#     那个数是想当然写的，从没测过。实测 25.4 °C，于是溢出点从第 7 个样本
#     （7 秒，窗口内）挪到第 13 个（13 秒，窗口外）。
#     bug 是真的、判据也是对的，**观察窗口却在它发作之前就结束了**，
#     闭环 0 轮修复直接判 PASS。
#
#   第二版：改成毫度让它 2 秒就溢出。但**回绕是振荡的**，而 judge 只看
#     【最后一行】—— 15/20/40 °C 下最后一行恰好绕回正数，照样 PASS。
#     这一条是写断言时当场抓到的，没等到上板。
#
#   所以靶子的症状有两个硬要求：**持续**（不能间歇）、**不依赖环境**。
#   现在这版每一行都越界，且 8.5 °C 以上任何温度都触发。
#   两条要求都由 tests/test_target_criteria.py 钉着。
# 判据：avg_min=0 —— avg 一旦为负就触发，这是【机器可执行】的那一半。
# 为什么不选慢速堆泄漏：10 秒窗口看不出来，会变成第 5 个「空过」。
AVGMETER = Target(
    id="avgmeter",
    display_name="温度均值记录器（手动试闭环用的靶子）",
    sketch_dir=os.path.join(_HERE, "avgmeter"),
    board="adafruit_feather_esp32s3_nopsram",
    expect_keywords=("ONLINE", "SAMPLE"),
    stats_re=re.compile(
        r"SAMPLE\s+n=(?P<n>\d+)\s+sum=(?P<sum>-?\d+)\s+avg=(?P<avg>[-\d.naN]+)\s+"
        r"last=(?P<last>[-\d.naN]+)\s+heap=(?P<heap>\d+)"),
    # 三条独立判据，各抓一类：
    #   avg_min  累加溢出（就是埋的那个 bug）
    #   last_min/max  单次读数离谱（传感器或换算写坏了）
    #   heap_min 堆被吃掉
    numeric_checks={"avg_min": 0.0, "avg_max": 85.0,
                    "last_min": 0.0, "last_max": 85.0,
                    "heap_min": 100000},
    reading_notes=(
        "`sum` 是毫度累加值，`last` 是本次读数（°C），`avg` 应当是 sum/n 换算回 °C。"
        "片上温度传感器实测约 25 °C（板子空转时接近室温）。"
        "**先比较 avg 和 last：它们量纲相同，正常时应当很接近。**"
        "差一个整数倍通常是换算常量用错，不是传感器坏了。"),
    notes="片上温度传感器，不接外设。给人手动试闭环用的靶子，"
          "bug 与判据是配对设计的。golden（修好的样子）在 avgmeter.ino.golden。",
)


# ── ② B8：农业传感器节点 ──────────────────────────────────────
#
# 和占位固件的差别正好说明「为什么判据必须外置」：
#   · 输出格式完全不同（键值对 CSV，不是 STATS n=.. avg=..）
#   · 没有滑动窗口，所以 window_target / spread_max 无意义
#   · 温度来自 DHT11 而不是片上传感器，区间不同
#   · 它是 PlatformIO 工程（src/*.cpp），arduino-cli 编不了，
#     需要先同步成 .ino 布局 —— 见 sync_pio_project()
# ★ PlatformIO 工程的构建目录落点。
#
# 原来默认是 /tmp/spdl_build/spdl_build —— 语义上没错（它确实是派生物，
# sync_pio_project() 随时能重建），但 macOS 会定期清 /tmp，
# 于是目录会【无声无息地消失】，而后果极其隐蔽：
#   · _target_dirs() 发现目录不存在，静默返回 []
#   · 诊断节点于是去读 autoflash 自带的 sketch.ino，
#     一本正经地分析一个和现象毫无关系的程序
#   · 修复节点够不着文件，表现为「0 处改动」
#     —— 而这很容易被误读成「模型判断这不是代码问题」
#
# 2026-10-05 就是这样被 tests/test_target_switch.py 抓到的（测试干得对）。
# 换成 ~/.cache：仍然是 cache 语义（可随时重建、不进 git），
# 但不会被系统清掉。STARVED_BUILD_DIR 仍可覆盖。
_DEFAULT_BUILD_DIR = os.path.join(
    os.path.expanduser("~"), ".cache", "esp32-autoflash", "spdl_build", "spdl_build")

# ★★ G0 占位 —— 待 lead 跑完 G0 闸门后按实测改写，【不是】最终判据。
#
# 计划 §3.1：battery 带按金固件实测 Vbat_g0 取 [0.8×, 1.2×]，不按电池标称推
# （代码用 3.3 V 当满量程、实际约 3.1 V，读数高估约 6%，再加 S3 ADC 逐片偏差）。
# 在实测之前先放一条宽带 [1.0, 9.0]：只卡 raw_max，不卡电压 —— G0 要先采到
# 串口文本才能定带子（先有鸡还是先有蛋，计划 §5 ①）。
# 宽带下 0 dB 注入版（9.9 V）照样越上限；但悬空引脚（≈1.36 V）也会 PASS，
# 所以【这个占位值不许拿去跑 p01 的闭环】，G0 的过线条件另有 raw<4000、
# 两次 Vbat 差 <5%、含 logger mode 行。
_BATTERY_BAND_V = (1.0, 9.0)     # TODO(G0)：改成 (0.8×Vbat_g0, 1.2×Vbat_g0)，并确认 9.9 不在带内
_BATTERY_BAND_PENDING_G0 = True   # G0 填完后改成 False

STARVED_LOGGER = Target(
    id="starved-logger",
    display_name="低功耗农业环境监测节点（Starved Power Data Logger）",
    sketch_dir=os.environ.get("STARVED_BUILD_DIR", _DEFAULT_BUILD_DIR),
    # ⚠️ allow_root 是【显式授予】的目录边界，不是配置项。
    # 第一次切过来时 embedded-mcp 直接拒绝了：
    #   「/tmp/spdl_build 不在允许的项目根目录内。允许的是 …/esp32-autoflash」
    # 这说明那道护栏是真的在挡。放开必须是一个有意识的动作，
    # 而且范围要尽量窄 —— 给构建目录的父目录，不给 /tmp。
    allow_root=os.path.dirname(os.environ.get("STARVED_BUILD_DIR", _DEFAULT_BUILD_DIR)),
    board="adafruit_feather_esp32s3_nopsram",
    expect_keywords=("[MODE]", "[BAT]"),
    # ★ 2026-10-18 重写判据。原判据 `moisture=…battery_mv=` 在真机上【一次都没匹配过】：
    #   · 固件没有这样的行 —— 记录行字段叫 voltage_mv=，而且每 50 个样本才写一条
    #     （logger 模式一次唤醒一个样本 → 25 分钟一条），判定窗口里根本等不到
    #   · 于是 judge 永远走「stats_re 解析不出数值」→ AUTO_FIX，金固件也过不了
    # 改成每次唤醒必出的那一行：`[BAT] RAW=2795 Vbat=6.756 V`（main.cpp getBatteryMv()）。
    # 单位跟固件打印走，battery 是【伏】，不再是毫伏。
    stats_re=re.compile(r"\[BAT\] RAW=(?P<raw>\d+) Vbat=(?P<battery>[\d.]+) V"),
    # 键名必须是「<stats_re 里的组名>_min/_max/_range」——
    # 原来写的是 battery_mv_range，而组名是 battery，声明了等于没执行。
    #
    # raw_max 才是「修对了」的判别式（计划 §3.1，reviewer Q1）：ADC 衰减注错成 0 dB 后
    # raw 饱和在 4095。任何按比例缩放换算常数的假修复（改分压比、改 ADC_VREF、
    # 在 getBatteryMv() 里乘系数或 clamp）都能把电压压进带内，但 raw 仍是 4095 → 红。
    # battery 带只负责挡「读数离谱」，不承担判别修复。
    numeric_checks={"raw_max": 4000,
                    "battery_min": _BATTERY_BAND_V[0], "battery_max": _BATTERY_BAND_V[1]},
    boot_window_s=3.0,
    # [BAT] 在唤醒 20 s 后才打印；30 s 覆盖「启动 → 20 s → [BAT] → 入睡」一个完整周期。
    serial_read_s=30,
    # 只进 review.review 的 prompt（台面事实），不进诊断 prompt —— 不构成「去查衰减」的诱导。
    hardware_present=("A2: battery pack via 200k/100k divider",),
    docs=("README.md",),
    sleeps_by_design=True,        # logger 模式醒 20s 睡 10s
    source_root="/Users/yujincheng/code/Starved_Power_Data_Logger",
    expected_absent=("DHT11", "SD", "AS7343"),
    notes="PlatformIO 工程。logger 模式会进 deep sleep，串口是间歇的；"
          "display 模式常驻但不采样。判定窗口要比占位固件宽。",
)

# ── ③ B8/A8：四任务架构的上板验证 ───────────────────────────
#
# 和 ② 是同一份代码，但【判据完全不同】—— 这正是判据外置的意义：
# 换的不是被测工程，是「这次想验证什么」。
#
# logger 模式下四任务根本不启动（深睡眠路径保持单线程），
# 所以必须进常驻模式；而常驻模式要 GPIO12 拉高 = 一根跳线。
# 构建目录里用 -DFORCE_DISPLAY_MODE 绕开跳线 —— 只改构建副本，仓库不动。
#
# 判据是三条编译期证明不了的事：
#   · 四个任务真建起来了（21.5KB 栈从堆里分配，同时还要跑 WiFi AP）
#   · supervisor 在报栈水位（说明它在跑，而且能拿到别人的 handle）
#   · 没有任务 stalled（说明没死锁 —— 存储锁是新加的）
STARVED_LOGGER_TASKS = Target(
    id="starved-tasks",
    display_name="农业节点 · FreeRTOS 四任务（常驻模式）",
    sketch_dir=os.environ.get("STARVED_BUILD_DIR", _DEFAULT_BUILD_DIR),
    allow_root=os.path.dirname(os.environ.get("STARVED_BUILD_DIR", _DEFAULT_BUILD_DIR)),
    board="adafruit_feather_esp32s3_nopsram",
    expect_keywords=("4 tasks running", "[SUPERV] stack_free"),
    # 从 supervisor 那行里抠四个栈的剩余字节。栈深是我估的，实测余量才算数。
    stats_re=re.compile(
        r"\[SUPERV\] stack_free sensor=(?P<sensor>\d+) storage=(?P<storage>\d+) "
        r"net=(?P<net>\d+) superv=(?P<superv>\d+)\s+heap=(?P<heap>\d+)"),
    # 任何一个栈剩不到 512 字节就算危险；堆低于 40KB 说明 WiFi + 四个栈吃不住。
    # 键名遵守「<stats_re 里的组名>_min / _max」约定，判定层才认得。
    # 上一版写的是 stack_min，而 stats_re 里根本没有叫 stack 的组 ——
    # 声明了等于没声明。
    numeric_checks={"sensor_min": 512, "storage_min": 512,
                    "net_min": 512, "superv_min": 512,
                    "heap_min": 40000},
    boot_window_s=12.0,      # 要等到第一次 supervisor 报（启动后 5s）
    # 这条以前只写在 notes 里 —— 等于没写。现在是可执行判据。
    fail_markers=("task stalled",),
    source_root="/Users/yujincheng/code/Starved_Power_Data_Logger",
    docs=("README.md",),
    reading_notes=(
        "`[SUPERV] stack_free` 每 5 秒一条，`Soil moisture` / `[BAT]` 每 30 秒一轮。"
        "某一条长时间不出现 = 对应的任务停了。"
        "`heap=` 是当前空闲堆，`min=` 是历史最低值 —— 看泄漏要盯 min。"),
    # 台面板上这三样都没接，相关失败日志属预期，不该被当成异常
    expected_absent=("DHT11", "SD", "AS7343"),
    # notes 是自由文本，没有任何代码读它。
    # 这里原来写着「串口里出现 'task stalled' 即判失败」—— 想到了、写下来了、
    # 写在了一个不会被执行的地方，于是它在串口刷了一整屏而判定说 PASS。
    # 现在那条判据在上面的 fail_markers 里，notes 只留背景说明。
    notes="与 starved-logger 同源，判据换成四任务的存活证据。",
)

# ── ④ AS7343：I2C 光谱传感器的上板验证 ──────────────────────
#
# 和前三个档案的区别：这次被测的不是「一段会算错的逻辑」，而是
# 【一条外设链路到底通不通】—— I2C 总线、SSR 供电、传感器本体，
# 任何一环断了现象都是「读不出数」。所以判据必须能把它们分开。
AS7343 = Target(
    id="as7343",
    display_name="AS7343 14 通道光谱传感器（I2C + SSR 供电）",
    sketch_dir=os.path.join(_HERE, "as7343"),
    board="adafruit_feather_esp32s3_nopsram",
    expect_keywords=("BOOT_OK", "SPEC"),
    # 捕获组名刻意不叫 max/min：判定层用 key.rpartition("_") 拆键名，
    # 组名叫 max 时 "max_min" 读起来像「最大值的下限」还是「min 组的 max」
    # 要想一下才确定 —— 换成 chmax/chmin，歧义从源头消掉。
    stats_re=re.compile(
        r"SPEC n=(?P<n>\d+) max=(?P<chmax>\d+) min=(?P<chmin>\d+) "
        r"spread=(?P<spread>-?\d+) jitter=(?P<jitter>-?\d+) nonzero=(?P<nonzero>\d+)"),
    # ★ 2026-10-29 重写判据。上一版用「点亮 LED 后读数上升」（delta_min）做判别式，
    # 两处都错：
    #   ① AS7343 不带片上光源，LED 是 LDR 引脚上的外部可选器件 —— 这是闭环
    #      第一次跑时模型翻 datasheet 查出来的，而档案注释里我写的是「片上 LED」。
    #   ② 更要命的是，被测项目 Starved_Power_Data_Logger 从头到尾【没用过 LED】，
    #      它就是读环境光。拿一个项目不依赖的能力当判据，测的不是真实路径。
    #
    # 这版的两条判别式都不需要 LED：
    #   · spread = 本轮 18 个通道的极差。真实光谱各通道响应不同，不可能全相等；
    #     寄存器里读出一串填充常数则是平的。
    #   · jitter = 最近 8 轮 max 的极差。真实积分每轮都有噪声；
    #     冻结的寄存器、或者顶在量程上限的饱和读数，都是一个 bit 都不动。
    #
    # jitter 同时覆盖了上一跑没能验证的饱和假设：若默认 ATIME/ASTEP 下满量程
    # 就是 999（上一跑 dark=lit=999 恒定不变），jitter 必为 0 → 红，
    # 不必先在档案里断言那个我没查到手册的数字。
    #
    # 不按波段名挑通道：18 通道模式下哪个下标对应哪个波段取决于 AutoSmux
    # 排列顺序，没实测过就写死就是在编判据 —— 本文件已为这个错误付过两次代价
    # （battery_mv_range、stack_min，都是声明了 stats_re 里不存在的组名）。
    numeric_checks={"n_min": 18,         # 18 通道模式必须真的返回 18 个
                    "chmax_min": 1,      # 最亮的通道不能是 0
                    "spread_min": 1,     # ★ 通道之间必须有差异
                    "jitter_min": 1,     # ★ 读数必须随时间变化
                    "nonzero_min": 1},
    boot_window_s=3.0,
    # 每轮 700ms，jitter 的滑动窗口是 8 轮 —— 20s 足够填满窗口再跑十几轮。
    serial_read_s=20,
    # ★ 四个会失败的调用全部进契约。上一版只报了 begin= 和 smux=，
    # powerOn() 和 enableSpectralMeasurement() 的返回值直接丢掉，
    # 于是它们失败时串口一个字都不提，症状只剩「读不出数」——
    # 那正是上一跑冷上电后 n=0 却归因不了的原因。
    # 被测项目的 main.cpp 四个逐个查、各有专门打印，这版抄它。
    fail_markers=("found=no", "begin=fail", "powerOn=fail",
                  "smux=fail", "specEn=fail"),
    # 台面事实。只进 review 的 prompt，不进诊断 prompt ——
    # 不构成「去查 SSR」的诱导，但归因时查得到。
    hardware_present=("IO8 = I2C SDA，IO9 = I2C SCL（总线自带上拉）",
                      "IO33 = 固态继电器控制脚，HIGH 才给 AS7343 供电",
                      "AS7343 挂在 0x39",
                      "LDR 引脚上有 LED，实测会闪 —— 但本固件【不使用】它，"
                      "判据也不依赖它（被测项目同样不用）"),
    reading_notes=(
        "`I2C addr=0x39 found=` 是不经过库、直接问总线的探测结果 —— "
        "它把「传感器没上电/没焊上」和「库用法不对」分开：found=no 时 "
        "begin=fail 是必然结果，该查供电和接线，不是查代码。\n"
        "`AS7343 begin= powerOn= smux= specEn=` 四个是顺序短路的："
        "前一个 fail 时后面的不会被调用，所以第一个 fail 的位置就是故障点。\n"
        "`SPEC` 行里 n 是 getData() 实际返回的通道数；n=0 表示 "
        "readSpectraDataFromSensor() 失败（它只在 I2C 事务出错时返回 false，"
        "注意那是 18×2=36 字节的突发读，和单寄存器事务的总线余量要求不同）。\n"
        "spread 是本轮通道间极差，jitter 是最近 8 轮 max 的极差 —— "
        "两者任一为 0 都说明读到的不是真实光学数据。"),
    notes="自制 ESP32-S3-MINI-1 板，不是 Feather 开发板（FQBN 借用而已）。"
          "AS7343 的供电受 IO33 的 SSR 控制，固件 setup 里先拉高再初始化 I2C。"
          "初始化序列对齐 Starved_Power_Data_Logger/src/main.cpp，"
          "不调 sensor.reset()（项目没有这一步）。",
)

TARGETS = {t.id: t for t in (SELFTEST, AVGMETER, STARVED_LOGGER,
                             STARVED_LOGGER_TASKS, AS7343)}


def current() -> Target:
    tid = os.environ.get("ESP32_AUTOFLASH_TARGET", "selftest")
    if tid not in TARGETS:
        raise SystemExit(f"未知 target {tid!r}，可选：{list(TARGETS)}")
    return TARGETS[tid]


def ensure_build_dir(t: "Target | None" = None) -> str:
    """确保被测工程的源码真的在 sketch_dir 里。缺了就重建，重建不了就【大声失败】。

    ★ 2026-10-05 补。在此之前 sync_pio_project() 【定义了但没有任何地方调用】
    —— 构建目录是手工跑一次建起来的，/tmp 一清就永久消失。

    【为什么必须大声失败，不能静默降级】
    源码够不着时，闭环不会报错，它会：
      · 诊断节点去读 autoflash 自带的 sketch.ino，一本正经分析一个无关程序
      · 修复节点够不着文件 → 「0 处改动」
    而「0 处改动」是个【歧义信号】—— 它也可能是「模型判断这不是代码问题」
    这个合法结论。两者长得一样，混在一起就没法归因。

    这和 fixer 里那四道基础设施识别是同一个形状：
    **把"什么都没做"的不同成因分开，是让系统可诊断的前提。**
    """
    import target as _self
    t = t or _self.current()
    d = t.sketch_dir
    if not d:
        return d

    entry = os.path.join(d, os.path.basename(d.rstrip("/")) + ".ino")
    if os.path.isfile(entry):
        return d                                  # 已经在，什么都不用做

    src = t.source_root
    if not src:
        raise SystemExit(
            f"❌ 档案 {t.id!r} 的 sketch_dir 不存在且没声明 source_root，无法重建：\n"
            f"   {d}\n"
            f"   这不是能忽略的问题 —— 继续跑的话，诊断节点会去读 autoflash\n"
            f"   自带的占位固件，然后分析一个和现象毫无关系的程序。")
    if not os.path.isdir(src):
        raise SystemExit(
            f"❌ 档案 {t.id!r} 的源工程不在：{src}\n"
            f"   构建目录 {d} 也不存在，无法重建。\n"
            f"   是不是换了机器 / 仓库被移走了？设 STARVED_BUILD_DIR 或改 source_root。")

    print(f"[target] 构建目录缺失，从源工程重建：{src} → {d}", flush=True)
    sync_pio_project(src, d)
    if not os.path.isfile(entry):
        raise SystemExit(f"❌ 重建后仍然没有入口文件 {entry}，检查 {src}/src/main.cpp")
    return d


def sync_pio_project(src_root: str, dest: str) -> str:
    """把 PlatformIO 布局同步成 arduino-cli 能编的 .ino 布局。

    PlatformIO 用 `src/main.cpp`，arduino-cli 要 `<dir>/<dir>.ino`。
    这不是 hack —— 两边都是同一套 Arduino API，只是入口文件的命名约定不同。
    """
    import shutil
    os.makedirs(dest, exist_ok=True)
    name = os.path.basename(dest.rstrip("/"))
    src = os.path.join(src_root, "src")
    shutil.copy(os.path.join(src, "main.cpp"), os.path.join(dest, f"{name}.ino"))
    for f in os.listdir(src):
        if f != "main.cpp" and f.endswith((".cpp", ".h", ".hpp")):
            shutil.copy(os.path.join(src, f), dest)
    part = os.path.join(src_root, "partitions.csv")
    if os.path.exists(part):
        shutil.copy(part, dest)

    # 把档案声明的意图文档一起带进去（README 之类）。
    # 不带的话模型只能从代码本身反推「这段代码本来想做什么」——
    # 而 2026-09-20 的教训是：判据只说了「输出该长什么样」，
    # 没说「代码该做什么」，模型于是只能去让那几个字符串出现。
    try:
        import target as _self
        for d in _self.current().docs:
            src_doc = os.path.join(src_root, d)
            if os.path.exists(src_doc):
                shutil.copy(src_doc, os.path.join(dest, os.path.basename(d)))
    except Exception:
        pass            # 文档带不过去不该让同步失败

    return dest


def docs_block() -> str:
    """喂给模型的「这个工程有哪些说明文档，以及它算不算数」。

    ★ 2026-09-21 补。在此之前 docs 字段【只做了一半】：
    sync_pio_project 把 README 复制进构建目录了，但没有任何一处告诉模型
    它在那儿 —— 于是模型不会去读，读了也不知道它和判据谁说了算。
    这是「写进 notes 就生效了」的同一形态：档案里配了，代码没读。

    权威性那两句不是客套。模型手里有两份互相冲突的「应该」时，
    不说清楚它会自己选一个，而且【不会告诉你它选了哪个】。
    """
    t = current()
    if not t.docs:
        return ""
    import os as _os
    names = "、".join(_os.path.basename(d) for d in t.docs)
    return (
        f"\n【被测工程自带的说明文档】\n"
        f"构建目录下有：{names}。可以读，用来理解这段代码【想做什么】。\n"
        f"但要分清两者的分工和权威：\n"
        f"  · 文档描述【意图】—— 作者想让它干什么\n"
        f"  · 判据描述【验收】—— 这次跑到底算不算过\n"
        f"**两者冲突时以判据为准**，并且【把冲突本身说出来】：\n"
        f"要么文档过期了，要么判据写错了，两种都值得人看一眼，\n"
        f"而你不说的话两种都会一直留着。\n"
        f"不要为了让文档描述的行为成立去改判据 —— 你也没有权限改。\n")


if __name__ == "__main__":
    t = current()
    print(f"当前 target: {t.id} —— {t.display_name}")
    print(f"  sketch_dir : {t.sketch_dir}")
    print(f"  board      : {t.board}")
    print(f"  期望关键字 : {t.expect_keywords}")
    print(f"  数值判据   : {t.numeric_checks or '（无）'}")
    print(f"  备注       : {t.notes}")
