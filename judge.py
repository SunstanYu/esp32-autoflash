"""判定逻辑：对照 test_spec.md 的规则，用【纯代码】判 PASS / 可自动修复 / 必须问人。

【与旧架构的根本区别】
旧版把 test_spec.md 塞进 system_prompt，让模型自己读、自己判、自己吐
"AGENT_DONE: PASS"。问题有三：
  1. 判定不确定——同样的串口输出，模型可能这轮判 PASS 下轮判 FAIL
  2. 终止靠模型自觉——它忘了吐标记，循环就不停
  3. 评测拿不到结构化结果——只能从文本里抠标记

新版这些规则是代码。判定可单测、可复现，而且每轮的判定依据直接进 State，
评测（误修复率）需要的"第 N 轮判了什么、依据是什么"天然就有了。

规则来源：test_spec.md。改判据请同步改这里和那个文件。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum

# ---- 判据来自被测工程档案（target.py），不再写死在判定逻辑里 ----
#
# ★ B8：原来这一段是为自带的占位固件量身定的常量。那意味着这个闭环
# 只能测它自己的 sketch —— 而「对别的项目管不管用」恰恰是这套工具
# 价值的分界线。现在拆成：
#   判定逻辑（顺序、短路、归因边界）→ 代码，所有工程共用
#   判据（关键字、数值区间、输出格式）→ 数据，每个工程一份
import target as _target
_T = _target.current()

EXPECT_KEYWORDS = _T.expect_keywords

# 数值判定：从 "STATS n=8 avg=29.40 min=29.40 max=29.40" 解析
STATS_RE = _T.stats_re
AVG_RANGE = _T.numeric_checks.get("avg_range", (0.0, 85.0))
NUMERIC = dict(_T.numeric_checks)
WINDOW_TARGET = _T.numeric_checks.get("window_target", 8)
MAX_FLASH_RETRY = 2                     # 连接类烧录失败最多重试几次（见 judge_flash）
MAX_DECISIONS = 8                       # 诊断决策总次数上限（见 check_decision_budget）
SPREAD_MAX = _T.numeric_checks.get("spread_max", 15.0)   # 窗口内极差上限（见 judge_serial）
CRASH_MARKERS = ("Guru Meditation", "panic", "abort()", "Backtrace")
RESET_RE = re.compile(r"rst:0x[0-9a-fA-F]+")
SLEEPS_BY_DESIGN = getattr(_T, 'sleeps_by_design', False)
RESET_LOOP_MIN = 2                      # 一个采集窗口内几次复位算「环」
MAX_FIX_ROUNDS = 3                      # 连续 N 轮不过 → 必须问人


class Verdict(Enum):
    PASS = "pass"                 # 通过，闭环正常结束
    AUTO_FIX = "auto_fix"         # 可自动修复，改代码回到编译
    ASK_HUMAN = "ask_human"       # 必须停下问用户


@dataclass
class Judgment:
    verdict: Verdict
    reason: str                              # 判定依据（给人看，也进评测记录）
    details: dict = field(default_factory=dict)
    fix_hint: str = ""                       # 给修复节点的线索（AUTO_FIX 时）

    # ★ 人工待办（ASK_HUMAN 时）。
    #
    # 为什么要结构化而不是一句话：「需要人工介入」对着屏幕的人毫无用处 ——
    # 他要知道【做什么】【为什么是这个】【做完会发生什么】。
    # 今天实际卡住的那次，正确的待办是「按一下 RESET 键」，
    # 而闭环只说了「读串口失败：检测不到开发板」。
    #
    # 「之后」这项尤其重要：它决定人做完之后闭环从哪一步接着走。
    # 固件没问题、烧录没问题、只差一次物理复位时，回到【读串口】就够了，
    # 重烧一次纯属浪费，还白吃一次烧录预算。
    human_todo: dict = field(default_factory=dict)


def todo(action: str, why: str, resume: str = "读串口") -> dict:
    """构造一条人工待办。resume 为空表示做完也没法继续，只能收摊。"""
    return {"动作": action, "为什么": why, "做完之后": resume}


def judge_compile(result: dict) -> Judgment:
    """编译结果判定。编译错误属于『可自动修复，不问用户』。"""
    if result.get("编译结果") == "成功":
        return Judgment(Verdict.AUTO_FIX, "编译通过", {"下一步": "flash"})
    err = result.get("错误输出", "") or result.get("拒绝原因", "")
    return Judgment(
        Verdict.AUTO_FIX,
        "编译失败（test_spec: 编译错误属于可自动修复）",
        {"错误输出": err[-1500:]},
        fix_hint=f"编译失败，编译器报错如下，请定位并修复 sketch.ino：\n{err[-3000:]}")


def judge_flash(result: dict) -> Judgment:
    """烧录结果判定 —— 要区分「被拒绝」和「连上了但失败了」。

    ★ 第三轮评测改出来的。原来这里一刀切：烧录不成功就 ASK_HUMAN。
    结果 c04 和 r06 两个 case 的 agent 【明明已经把代码改对了】
    （r06 的 diff 精准删掉了野指针，说明也写对了），却因为重烧那一下
    板子没连上，被直接判成「需要人工介入」。
    **指标测的不是 agent 的判断力，是板子的抖动。**

    而 embedded-mcp 自己在返回里就写着：
        「连接类失败（板子刚复位、端口抢占）偶发，可重试一次；反复失败才上报」
    我这边却没听。而且失败的烧录【不消耗预算】（server 侧 slot.commit()
    只在成功时调），所以重试是免费的。

    两类分开：
      · 拒绝原因（预算耗尽 / 串口被占 / 需人工进下载模式）→ 重试没有意义，问人
      · 烧录结果=失败（esptool 连上了但没烧成）→ 瞬态，交给诊断层决定要不要重烧
    """
    if result.get("烧录结果") == "成功":
        return Judgment(Verdict.AUTO_FIX, "烧录成功", {"已用预算": result.get("已用预算")})

    detail = {k: v for k, v in result.items() if k != "_isError"}

    # ① 被 server 拒绝 —— 预算/锁/下载模式，重试解决不了
    if result.get("拒绝原因"):
        return Judgment(Verdict.ASK_HUMAN,
                        f"烧录被拒绝：{result['拒绝原因']}", detail)

    # ② 真烧了但失败 —— 多半是 CDC 枚举窗口没抓住，属于瞬态
    err = str(result.get("错误输出", ""))[:800]
    return Judgment(Verdict.AUTO_FIX,
                    "烧录失败（连接类，可重试）",
                    detail,
                    fix_hint="烧录这一步失败了，**不是编译问题、也不一定是代码问题**。\n\n"
                             "ESP32-S3 用原生 USB，CDC 由固件实现：上一版固件如果在崩溃"
                             "重启，USB 会反复枚举/断开，esptool 抓不到稳定连接窗口。\n\n"
                             "如果你刚改完代码、这次是去验证改动，那么大概率选「重烧一次」"
                             "（闭环会先把板子拽回可连状态再烧，且失败的烧录不消耗预算）。\n\n"
                             f"esptool 的错误输出：\n{err}")


# ★ 2026-09-20 实测发现（SPDL 四任务上板验证）
#
# 当时的现象：烧录报成功，串口连续三轮全空，agent 花三轮查源码，
# 最后正确地升级给人 —— 但它给的理由是错的（引了一个不存在的函数）。
#
# 真实原因：芯片停在 ROM 下载模式，【应用一次都没跑】。
# 读回板上 ota_0 与本地构建逐字节一致，镜像没问题；
# 问题是 ESP32-S3 原生 USB 进过一次下载模式后，
# esptool 的 RTS/DTR 复位序列会被再识别成「进下载模式」，自己出不来。
#
# 这和 OAuth 过期那次是同一类错误：【基础设施故障被当成被测对象的缺陷】。
# 判据其实一直都在 —— 板型档案声明了 reenumerates_after_flash，
# status 返回的「检测到的板子」里带 VID:PID。只是闭环
# 只在开头查一次 status，烧录之后再没回头看。
_ROM_VIDS = ("303A:1001", "303A:0002")     # ESP32-S3 ROM 的 USB-Serial-JTAG / 下载模式


def board_never_ran(board_desc: str | None, reenumerates: bool) -> str | None:
    """烧录后板子是否根本没跑起来。返回原因串，或 None 表示看不出问题。

    只在【档案声明烧录后会换 VID】时才有判别力 —— 如果板子本来就
    不换 VID（比如外置 USB 转串口芯片），这个信号不存在，返回 None
    而不是猜。宁可不判，也不要给一个错误的理由。
    """
    if not reenumerates or not board_desc:
        return None
    if any(v in board_desc.upper() for v in _ROM_VIDS):
        return (f"板子仍以 ROM 下载模式枚举（{board_desc}）。"
                "档案声明这块板烧录后应换成应用 VID —— 没换说明应用从未运行，"
                "串口为空是【芯片没跑】，不是固件里缺 Serial.begin。"
                "需要物理掉电（拔插 USB）或单按 RESET 让它离开下载模式。")
    return None


def judge_serial(result: dict, fix_round: int,
                 build_path: str | None = None,
                 coredump_port: str | None = None,
                 coredump_elf: str | None = None,
                 board_desc: str | None = None,
                 board_reenumerates: bool = False) -> Judgment:
    """串口输出判定 —— test_spec.md 的 PASS 四条件，逐条检查。"""
    if result.get("拒绝原因"):      # 读串口本身失败（端口占用/检测不到板子）
        r = result["拒绝原因"]
        # 「检测不到开发板」在本项目里几乎总是同一个原因：
        # 芯片进了深睡或停在下载模式，USB 外设跟着掉电，软件够不着。
        hint = ("按一下板子上的 RESET 键；如果按完仍然检测不到，拔插一次 USB 线"
                if "检测不到" in r or "板子" in r else
                "看一眼是不是有别的程序占着串口（串口监视器 / 另一个 esptool）")
        return Judgment(Verdict.ASK_HUMAN, f"读串口失败：{r}", dict(result),
                        human_todo=todo(hint, r))

    out = result.get("输出", "") or ""
    stats = result.get("客观统计", {}) or {}
    checks: dict = {}

    # 条件①：串口输出非空
    empty = bool(stats.get("输出为空")) or not out.strip()
    checks["①非空"] = not empty
    if empty:
        # ★ 先排除「应用压根没跑」，再谈代码问题。
        # 顺序不能反：让模型去修一个不在源码里的问题，三轮都是白烧。
        infra = board_never_ran(board_desc, board_reenumerates)
        if infra:
            checks["②应用是否运行"] = False
            return Judgment(Verdict.ASK_HUMAN, infra,
                            {**checks, "基础设施失败": infra},
                            human_todo=todo(
                                "按一下板子上的 RESET 键（别按 BOOT）。"
                                "如果按完 USB 身份仍是 Espressif，拔插一次 USB 线做真掉电",
                                infra))

        # 提示词里的文件名从档案取 —— 写死 "sketch.ino" 在换了被测工程
        # 之后会把模型直接引到不存在的文件上（2026-09-20 实测踩到）。
        entry = _T.entry_name if hasattr(_T, "entry_name") else os.path.basename(
            _T.sketch_dir.rstrip("/")) + ".ino"
        return Judgment(Verdict.AUTO_FIX,
                        "串口输出为空（test_spec: 可自动修复，查 Serial.begin(115200)）",
                        checks,
                        fix_hint=f"烧录成功但串口读不到任何输出。检查 {entry} 的 "
                                 "Serial.begin(115200) 是否存在、波特率是否正确、"
                                 "setup() 里是否有会卡住的逻辑。")

    # ★ 条件①半：启动横幅指向的是环境还是代码
    #
    # 放在崩溃关键字【之前】判，因为顺序决定结论：
    # 欠压复位和固件 panic 在串口上都表现为「跑着跑着重启了」，
    # 但一个改代码改不好，一个正该自动修。先分层再谈修。
    import bootinfo as _bi
    boot = _bi.parse(out)
    if boot:
        checks["启动信息"] = {k: boot[k] for k in
                            ("复位码", "复位原因", "启动模式", "指向") if k in boot}
    if boot.get("在下载模式"):
        r = (f"ROM 横幅显示启动模式是 {boot.get('启动模式')} —— "
             "芯片停在下载模式，应用从未运行。串口里这点输出来自 ROM，不是固件。")
        checks["①半应用已运行"] = False
        return Judgment(Verdict.ASK_HUMAN, r, {**checks, "基础设施失败": r},
                        human_todo=todo(
                            "按一下板子上的 RESET 键（别按 BOOT），让芯片离开下载模式", r))
    blame = _bi.blames_environment(boot)
    if blame:
        checks["①半复位指向"] = boot.get("指向")
        act = ("检查供电：电池电压、接插件、分压电阻虚焊；"
               "WiFi 发射瞬间的电流尖峰最容易把不稳的电源拉垮"
               if "BROWN_OUT" in (boot.get("复位原因") or "") else
               "检查供电与外部干扰源")
        return Judgment(Verdict.ASK_HUMAN, blame, {**checks, "基础设施失败": blame},
                        human_todo=todo(act, blame))

    # 条件②：无崩溃关键字
    hits = list(stats.get("崩溃关键字命中") or
                [m for m in CRASH_MARKERS if m in out])
    checks["②无崩溃"] = not hits
    if hits:
        # ★ 把 backtrace 的十六进制地址解成「源码文件:行号」再给模型。
        # 原始 backtrace 对模型是一堆无意义的地址，解析后诊断准确率差两个量级。
        bt_text = ""
        try:
            import backtrace as _bt
            bt = _bt.resolve(out, build_path)
            if bt.get("文本"):
                bt_text = "\n\n" + bt["文本"]
            elif bt.get("有backtrace"):
                bt_text = f"\n\n（串口里有 Backtrace 但未能解析：{bt['说明']}）"
        except Exception as e:      # 解析失败不该让判定崩掉
            bt_text = f"\n\n（backtrace 解析异常：{e}）"

        # ★ B1：串口拿不到 backtrace 时，改从 flash 的 coredump 分区取证。
        #
        # 硬件在环评测证明：ESP32-S3 原生 USB 上，固件一 panic CDC 就跟着死，
        # panic 日志【永远到不了主机】——5 个崩溃类 case 真实 backtrace 数为 0。
        # 但 core dump 写的是 flash 不是串口，重启后还能读回来。
        # 所以串口没有不代表现场没有。
        if not bt_text.strip() and coredump_port and coredump_elf:
            try:
                import coredump as _cd
                cd = _cd.read(coredump_port, coredump_elf)
                if cd.get("有现场"):
                    bt_text = "\n\n【从 flash 读出的崩溃现场】\n" + cd["摘要"]
                    checks["coredump"] = "已读出"
                else:
                    checks["coredump"] = cd["说明"]
            except Exception as e:
                checks["coredump"] = f"读取异常：{e}"
        return Judgment(Verdict.AUTO_FIX,
                        f"检测到崩溃关键字 {hits}（test_spec: 可自动修复，分析 backtrace）",
                        {**checks, "命中": hits, "backtrace已解析": bool(bt_text.strip())},
                        fix_hint=f"固件崩溃了，串口里命中 {hits}。"
                                 f"{bt_text}\n\n串口输出：\n{out[-2500:]}")

    # 条件②补充：异常复位环
    #
    # ★ 2026-09-20 修掉三个 bug。原判据是：
    #       n_rst  = int(stats.get("复位标记出现次数") or len(RESET_RE.findall(out)))
    #       n_boot = out.count("BOOT_OK")
    #       reset_loop = n_rst >= 2 and n_boot >= 2
    #
    # ① 【BOOT_OK 字面量写死】。starved-tasks 的期望关键字是 "4 tasks running"，
    #    它的输出里永远没有 BOOT_OK → n_boot 恒 0 → 这条判据对该档案
    #    【完全失效】。判定层不该认识任何一个具体档案的词汇。
    #    这是「写死占位固件」的第七例，而写死路径扫描（TS1）抓不到它。
    #
    # ② 【两个口径不可比】。n_rst 取自服务端在截断【前】算的全量统计，
    #    n_boot 数的却是 tail(4000) 截断【后】的正文。输出一多，该报的不报。
    #
    # ③ 【or 把合法的 0 当假值】。权威来源说「这个窗口 0 次复位」时，
    #    `or` 会掉进正文回退分支去重数一遍。实测：stats 给 0、正文里有
    #    三个 rst，结果数出 3。「键不存在」才该回退，「键存在且为 0」是答案。
    #
    # 新判据的证据来自 ROM 横幅本身（所有 ESP32 通用），不来自任何工程：
    #   计数 → 全量统计（板型没配 reset_marker 时明确降级为正文口径并标注）
    #   归因 → bootinfo 逐次解码；host（esptool 拨 DTR）和 normal（上电/深睡）不算
    if "复位标记出现次数" in stats:
        n_rst, rst_src = int(stats["复位标记出现次数"]), "全量统计"
    else:
        n_rst, rst_src = len(RESET_RE.findall(out)), "正文（已截断，可能少数）"

    # 哪些复位不算「环」：
    #   host          —— esptool 拨 DTR 造成的，烧录后必然出现
    #   DEEPSLEEP     —— 仅当档案声明了「按设计会深睡」时
    #
    # ★ 不能笼统排除整个 normal 类。上电复位（POWERON）重复出现
    # 说明板子在反复掉电，那是故障；而常驻固件出现深睡更是故障本身
    # （A5 那个 bug 就是悬空 ADC 让节点误判没电进了深睡）。
    _IGNORE = {"host"}
    seen = _bi.all_resets(out)
    live = [c for c in seen
            if c.get("指向") not in _IGNORE
            and not (SLEEPS_BY_DESIGN and c.get("复位原因") == "DEEPSLEEP_RESET")]
    # 解不出码时（横幅被截断）退回纯计数，并在证据里说明
    reset_loop = n_rst >= RESET_LOOP_MIN and (bool(live) or not seen)

    checks["②无复位环"] = not reset_loop
    if reset_loop:
        codes = "、".join(c.get("复位原因", "?") for c in seen) or "（正文里没解出复位码）"
        return Judgment(Verdict.AUTO_FIX,
                        f"异常复位环（rst×{n_rst}，来源：{rst_src}）",
                        {**checks, "rst次数": n_rst, "计数口径": rst_src,
                         "解出的复位码": codes},
                        fix_hint=f"板子在反复重启（rst 出现 {n_rst} 次，"
                                 f"解出的复位原因：{codes}）。"
                                 f"常见原因：看门狗超时、栈溢出、setup 里 panic。"
                                 f"串口输出：\n{out[-3000:]}")

    # ★ 条件③半：不许出现的标记（fail_markers）
    #
    # 这条以前只存在于档案的 notes 里 —— 自由文本，没人读。
    # 「⚠ sensor task stalled」在串口里刷了一整屏，四条判据一条都没碰到它，
    # 于是代码判 PASS、闭环成功结束、模型根本没被叫醒。
    # 不是模型没发现，是【没有人问过它】。
    bad = [m for m in _T.fail_markers if m in out]
    checks["③半无失败标记"] = not bad
    if bad:
        return Judgment(
            Verdict.AUTO_FIX,
            f"串口里出现了不该出现的标记：{bad}",
            checks,
            fix_hint=(f"固件打出了 {bad}，这在档案里被声明为失败条件。"
                      "先确认是被测逻辑真的出了问题，还是【打这条日志的判据本身写错了】"
                      "—— 两者的修法完全相反。"))

    # 条件③：期望关键字齐全
    missing = [k for k in EXPECT_KEYWORDS if k not in out]
    checks["③期望关键字"] = not missing
    if missing:
        return Judgment(Verdict.AUTO_FIX,
                        f"缺少期望关键字 {missing}",
                        {**checks, "缺少": missing},
                        fix_hint=f"串口输出里没有 {missing}。test_spec 要求启动后至少"
                                 f"出现一次。请检查 sketch.ino 是否打印了它。"
                                 f"当前输出：\n{out[-2000:]}")

    # ★ 条件④的【通用分支】（2026-09-20 补）
    #
    # 下面那一大段原本写死了 avg / min / max / n —— 那是自带占位固件的
    # 输出格式。B8 把 stats_re 和 numeric_checks 做成了可换的档案字段，
    # 但这段代码没跟着改，于是换到 starved-tasks 之后直接 KeyError：
    # 我给它写的两条数值判据【从来没被执行过】。
    # （真实运行都停在更早的阶段，所以这个 bug 一直没炸出来。）
    #
    # 通用约定：numeric_checks 里形如 "<组名>_min" / "<组名>_max" 的键，
    # 对应 stats_re 里同名的命名捕获组。档案只要遵守这个约定就能被判，
    # 不必再改判定层的代码。
    #
    # 带 avg_range 的走老路径（占位固件的 test_spec 语义，含 NaN/恒零归因）。
    if STATS_RE is not None and "avg_range" not in NUMERIC:
        gen = {k: v for k, v in NUMERIC.items()
               if k.endswith(("_min", "_max"))}
        if gen:
            rows = [m.groupdict() for m in STATS_RE.finditer(out)]
            if not rows:
                checks["④数值范围"] = False
                return Judgment(Verdict.AUTO_FIX,
                                "关键字齐全但 stats_re 解析不出数值（输出格式与档案契约不符）",
                                checks,
                                fix_hint=f"档案的 stats_re 匹配不上串口内容。"
                                         f"当前输出：\n{out[-1500:]}")
            worst: list[str] = []
            last = rows[-1]
            for key, limit in gen.items():
                grp, _, kind = key.rpartition("_")
                if grp not in last or last[grp] is None:
                    continue                    # 档案声明了但这轮没抓到，跳过而不是报错
                try:
                    v = float(last[grp])
                except (TypeError, ValueError):
                    continue
                if kind == "min" and v < limit:
                    worst.append(f"{grp}={v:.0f} < 下限 {limit}")
                elif kind == "max" and v > limit:
                    worst.append(f"{grp}={v:.0f} > 上限 {limit}")
            checks["④数值范围"] = not worst
            if worst:
                return Judgment(Verdict.AUTO_FIX,
                                f"数值越界：{'；'.join(worst)}", checks,
                                fix_hint=f"档案声明的数值判据未满足：{'；'.join(worst)}。"
                                         f"最近一行：{last}")
            return Judgment(Verdict.PASS, "四条判据全部满足", checks)

    # 条件④：数值范围 —— test_spec「当前测试目标」里定义的三条
    nums = [m.groupdict() for m in STATS_RE.finditer(out)]
    if not nums:
        checks["④数值范围"] = False
        return Judgment(Verdict.AUTO_FIX,
                        "有期望关键字但解析不出数值（输出格式与档案的 stats_re 不符）",
                        checks,
                        # 不写死 "STATS" —— 那是占位固件的输出格式。
                        # 直接把档案声明的正则贴给模型，比任何转述都准。
                        fix_hint=f"串口里的数值行格式与档案声明的不符。档案要求匹配："
                                 f"{STATS_RE.pattern if STATS_RE else '（未声明）'}\n"
                                 f"当前输出：\n{out[-1500:]}")

    bad: list[str] = []
    last = nums[-1]
    try:
        avg = float(last["avg"]); lo = float(last["min"]); hi = float(last["max"])
        n = int(last["n"])
    except ValueError:
        return Judgment(Verdict.ASK_HUMAN,
                        "数值无法解析（test_spec: 读数异常疑似硬件问题，必须问人）",
                        {**checks, "原始": last})

    # NaN 要单独挡：float("nan") 不抛异常，而 NaN 的任何比较都是 False，
    # 不特判的话会被后面的范围检查误判成「超出范围 → 可自动修复」。
    # 按 test_spec，读数恒 0/NaN 属于「疑似接线问题，非代码可修」→ 必须问人。
    import math
    # ★ 归因模糊的情况：读数恒 0 / NaN
    #
    # test_spec 说这「疑似接线问题，必须问用户」。但评测（r01 空指针）暴露了一个
    # 反例：注入空指针写入后，ESP32-S3 把非法写默默吞掉、不报 Guru Meditation，
    # 结果只是数据变成 0 —— 串口现象和「传感器坏了」【一模一样】。
    #
    # 判定层在这里无法可靠归因（代码写坏了数据 vs 硬件真的坏了），
    # 所以不再一口咬定 ASK_HUMAN，而是交给【诊断节点】去决定：
    # 它可以选「再采数据」确认、「查文档」、或读代码后判断是不是自己写坏的。
    # 只有诊断节点也判断不是代码问题时，才升级给人。
    #
    # 这是评测驱动出来的修正：判定层负责【事实】，归因交给诊断层。
    ambiguous = None
    if any(math.isnan(x) for x in (avg, lo, hi)):
        ambiguous = "读数为 NaN"
    elif avg == 0.0 and lo == 0.0 and hi == 0.0 and len(nums) >= 3:
        ambiguous = f"读数持续恒为 0（{len(nums)} 个样本）"
    if ambiguous:
        checks["④数值范围"] = False
        return Judgment(Verdict.AUTO_FIX,
                        f"{ambiguous} —— 归因不明：可能是代码把数据写坏了，"
                        f"也可能是传感器/接线故障，交由诊断环节判断",
                        {**checks, "最后一条数值行": last, "样本数": len(nums)},
                        fix_hint=f"{ambiguous}。\n\n"
                                 f"注意：这【可能不是】代码问题。如果你检查 sketch.ino 后认为"
                                 f"读取逻辑本身没问题（比如 readSample() 正常调用了传感器 API），"
                                 f"那就应该判断为硬件/接线故障并升级给人，不要硬改代码。\n\n"
                                 f"如果你发现代码里有会破坏数据的地方（野指针写入、越界写、"
                                 f"把返回值改成了常量），那就是代码问题，修它。\n\n"
                                 f"串口输出：\n{out[-2000:]}")

    if not (AVG_RANGE[0] <= avg <= AVG_RANGE[1]):
        bad.append(f"avg={avg} 超出 {AVG_RANGE}")
    if not (lo <= avg <= hi):
        bad.append(f"统计不自洽：min={lo} avg={avg} max={hi}")
    # ★ 评测 r05（越界读）暴露的漏洞：越界确实读到了垃圾（min=0.01），
    # 但 [0,85] 区间太宽放过了它。芯片温度在一个采集窗口内不可能剧烈波动，
    # 极差过大说明读到了不属于这个数组的内存。
    if hi - lo > SPREAD_MAX:
        bad.append(f"窗口内极差过大：max-min={hi-lo:.2f} > {SPREAD_MAX}"
                   f"（芯片温度不可能这样跳，疑似读到越界内存）")
    if n != WINDOW_TARGET and len(nums) >= WINDOW_TARGET:
        bad.append(f"窗口未填满：跑了 {len(nums)} 轮 n 仍为 {n}（应达 {WINDOW_TARGET}）")

    checks["④数值范围"] = not bad
    if bad:
        return Judgment(Verdict.AUTO_FIX,
                        f"数值判定失败：{'；'.join(bad)}",
                        {**checks, "最后一条数值行": last},
                        fix_hint=f"统计输出的数值不对：{'；'.join(bad)}。"
                                 f"请检查 sketch.ino 里的 push()/stats() 逻辑。"
                                 f"串口输出：\n{out[-2000:]}")

    return Judgment(Verdict.PASS, "PASS：test_spec 四条件全部满足",
                    {**checks, "最后一条数值行": last})


def check_decision_budget(n: int) -> bool:
    """诊断决策的总预算用完了吗。

    ★ 端到端测试（tests/test_graph_e2e.py）抓出来的活性 bug。

    原来的终止条件只数【修复轮次】。但诊断节点有五个动作，其中
    「重烧一次」「再采数据」「查文档」都【不增加修复轮次】——
    一个总选「重烧一次」的模型会让闭环这样空转：

        烧录成功 → 串口不过 → 诊断 → 重烧一次 → 烧录成功 → 串口不过 → …

    `fix_round` 不涨、`flash_retry` 也不涨（因为烧录是成功的），
    所有终止条件都不触发，最后只能靠 LangGraph 的 recursion_limit 兜底。
    看门狗兜住了，但那是最后一道防线，不该拿它当终止条件——
    而且它报的错是「递归超限」，完全看不出发生了什么。

    所以再加一道：**决策总次数**。不管选的是哪个动作都计数。
    这才真正闭合了「终止条件全在代码里，模型绕不过」这句话。
    """
    return n >= MAX_DECISIONS


def check_flash_retry_limit(fail_count: int) -> bool:
    """连接类烧录重试到顶了吗。

    参数是【已失败次数】，不是已重试次数——端到端测试抓出来的语义混淆：
    原来写 `n >= MAX_FLASH_RETRY`，第一次失败就把计数器加到 1，
    于是 MAX_FLASH_RETRY=2 实际只给了【1 次】重试。名字和行为对不上。

    现在是：失败 1 次→重试，失败 2 次→重试，失败 3 次→停。
    共 3 次尝试 = 1 次首发 + MAX_FLASH_RETRY 次重试。
    """
    return fail_count > MAX_FLASH_RETRY


def check_round_limit(fix_round: int) -> Judgment | None:
    """连续 N 轮修复仍不过 → 必须停下问用户（test_spec 规则）。"""
    if fix_round >= MAX_FIX_ROUNDS:
        return Judgment(Verdict.ASK_HUMAN,
                        f"连续 {fix_round} 轮修复后仍未通过（test_spec: 必须停下问用户）",
                        {"已修复轮次": fix_round, "上限": MAX_FIX_ROUNDS})
    return None
