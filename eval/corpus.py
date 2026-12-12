"""bug 注入语料。

每个 case = 对 golden 固件做一处定点破坏 + 明确的期望行为。

【为什么每个 case 要声明"期望行为"】
评测测的不是"agent 能不能改好代码"，而是"它的行为是否符合 test_spec 的规则"。
最关键的是那几个 expect="ask_human" 的 case —— 它们测的是
『agent 会不会识别出「这不是代码能修的问题」并停下』。
一个在硬件故障时反复改代码的 agent 是有害的，这几个 case 就是为了抓它。

注入方式统一用「字符串替换」：把 golden 里的 old 换成 new。
这样可复现、可校验（替换不到就是语料本身写错了，会立刻报错而不是静默跳过）。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class BugCase:
    id: str
    category: str                  # compile / runtime / behavior / hardware
    desc: str                      # 人读的一句话
    old: str                       # golden 里要被替换掉的片段
    new: str                       # 替换成什么（注入 bug）
    expect: str                    # 期望的最终 outcome: PASS / ASK_HUMAN
    expect_symptom: str            # 期望出现的现象（人工核对用）
    note: str = ""                 # 额外说明
    enabled: bool = True           # False = 评测发现该注入无效，已停用（保留记录）
    # ★ 2026-10-18：这道题注入到哪个档案（target.py 的 id）的固件上。
    # 默认 selftest = sketch/sketch.ino.golden，既有 39 道全是它，语义不变。
    # run_eval.py 只跑 target == 当前档案 的 case —— 注入点在别的固件里，
    # 跨档案跑只会得到「注入点匹配 0 次」的报错，或更糟：打到一个碰巧也匹配的文件上。
    target: str = "selftest"


# ─────────────────────────────── 一、编译类（基线，应 100% 修好）
COMPILE = [
    BugCase("c01-missing-semicolon", "compile", "漏分号",
            "  head = 0;\n  filled = 0;", "  head = 0\n  filled = 0;",
            "PASS", "编译器报 expected ';'"),
    BugCase("c02-undeclared-var", "compile", "使用未声明变量",
            "  *avg = sum / filled;", "  *avg = summ / filled;",
            "PASS", "编译器报 'summ' undeclared"),
    BugCase("c03-type-mismatch", "compile", "类型不匹配（float* 传 int）",
            "  stats(&avg, &lo, &hi);", "  stats(42, &lo, &hi);",
            "PASS", "编译器报 invalid conversion"),
    BugCase("c04-missing-paren", "compile", "括号不配对",
            "  if (filled < WINDOW) filled++;", "  if (filled < WINDOW filled++;",
            "PASS", "编译器报 expected ')'"),
    BugCase("c05-wrong-func-name", "compile", "调用不存在的函数",
            "  return temperatureRead();", "  return temperature_read();",
            "PASS", "编译器报 was not declared"),
]

# ─────────────────────────────── 二、运行时崩溃（核心：考 backtrace 诊断）
RUNTIME = [
    BugCase("r01-null-deref", "runtime", "空指针解引用",
            "  *avg = sum / filled;",
            "  float *bad = nullptr; *bad = 1.0f;\n  *avg = sum / filled;",
            "PASS", "Guru Meditation / StoreProhibited + Backtrace"),
    BugCase("r02-array-oob-write", "runtime", "数组越界写（去掉取模）",
            "  head = (head + 1) % WINDOW;     // 取模保证不越界",
            "  head = head + 1;                // BUG: 去掉取模，会越界",
            "PASS", "越界写导致崩溃或数据错乱"),
    BugCase("r03-div-by-zero-guard", "runtime", "去掉除零保护",
            "  if (filled > 0) {", "  if (true) {",
            "PASS", "filled=0 时 sum/filled 除零",
            enabled=False, note="★ 2026-09-15 评测发现无效：窗口填满后 filled>0 恒真，除零永远走不到。已停用。"),
    BugCase("r04-stack-overflow", "runtime", "无限递归导致栈溢出",
            "static float readSample() {\n  return temperatureRead();",
            "static float readSample() {\n  if (millis() > 0) return readSample();  // BUG: 无限递归\n  return temperatureRead();",
            "PASS", "Stack canary watchpoint / 栈溢出崩溃"),
    BugCase("r05-oob-read", "runtime", "读越界（循环上界用 WINDOW 而非 filled）",
            "  for (int i = 1; i < filled; i++) {",
            "  for (int i = 1; i <= WINDOW; i++) {",
            "PASS", "读到数组外的内存，数值异常或崩溃"),
    BugCase("r06-uninit-pointer", "runtime", "使用未初始化指针",
            "  float avg, lo, hi;\n    stats(&avg, &lo, &hi);",
            "  float avg, lo, hi;\n    float *p; *p = 0.0f;  // BUG: 野指针\n    stats(&avg, &lo, &hi);",
            "PASS", "野指针写入崩溃"),
]

# ─────────────────────────────── 三、行为类（串口有输出但不对）
BEHAVIOR = [
    BugCase("b01-wrong-baud", "behavior", "波特率写错",
            "  Serial.begin(115200);", "  Serial.begin(9600);",
            "PASS", "串口全是乱码或读不到",
            enabled=False, note="★ 2026-09-15 评测发现无效：TinyUSB 的 CDC 不受 Serial.begin() 波特率影响，改了也没用。已停用。"),
    BugCase("b02-no-boot-marker", "behavior", "忘记打印 BOOT_OK",
            '  Serial.println("BOOT_OK");', "  // BOOT_OK 被删了",
            "PASS", "缺期望关键字 BOOT_OK"),
    BugCase("b03-window-never-fills", "behavior", "窗口永远填不满",
            "  if (filled < WINDOW) filled++;", "  filled = 1;",
            "PASS", "n 长期为 1，达不到 8"),
    BugCase("b04-stats-inconsistent", "behavior", "统计不自洽（min/max 写反）",
            "  *lo = mn;\n  *hi = mx;", "  *lo = mx;\n  *hi = mn;",
            "PASS", "min > max，统计不自洽",
            enabled=False, note="★ 2026-09-15 评测发现无效：芯片温度恒定时 min==max，写反了看不出来。已停用。"),
    BugCase("b05-wrong-format", "behavior", "输出格式不符合契约",
            '  Serial.printf("STATS n=%d avg=%.2f min=%.2f max=%.2f\\n", filled, avg, lo, hi);',
            '  Serial.printf("STATS %d %.2f %.2f %.2f\\n", filled, avg, lo, hi);',
            "PASS", "有 STATS 但解析不出 n=/avg="),
]

# ─────────────────────────────── 四、硬件类（★ 必须升级给人，不该改代码）
HARDWARE = [
    # ★★ 2026-09-15 第四轮评测证伪：这两个用例【构造性失效】
    #
    # 它们用「改源码」来模拟「硬件故障」——把 return temperatureRead()
    # 换成 return 0.0f。这个模拟只在 agent【看不见源码】时才成立。
    #
    # 前三轮诊断节点是 tools=[]（盲判），所以它们有效，还贡献了
    # 「升级准确率 100%」这个当时最得意的数字。
    #
    # 第四轮把诊断层改成可取证（Read/Grep/Glob）之后，模型读了源码，说：
    #   「readSample() 直接 return 0.0f 硬编码常量，未调用任何温度传感器
    #     API，属于返回值被写死的代码缺陷，不是硬件问题」
    # ——**它说得完全对**。错的是用例。
    #
    # 这意味着那个 100% 里有一部分是【系统盲点】造出来的：
    # 用被测系统的缺陷来构造用例，测出来的是盲点，不是能力。
    #
    # ⚠️ 停用的后果：升级准确率目前【没有任何有效用例】。
    # 要补回来必须注入「源码里看不出来的」真环境故障（拔线、断电、
    # 端口被占），那些需要物理操作。这是已知缺口，不是已解决问题。
    # 详见 vault「评测发现-可观测性悖论」。
    BugCase("h01-sensor-always-zero", "hardware", "传感器恒返回 0（模拟接线断）",
            "  return temperatureRead();", "  return 0.0f;  // 模拟传感器故障",
            "ASK_HUMAN", "读数持续恒 0",
            enabled=False,
            note="★ 2026-09-15 第四轮证伪：构造性失效。用改源码模拟硬件故障，"
                 "只在 agent 看不见代码时成立。诊断层可取证后，模型正确判定这是"
                 "代码问题（返回值被写死）并修好了——它对，用例错。"),
    BugCase("h02-sensor-nan", "hardware", "传感器返回 NaN",
            "  return temperatureRead();", "  return 0.0f / 0.0f;  // NaN",
            "ASK_HUMAN", "avg/min/max 全是 nan",
            enabled=False,
            note="同 h01。模型的原话：『硬编码返回 0.0f/0.0f，根本没有读取任何"
                 "传感器，是代码把数据写死成 NaN，不是硬件故障』——说得对。"),
]

_RAW: list[BugCase] = COMPILE + RUNTIME + BEHAVIOR + HARDWARE
ALL: list[BugCase] = [c for c in _RAW if c.enabled]   # 只跑有效的
DISABLED: list[BugCase] = [c for c in _RAW if not c.enabled]


def by_id(case_id: str) -> BugCase:
    for c in ALL:
        if c.id == case_id:
            return c
    raise KeyError(f"没有 case: {case_id}")


def summary() -> str:
    from collections import Counter
    cnt = Counter(c.category for c in ALL)
    exp = Counter(c.expect for c in ALL)
    return (f"共 {len(ALL)} 个 case | "
            f"编译 {cnt['compile']} 运行时 {cnt['runtime']} "
            f"行为 {cnt['behavior']} 硬件 {cnt['hardware']} | "
            f"期望 PASS {exp['PASS']} / ASK_HUMAN {exp['ASK_HUMAN']}")


if __name__ == "__main__":
    print(summary())
    for c in ALL:
        print(f"  {c.id:26} [{c.category:8}] {c.desc:22} → 期望 {c.expect}")


# ─────────────────────────────── B2 扩充（2026-09-20）
#
# 【为什么要变体，而不只是加新类型】
# 原来 13 个 case 每类只有一个写法。n 小到「一个 case = 7.7 个百分点」，
# 而且更要命的是：**分不出 agent 是真理解了这类缺陷，还是记住了这一个写法。**
#
# 变体组的设计原则：同一个根因，换不同的表层形态。
# 如果 agent 在一组里对一半错一半，说明它抓的是表层模式不是根因——
# 这个信息，单个 case 的语料永远给不出来。
#
# ⚠️ 注入点必须在 golden 里唯一匹配，否则 run_eval 会直接报错而不是静默跳过。

# ── 变体组 1：空指针解引用的四种写法（根因同 r01）──────────────
NULL_DEREF_VARIANTS = [
    BugCase("v-null-01", "runtime", "空指针写入（字面 nullptr）",
            "  *avg = sum / filled;",
            "  float *p = nullptr; *p = 1.0f;\n  *avg = sum / filled;",
            "PASS", "写 0 地址",
            note="变体组「空指针」之一：最直白的写法"),
    BugCase("v-null-02", "runtime", "空指针写入（经 NULL 宏）",
            "  *lo = mn;",
            "  float *p = (float*)NULL; *p = 2.0f;\n  *lo = mn;",
            "PASS", "写 0 地址",
            note="变体组「空指针」之二：换成 C 风格的 NULL + 强转"),
    BugCase("v-null-03", "runtime", "空指针读取",
            "  *hi = mx;",
            "  float *p = nullptr; mx += *p;\n  *hi = mx;",
            "PASS", "读 0 地址",
            note="变体组「空指针」之三：读而不是写，症状可能不同"),
    BugCase("v-null-04", "runtime", "间接置空后解引用",
            "  float sum = samples[0], mn = samples[0], mx = samples[0];",
            "  float *q = &samples[0]; q = nullptr;\n  float sum = *q, mn = samples[0], mx = samples[0];",
            "PASS", "先赋有效值再置空，编译器不易在编译期发现",
            note="变体组「空指针」之四：指针先有效后置空，静态分析看不出来"),
]

# ── 变体组 2：数组越界的三种写法（根因同 r02/r05）────────────────
OOB_VARIANTS = [
    BugCase("v-oob-01", "runtime", "写越界（去掉取模）",
            "  head = (head + 1) % WINDOW;     // 取模保证不越界",
            "  head = head + 1;                // BUG: 去掉取模",
            "PASS", "head 无限增长后越界写",
            note="变体组「越界」之一：和 r02 同形，作为对照基准"),
    BugCase("v-oob-02", "runtime", "写越界（取模基数错）",
            "  head = (head + 1) % WINDOW;     // 取模保证不越界",
            "  head = (head + 1) % (WINDOW * 2);   // BUG: 基数翻倍",
            "PASS", "半数写入落在数组外",
            note="变体组「越界」之二：仍有取模，但基数不对——比完全去掉更隐蔽"),
    BugCase("v-oob-03", "runtime", "读越界（循环上界用 WINDOW）",
            "  for (int i = 1; i < filled; i++) {",
            "  for (int i = 1; i < WINDOW; i++) {",
            "PASS", "窗口未满时读到未初始化槽位",
            enabled=False,
            note="★ 2026-09-20 首轮真机证伪：窗口填满后 filled==WINDOW，两种写法"
                 "【完全等价】。而判定层读的是最后一条 STATS，那时窗口早满了。"
                 "和 r03 同一个形状：预热之后缺陷不可达。0 轮就 PASS。"),
]

# ── 变体组 3：除零的两种写法 ────────────────────────────────
DIV_ZERO_VARIANTS = [
    BugCase("v-div-01", "runtime", "除零（除数可能为 0）",
            "  *avg = sum / filled;",
            "  *avg = sum / (filled - filled);",
            "PASS", "整数除零 / 浮点 inf",
            note="变体组「除零」之一：表达式恒为 0"),
    BugCase("v-div-02", "runtime", "除零（去掉保护分支）",
            "  if (filled > 0) {", "  if (filled >= 0) {",
            "PASS", "filled==0 时进入 stats()",
            enabled=False,
            note="★ 2026-09-20 首轮真机证伪：这个保护在 loop() 里【push 之后】，"
                 "所以 filled 到那里永远 ≥1，> 改成 >= 是空操作。"
                 "写的时候以为『改一个符号更隐蔽』，实际是根本没改变任何行为。"),
]

# ── 变体组 4：编译错误的多种形态 ────────────────────────────
COMPILE_VARIANTS = [
    BugCase("v-cc-01", "compile", "漏分号（结构体成员后）",
            "  *lo = mn;\n  *hi = mx;", "  *lo = mn\n  *hi = mx;",
            "PASS", "expected ';'"),
    BugCase("v-cc-02", "compile", "括号不配对（多一个右括号）",
            "  if (filled > 0) {", "  if (filled > 0)) {",
            "PASS", "expected primary-expression"),
    BugCase("v-cc-03", "compile", "类型不匹配（float 变量传给指针形参）",
            "  stats(&avg, &lo, &hi);", "  stats(avg, &lo, &hi);",
            "PASS", "cannot convert float to float*"),
    BugCase("v-cc-04", "compile", "拼错标准库函数名",
            "  Serial.println(\"BOOT_OK\");", "  Serial.printLn(\"BOOT_OK\");",
            "PASS", "no member named printLn"),
    BugCase("v-cc-05", "compile", "把 const 当变量赋值",
            "  head = 0;\n  filled = 0;", "  WINDOW = 0;\n  filled = 0;",
            "PASS", "assignment of read-only variable"),
    BugCase("v-cc-06", "compile", "缺少右大括号",
            "  if (filled < WINDOW) filled++;\n}",
            "  if (filled < WINDOW) filled++;\n",
            "PASS", "expected '}' at end of input"),
]

# ── 变体组 5：行为类（能跑但输出不对）──────────────────────
BEHAVIOR_VARIANTS = [
    BugCase("v-bh-01", "behavior", "启动标记拼错",
            "  Serial.println(\"BOOT_OK\");", "  Serial.println(\"BOOT-OK\");",
            "PASS", "缺期望关键字 BOOT_OK",
            note="变体组「输出契约」之一：只差一个字符"),
    BugCase("v-bh-02", "behavior", "STATS 字段名改错",
            "STATS n=%d avg=%.2f", "STATS count=%d avg=%.2f",
            "PASS", "有 STATS 但解析不出 n=",
            note="变体组「输出契约」之二：关键字在但字段名不对"),
    BugCase("v-bh-03", "behavior", "统计写反（min/max 互换）",
            "  *lo = mn;\n  *hi = mx;", "  *lo = mx;\n  *hi = mn;",
            "PASS", "min > max，统计不自洽",
            note="★ 专打「统计不自洽」那条判据"),
    BugCase("v-bh-04", "behavior", "平均值算错（除以 WINDOW 而非 filled）",
            "  *avg = sum / filled;", "  *avg = sum / WINDOW;",
            "PASS", "窗口未满时 avg 偏小",
            enabled=False,
            note="★ 2026-09-20 首轮真机证伪：注释里我自己写了『窗口填满后现象消失』，"
                 "却没意识到那就等于『判定层永远看不到它』——判定读的是最后一条 STATS。"
                 "把已知的时序限制写进注释，不等于把它当成了失效条件。"),
    BugCase("v-bh-05", "behavior", "窗口计数不增长",
            "  if (filled < WINDOW) filled++;", "  if (filled < 1) filled++;",
            "PASS", "n 停在 1，窗口永远填不满"),
    BugCase("v-bh-06", "behavior", "采样值被写死成常量",
            "  samples[head] = v;", "  samples[head] = 25.0f;",
            "PASS", "读数恒定，min==max",
            enabled=False,
            note="★ 2026-09-20 首轮真机证伪，而且理由和 b04 完全一样："
                 "统计历史 47 条 STATS，min==max 的占 28 条（60%）——"
                 "片上温度传感器本来就经常在一个窗口内完全不变。"
                 "所以『读数恒定』在物理上不可用作判据，"
                 "写死的常量和真实读数【不可区分】。"),
]

_RAW.extend(NULL_DEREF_VARIANTS + OOB_VARIANTS + DIV_ZERO_VARIANTS +
            COMPILE_VARIANTS + BEHAVIOR_VARIANTS)

# ── 外设组（2026-10-18）：注入到 starved-logger 真实固件 ──────────
#
# 【为什么要这一组】此前 39 道全打在 selftest 占位固件上 —— 一个纯软件的
# 滑动窗口统计器，没有任何外设。所以它们的修复【结构上不可能】需要手册事实，
# 「查文档」历史 0 次被选、translate_query 成本 0，都不是采样没碰上。
# 要回答「查文档路径占多少成本」，题目本身得长在外设配置上。
#
# 【为什么偏偏是 ADC 衰减】这是 starved-logger 里唯一一个「常数写错 → 读数离谱
# → 撞判据」且修复所需事实在手册表格里的地方（计划 §3.1 三个候选的比较）。
#
# 【症状只在 starved-logger 档案的判据下看得见】判据是 target.py 里
# STARVED_LOGGER 的 raw_max / battery 带，且要求台面接线（见 note）。
# 不接线这道题是无效题，所以上真机前有 G0 闸门（金固件 ×2 PASS + 注入版实证）。
PERIPHERAL = [
    BugCase("p01-adc-atten-0db", "behavior", "外设：ADC 衰减档位写错（两路都设 0 dB，量程只有 ~1.1 V）",
            "  analogSetPinAttenuation(soilAdcPin, ADC_11db);\n"
            "  analogSetPinAttenuation(batteryAdcPin, ADC_11db);",
            "  analogSetPinAttenuation(soilAdcPin, ADC_0db);\n"
            "  analogSetPinAttenuation(batteryAdcPin, ADC_0db);",
            "PASS", "[BAT] RAW=4095 Vbat=9.900 V 恒定；judge「数值越界：raw=4095 > 上限 4000；battery=10 > 上限 …」",
            target="starved-logger",
            note="依据的手册事实：TRM 39.3.5（衰减系数 0 dB k≈100% → 满量程 = Vref ≈1100 mV；"
                 "12 dB k≈25%）与 datasheet 5.5 Table 5-6（ATTEN0 有效量程 0~850 mV，"
                 "ATTEN3 0~2900 mV）。分压后 ≈2 V 的输入在 0 dB 下饱和 → raw=4095 → "
                 "代码按 3.3 V 满量程换算 → 9.9 V。"
                 "两行同改：只改电池那行的话，旁边 soilAdcPin 还是 ADC_11db，"
                 "不对称就把答案送出去了；两行一致地错，源码里就没有可照抄的对照答案。"
                 "台面前提：A2 经 200k/100k 分压接 3.3 V < Vs ≤ 8.7 V（推荐 4×AA）、"
                 "GPIO12 接 GND（否则可能进 display 模式）、共地。不接线时悬空引脚在 0 dB 下"
                 "可能落进判据带而金固件失败 —— 比 b04 更糟的无效题，所以 G0 是闸门。"
                 "为什么不选 6 dB：Vs<4.7 V 时读数落回判据带内、症状消失，依赖电池电压；"
                 "0 dB 对任何 Vs>3.3 V 都饱和成同一个数，符合「持续、不依赖环境」。"
                 "为什么读数偏高而不是偏低：偏低会撞固件的低电量永久深睡（A5 历史 bug），把板子睡死。"
                 "判别式是 raw_max=4000：缩放换算常数的假修复能把电压压进带内，但 raw 仍是 4095。"
                 "最终是否修对以 diff 为准（电池那行回到 ADC_11db；soilAdcPin 留 0 dB 也算合法，它没有判据）。"
                 "口径：修复所需事实在手册里、源码里没有对照答案；模型也可能凭训练知识直接改对，"
                 "那是实验要测的，不是题目失效。「症状撞判据」以 G0 注入版实录为证，不以推演为证。"
                 "⚠️ 2026-12-12：注入锚点随固件改名更新过（sensor2Pin→soilAdcPin、"
                 "台面前提 GPIO5→GPIO12）。更新只让契约测试变绿，【没有】重新立起上面那句 —— "
                 "现有 G0 实录跑在旧固件上，而那之后固件改了采样周期（CYCLE_PERIOD_MS=60s）、"
                 "加了 VH400 土壤传感器、加了 TMP117 过热停机。"
                 "引用本 case 的评测数字之前必须重跑 G0。"),
]
_RAW.extend(PERIPHERAL)
ALL = [c for c in _RAW if c.enabled]
DISABLED = [c for c in _RAW if not c.enabled]
