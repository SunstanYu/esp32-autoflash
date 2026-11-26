"""ESP32 固件调试闭环的 LangGraph 状态机。

【这个文件是重写的核心：控制流从模型手里拿回到了代码里】

旧架构（Claude Agent SDK）：
    while True:
        done = await run_turn(...)       # 模型自己决定调什么、循环几次
        if done: break                   # 靠模型吐 "AGENT_DONE: PASS" 才停
    问题：终止条件交给了模型。它忘了吐标记 / 判断错了，循环就失控。
         每轮发生了什么埋在对话文本里，评测只能靠抠字符串。

新架构：
    status → compile →(判定)→ flash →(判定)→ read_serial →(判定)→ 修复 → 回 compile
                                                            ↘ PASS → END
                                                            ↘ 问人 → END
    · 每个节点是确定性代码，只有【修复】节点调模型
    · 终止条件写死在条件边里：PASS / 必须问人 / 轮次上限 / 预算上限
    · recursion_limit 是最后的看门狗
    · 每轮的结构化记录累积进 State → 评测直接读，不用解析文本
"""
from __future__ import annotations

import functools
import operator
import os
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

import forensics as _forensics
import json
import judge
import review as _rv
from judge import Verdict
from mcp_tools import EmbeddedMCP


class S(TypedDict, total=False):
    """闭环状态。

    两类字段，区别很重要：
      · 快照型（后写覆盖）：当前这一轮的结果
      · 累积型（Annotated[list, operator.add]）：跨轮历史，评测要的就是它
    """
    # --- 快照型：当前轮 ---
    status: dict                 # status 工具返回
    compile_result: dict
    flash_result: dict
    serial_result: dict
    verdict: str                 # 当前判定 Verdict.value
    # ★ 2026-09-20 补声明。原先 n_read_serial 写它、n_diagnose 读它，
    # 但【S 里没有】—— langgraph 对未声明 channel 的处理是静默丢弃
    # （只在日志留一行 wrote to unknown channel）。
    # 后果：诊断节点 prompt 的 {details} 槽位一直是 {}，
    # 判定的六条 checks 从没到过模型眼前。308 条断言一条都没抓到，
    # 直到写了 tests/test_state_contract.py。
    verdict_details: dict        # 判定的逐条 checks，喂给诊断节点
    reason: str                  # 判定依据
    fix_hint: str                # 给修复节点的线索
    fix_round: int               # 已修复轮次
    flash_fail: int              # 连接类烧录【已失败几次】（不是重试次数，见 judge_flash）
    infra_error: str             # 非空 = 跑测试这套东西自己坏了（鉴权/配额/网络）
    human_todo: dict             # ASK_HUMAN 时给人的结构化待办
    human_retry: int             # 人工干预后重试了几次（防止无限等下去）
    human_resume: str            # 人做完之后从哪个节点继续
    run_id: str                  # 本次运行标识
    review: dict                 # PASS 复审的结果（不影响 outcome）
    forensics_request: list      # 诊断节点申请的板子取证（在终止路径上才执行）
    # ★ 累积型：模型选「问人」时人给的回答。
    # 必须累积不能覆盖 —— 一次跑里可以问好几个不同的问题，
    # 后一个答案覆盖掉前一个，等于让模型忘掉刚问到的事实。
    human_answers: Annotated[list, operator.add]
    forensics_result: dict       # 取证结果（跨轮累计，会喂回给模型）
    board_offline: bool          # 破坏性取证把应用停了，下一跳必须重烧

    # --- 决策相关（agent 自主性所在）---
    action: str                  # 诊断节点选的动作
    action_why: str              # 选它的理由
    action_note: str             # 给执行节点的补充
    serial_duration: int         # 「再采数据」可以调长采集时间
    doc_answer: str              # 「查文档」的检索结果
    doc_lookups: int             # 已经查了几次文档（防 ReAct 回边无限绕）
    doc_tried: Annotated[list, operator.add]   # 查过哪些 query、各自最高分

    # --- 累积型：跨轮历史（评测的数据源）---
    rounds: Annotated[list, operator.add]     # 每轮一条结构化记录
    decisions: Annotated[list, operator.add]  # 每次诊断决策，评测「决策质量」用
    # ★ 2026-11-22：节点路径。每进一个节点追加一条。
    #
    # 【为什么 rounds/decisions 不够】那两个记的是「发生了什么结果」，
    # 不是「走了哪条路」。想从它们反推路径必然有猜的成分：
    #   · 「读串口」和「再采数据」在 build() 里是【同一个函数】n_read_serial，
    #     结果里留不下区别
    #   · 「取证」「等人」「查文档」的回边在 rounds/decisions 里没有痕迹
    # 看板要在流程图上高亮当前节点，猜出来的路径等于让页面编故事。
    # 所以路径【记下来】，不反推。
    trace: Annotated[list, operator.add]

    # --- 终态 ---
    outcome: str                 # PASS / ASK_HUMAN / LIMIT
    final_message: str


# mcp 连接由 run.py 建好后注入（整个闭环共用一条，预算/串口锁是 server 侧状态）
_mcp: EmbeddedMCP | None = None


def bind(mcp: EmbeddedMCP) -> None:
    global _mcp
    _mcp = mcp


def _log(msg: str) -> None:
    print(msg, flush=True)


# ─────────────────────────────── 节点
async def n_status(s: S) -> dict:
    _log("\n[status] 看板子和预算…")
    r = await _mcp.status()
    _log(f"   预算 {r.get('烧录预算')} | 串口 {r.get('串口占用')} | "
         f"需人工下载模式={r.get('需要人工进下载模式')}")
    return {"status": r}


async def n_compile(s: S) -> dict:
    _log(f"\n[compile] 第 {s.get('fix_round', 0)} 轮…")
    r = await _mcp.compile()
    j = judge.judge_compile(r)
    _log(f"   {j.reason}")
    return {"compile_result": r, "verdict": j.verdict.value,
            "reason": j.reason, "fix_hint": j.fix_hint,
            "human_todo": j.human_todo}


async def n_flash(s: S) -> dict:
    fails = s.get("flash_fail", 0)
    # 重试前先把板子从崩溃重启环里拽出来。用 nudge 不用 recover——
    # recover 会把 sketch 还原成 golden，那会抹掉 agent 刚做的修复。
    if fails:
        import recover_board
        _log(f"\n[flash] 第 {fails} 次失败后重试，先把板子拽回可连状态…")
        recover_board.nudge(quiet=False)

    reason = f"第 {s.get('fix_round', 0)+1} 轮自动闭环：编译通过，烧录验证本轮改动"
    _log("\n[flash] 烧录…")
    r = await _mcp.flash(reason)
    j = judge.judge_flash(r)
    _log(f"   {j.reason}")
    out: dict = {"flash_result": r, "verdict": j.verdict.value,
                 "reason": j.reason, "fix_hint": j.fix_hint,
                 "human_todo": j.human_todo}
    if r.get("烧录结果") != "成功":
        # ★ 烧录失败时也要落一条记录。原来只有 n_read_serial 写 rounds，
        # 烧录一失败就跳过读串口，这一轮在评测数据里直接【消失】——
        # 第三轮排查 c04/r06 时就是因为这个，rounds 里全是 None。
        #
        # ★ 2026-09-21：但【拒绝】不该算进 flash_fail。
        # judge_flash 费了老大劲把两类分开（拒绝 vs 连接类瞬态失败），
        # 这里却一刀切地加计数，等于把区分又抹平了。两处后果：
        #   · flash_fail 是 MAX_FLASH_RETRY 的计数器 —— 一次预算耗尽
        #     会吃掉后面真·瞬态失败应得的那次重试
        #   · 下一次进 n_flash 时 `if fails:` 会调 nudge 复位板子。
        #     为「预算耗尽」去物理复位板子，既没用又会打断正在跑的应用
        # 判据用 judge_flash 已经得出的结论，不要在这里重新判一遍。
        retryable = j.verdict == Verdict.AUTO_FIX
        if retryable:
            out["flash_fail"] = fails + 1
        out["rounds"] = [{"round": s.get("fix_round", 0),
                          "compile": (s.get("compile_result") or {}).get("编译结果"),
                          "flash": "失败",
                          "flash_fail": fails + (1 if retryable else 0),
                          "verdict": j.verdict.value,
                          "reason": j.reason,
                          "checks": j.details}]
    return out


def _default_serial_s() -> int:
    """读串口的默认采集秒数，来自档案的 serial_read_s。

    ★ 2026-10-18。原来是两处写死的 `or 10`（这里和下面「再采数据」的翻倍起点）。
    starved-logger 的 `[BAT]` 在唤醒 20 s 后才打印，10 s 窗口永远看不到判据行。
    getattr 兜底 10：档案字段缺了也和改动前逐字等价。
    运行时读 target.current()，不在 import 时冻结 —— 测试切档案能直接生效。
    """
    import target as _tgt
    return int(getattr(_tgt.current(), "serial_read_s", 10))


async def n_read_serial(s: S) -> dict:
    _log("\n[read_serial] 立刻读串口（抓启动日志）…")
    dur = int(s.get("serial_duration") or _default_serial_s())
    r = await _mcp.read_serial(duration=dur)
    # 把编译产物路径传给判定层 —— backtrace 解析需要 .elf
    # ★ B1：把端口和 .elf 一并传下去 —— 串口拿不到 backtrace 时，
    # 判定层会改从 flash 的 coredump 分区取证（见 judge.judge_serial）。
    build_path = (s.get("compile_result") or {}).get("构建产物")
    elf = None
    if build_path:
        try:
            import backtrace as _bt
            elf = _bt.find_elf(build_path)
        except Exception:
            pass
    port = (r.get("端口") or (s.get("flash_result") or {}).get("端口"))

    # ★ 串口空的时候，先回头再查一次 status：烧录后板子有没有换成应用 VID。
    # 开头那次 status 是烧录【之前】的，回答不了「应用跑起来没有」。
    board_desc = None
    if not (r.get("行数") or 0):
        try:
            st = await _mcp.status()
            board_desc = st.get("检测到的板子")
        except Exception:
            pass                       # 查不到就退回原来的判法，不因此失败

    import target as _tgt
    j = judge.judge_serial(r, s.get("fix_round", 0),
                           build_path=build_path,
                           coredump_port=port, coredump_elf=elf,
                           board_desc=board_desc,
                           board_reenumerates=getattr(
                               _tgt.current(), "reenumerates_after_flash", True))
    _raw = r.get("输出", "") or ""
    MAX_KEEP = 200_000

    # ★ 基线差分：把「没人预先想到要检查」的变化挑出来。
    # 它【不改判定】—— 只产出警告。判定必须保持确定可复现，
    # 否则评测那 30 条用例的修复率会变成噪声。
    # 差分的作用是把值得固化成 fail_markers 的东西送到人眼前。
    _log(f"   行数={r.get('行数')} → {j.reason}")

    # ★ PASS 复审：代码判过了，再让模型读一遍全文。
    #
    # 代码判据只能判【你事先想到的东西】。2026-09-20 实测踩到这个代价：
    # `⚠ sensor task stalled` 刷了一整屏，四条判据一条都没碰到它，
    # 于是判 PASS、闭环成功结束、模型根本没被叫醒。
    #
    # 复审【不改 outcome】—— 判定仍是代码给的，评测的修复率必须可复现。
    # 模型的意见单独记一份。两者不一致时，那本身就是最值得看的信号：
    # 说明判据该补了。
    review_out: dict = {}
    if j.verdict == judge.Verdict.PASS and _rv.enabled():
        review_out = await _rv.review(_raw, j.details, log=_log)
        if review_out:
            if review_out.get("同意"):
                _log(f"   复审：无异议 —— {review_out.get('说明','')}")
            else:
                _log("   ⚠ 复审有异议（不改判定，但值得你看一眼）：")
                for it in review_out.get("问题", []):
                    _log(f"      · {it}")
                if review_out.get("说明"):
                    _log(f"      {review_out['说明']}")
    # 这一轮走完了，落一条结构化记录（评测数据源）
    # ★ 原始串口必须留档（2026-09-20 补）
    #
    # 之前这里只记行数和一串 true/false。问题在跑完 a8-tasks-4 之后才显形：
    # 判定说「四条判据全部满足」，但【固件到底打了什么，记录里一个字都没有】。
    #
    # 三个后果：
    #   · 判错了没法复查 —— 只能重跑一次，而重跑要重新烧录
    #   · 判据改进之后，没法拿历史运行回溯重判
    #   · 基线差分根本没法做 —— 那个功能的前提就是存着历史输出
    #
    # 一次采集通常几 KB，留档的代价可以忽略；丢掉证据的代价是重跑硬件。
    record = {
        "round": s.get("fix_round", 0),
        "compile": s.get("compile_result", {}).get("编译结果"),
        "flash": s.get("flash_result", {}).get("烧录结果"),
        "serial_lines": r.get("行数"),
        "serial": _raw[-MAX_KEEP:],          # 超长只留尾部——启动横幅在头部时会丢，
        "serial_truncated": len(_raw) > MAX_KEEP,   # 所以显式标注截断过
        "verdict": j.verdict.value,
        "reason": j.reason,
        "checks": j.details,
        "review": review_out or None,
    }
    return {"serial_result": r, "verdict": j.verdict.value, "reason": j.reason,
            "fix_hint": j.fix_hint, "verdict_details": j.details, "rounds": [record],
            "human_todo": j.human_todo, "review": review_out}


# ─────────────────────────────── 查板子（第六个动作）
#
# 把「观察板子本身」变成闭环里可以【反复调用】的一步，而不是只在终止路径上
# 做一次。前五个动作里模型能取新信息的只有「再采数据」和「查文档」，
# 两者都不看板子 —— 于是它只能在「源码 + 串口」两头打转，
# 中间「二进制 → flash → bootloader 选分区 → CPU 执行」全靠假定。
#
# 以前不敢给，是因为破坏性取证会停掉运行中的应用，而实测
# --after hard-reset 救不回来。现在敢了，因为发现【它可恢复，只是靠重烧】：
# a8-tasks-4 实测板子停在下载模式时烧录照样成功，烧完就回到运行态。
#
# 所以取证之后自动接一次烧录。代价是一次烧录预算，这个代价写进了
# 给模型的动作说明里，由它自己权衡。


async def n_probe(s: S) -> dict:
    want = list(s.get("forensics_request") or []) or ["board_identity"]
    port = ((s.get("serial_result") or {}).get("端口")
            or (s.get("flash_result") or {}).get("端口"))
    build = (s.get("compile_result") or {}).get("构建产物")
    bin_path = None
    if build:
        import glob as _g
        c = _g.glob(os.path.join(build, "*.ino.bin"))
        bin_path = c[0] if c else None

    _log(f"\n[查板子] {want}")
    got = _forensics.run(want, port=port, build_bin=bin_path, log=_log)
    for k, v in got.items():
        concl = (v or {}).get("结论") or json.dumps(v, ensure_ascii=False)[:220]
        _log(f"   {k}：{concl}")

    # 破坏性取证把芯片留在了下载模式，必须重烧才能回到运行态。
    # 这个标记决定下一跳，见 after_probe。
    broke = bool(_forensics.destructive(want))
    if broke:
        _log("   （已停掉运行中的应用，接下来重烧一次恢复）")

    return {"forensics_result": {**(s.get("forensics_result") or {}), **got},
            "forensics_request": [],          # 申请已消费，避免下一轮重复执行
            "board_offline": broke}


def after_probe(s: S) -> str:
    # 只查了免费项 → 板子没被动过，直接回诊断继续判断
    # 查了破坏性的 → 先重烧把应用弄回来，再走正常的读串口→判定
    return "烧录" if s.get("board_offline") else "诊断"


async def n_diagnose(s: S) -> dict:
    """★ 诊断决策节点：让模型决定下一步做什么。

    这是整个闭环里 agent 自主性的所在。它【不执行】任何动作，只做决策；
    执行由下面各个节点完成——这样每个动作都还在代码的掌控下。
    """
    import diagnose
    rnd = s.get("fix_round", 0)
    d = await diagnose.decide(
        fix_round=rnd, max_rounds=judge.MAX_FIX_ROUNDS,
        reason=s.get("reason", ""), details=s.get("verdict_details", {}),
        fix_hint=s.get("fix_hint", ""), history=s.get("decisions", []),
        # ★ rounds 带着【实际改了什么】和【改完结果如何】。
        # 不带的话模型只知道自己选过「改代码」，不知道改了哪里、为什么没用。
        rounds=s.get("rounds", []),
        # ★ 把已经查到的板子信息喂回去。不喂的话模型看不到自己申请的结果，
        # 会一遍遍重复申请同一项，白烧预算。
        forensics_seen=s.get("forensics_result"),
        answers=s.get("human_answers"),
        # ★ 查文档的历史。不带的话模型会用【同一个 query】再查一遍 ——
        # ReAct 回边就退化成死循环，只能靠预算硬停。
        docs_tried=s.get("doc_tried"),
        log=_log)
    ret = {"action": d.action, "action_why": d.why, "action_note": d.note,
           "decisions": [{"round": rnd, "action": d.action, "why": d.why,
                          "reason_seen": s.get("reason", ""),
                          "question": d.question,
                          "forensics": d.forensics}]}
    if d.forensics:
        ret["forensics_request"] = list(dict.fromkeys(d.forensics))

    # ★ 「问人」时，待办由【模型】写，不是判定层。
    # 这是它唯一能把「我不知道什么」说出口的地方。
    if d.action == "问人":
        q = (d.question or d.why or "").strip()
        ret.update({
            "verdict": Verdict.ASK_HUMAN.value,
            "reason": f"模型有一个问题：{q[:160]}" if q else "模型选择问人但没写问题",
            "human_todo": {"动作": q or "（模型没写具体问题）",
                           "为什么": d.why,
                           "做完之后": "读串口",
                           "是提问": True},
        })

    # ★ 2026-09-20 接上。S 里一直声明着 serial_duration、n_read_serial 也一直
    # 在读，但【全仓库没有任何一处写它】——「再采数据可以调长采集时间」
    # 这个功能从来没接通过，每次都是默认 10 秒。
    # 模型选「再采数据」的理由通常就是「输出可能被截断」，而它恰恰调不长。
    if d.action == "再采数据":
        cur = int(s.get("serial_duration") or _default_serial_s())
        ret["serial_duration"] = min(cur * 2, 60)   # 翻倍，上限 60s
        _log(f"    [再采数据] 采集时长 {cur}s → {ret['serial_duration']}s")
    if d.infra_error:
        ret.update({"infra_error": d.infra_error,
                    "verdict": Verdict.ASK_HUMAN.value,
                    "reason": f"基础设施失败（不是 agent 的问题）：{d.infra_error[:160]}"})
    return ret


async def n_lookup_docs(s: S) -> dict:
    """查文档节点：检索 ESP-IDF / ESP32-S3 手册。"""
    import docs_rag
    q = s.get("action_note") or s.get("reason", "")
    _log(f"\n[查文档] 检索：{q[:60]}")
    ans = await docs_rag.lookup(q, context=s.get("fix_hint", ""))
    n = s.get("doc_lookups", 0) + 1
    _log(f"   命中 {ans['命中数']} 段，最高分 {ans.get('最高分')}"
         f"{'（疑似手册里没这东西）' if ans.get('疑似没有') else ''}")
    return {"doc_answer": ans["摘要"], "doc_lookups": n,
            "doc_tried": [{"query": ans.get("检索用查询", q),
                           "最高分": ans.get("最高分"),
                           "疑似没有": ans.get("疑似没有")}],
            "rounds": [{"round": s.get("fix_round", 0), "查文档": ans}]}


async def n_fix(s: S) -> dict:
    """唯一调模型的节点。"""
    import fixer
    rnd = s.get("fix_round", 0)
    _log(f"\n[修复] 第 {rnd+1} 次改代码（模型只有 Read/Edit）…")
    hint = s.get("fix_hint", "")
    if s.get("doc_answer"):
        hint += f"\n\n【文档检索结果，供参考】\n{s['doc_answer']}"
    if s.get("action_note"):
        hint += f"\n\n【诊断环节的补充说明】\n{s['action_note']}"
    # ★ 把工作记忆一并给它。以前 fixer 只有一个 hint 字符串，
    # 是整个闭环里记忆最少的节点 —— 而它偏偏是唯一会改源码的那个。
    import memory as _memory
    out = await fixer.fix(hint, memory_block=_memory.working_memory(s), log=_log)
    _log(f"   改了 {len(out['edits'])} 处")
    ret = {"fix_round": rnd + 1, "rounds": [{"round": rnd, "fix": out}]}
    # ★ 基础设施失败当场停：鉴权过期/配额耗尽/连不上，再跑多少轮都是 0 处改动，
    # 而且会被记成「agent 没修好」，污染评测数字。
    if out.get("基础设施失败"):
        ret.update({"infra_error": out["基础设施失败"],
                    "verdict": Verdict.ASK_HUMAN.value,
                    "reason": f"基础设施失败（不是 agent 的问题）：{out['基础设施失败'][:160]}"})
    return ret


# ─────────────────────────────── 等人
#
# 【为什么要有这个节点】
# 原先 ASK_HUMAN 就是结束进程。但今天实测遇到的几次「人工介入」，
# 本质都是【一个五秒钟的物理动作】——按一下 RESET。
# 固件没问题、烧录没问题，只差芯片离开下载模式。
# 直接退出意味着人做完动作还得从头再跑一遍整个闭环，
# 而重跑会重新编译、重新烧录，白吃一次烧录预算。
#
# 【为什么重试入口是「读串口」而不是「编译」】
# 这类待办不改变任何代码，也不改变 flash 里的内容。
# 唯一变化的是板子的运行状态，所以回到读串口就够了。

HUMAN_WAIT_TIMEOUT_S = 600          # 10 分钟。无人值守时不能僵在这
MAX_HUMAN_RETRY = 3


def _interactive() -> bool:
    """评测批跑必须跳过等待 —— 否则 30 条用例会被第一个卡住的堵死。"""
    import sys as _s
    if os.environ.get("ESP32_AUTOFLASH_INTERACTIVE") == "0":
        return False
    return _s.stdin.isatty()


def _ask_human(todo: dict) -> bool:
    """把待办打出来并等人。回 True 表示「做完了，继续」。"""
    import select
    import sys as _s

    _log("\n" + "─" * 58)
    _log(f"⏸ 需要你做一件事：{todo.get('动作', '(未说明)')}")
    _log(f"   为什么：{todo.get('为什么', '')}")
    _log(f"   做完之后：回到【{todo.get('做完之后', '读串口')}】继续，不重新烧录")
    _log(f"   [回车 = 做完了 / q = 放弃 / {HUMAN_WAIT_TIMEOUT_S // 60} 分钟无输入自动放弃]")
    _log("─" * 58)

    ready, _, _ = select.select([_s.stdin], [], [], HUMAN_WAIT_TIMEOUT_S)
    if not ready:
        _log(f"   （等待超过 {HUMAN_WAIT_TIMEOUT_S // 60} 分钟，自动收摊）")
        return False
    return _s.stdin.readline().strip().lower() not in ("q", "quit", "n", "no")


def _ask_question(todo: dict) -> str:
    """模型自己答不了、要问人的那个问题。

    和 _ask_human 的区别在返回值：那边只要知道「做完了没」（bool），
    这边要的是【内容】。回空串 = 人没答上来或不想答，按「没拿到」处理，
    不要把空串当成一个答案喂回模型。
    """
    import select
    import sys as _s

    _log("\n" + "─" * 58)
    _log(f"❓ agent 有一个它自己答不了的问题：")
    _log(f"   {todo.get('动作', '(模型没写具体问题)')}")
    _log(f"   它为什么要问：{todo.get('为什么', '')}")
    _log(f"   [直接打字回答 / 空行或 q = 我也说不好，别等了"
         f" / {HUMAN_WAIT_TIMEOUT_S // 60} 分钟无输入自动放弃]")
    _log("─" * 58)

    ready, _, _ = select.select([_s.stdin], [], [], HUMAN_WAIT_TIMEOUT_S)
    if not ready:
        _log(f"   （等待超过 {HUMAN_WAIT_TIMEOUT_S // 60} 分钟，自动收摊）")
        return ""
    ans = _s.stdin.readline().strip()
    return "" if ans.lower() in ("q", "quit", "n", "no") else ans


async def n_wait_human(s: S) -> dict:
    todo = dict(s.get("human_todo") or {})
    tried = s.get("human_retry", 0)

    # ★ 板子取证在这里做，不在闭环中途做。
    #
    # 这些取证要 esptool 进下载模式 = 停掉正在运行的应用。实测一次 8KB 读取
    # 就能把应用干掉，而且复位救不回来。放在中途做，后面几轮读到的全是空串口，
    # 然后 agent 开始「修」一个不存在的问题 —— 那正是 2026-09-20 白烧三轮
    # 那个剧本、由工具自己捅出来的版本。
    #
    # 到这一步这一跑本来就要结束了，破坏运行状态不再有代价。
    fx_out: dict = {}
    want = list(dict.fromkeys(["board_identity"] + list(s.get("forensics_request") or [])))
    if want and not s.get("forensics_result"):
        port = ((s.get("serial_result") or {}).get("端口")
                or (s.get("flash_result") or {}).get("端口"))
        build = (s.get("compile_result") or {}).get("构建产物")
        bin_path = None
        if build:
            import glob as _g
            c = _g.glob(os.path.join(build, "*.ino.bin"))
            bin_path = c[0] if c else None
        _log("\n[取证] 这一跑要结束了，顺手把说不清的那几环查实")
        fx_out = _forensics.run(want, port=port, build_bin=bin_path, log=_log)
        for k, v in fx_out.items():
            _log(f"   {k}: {json.dumps(v, ensure_ascii=False)[:300]}")
        # 破坏性取证做完，板子已经不在运行态了 —— 待办里必须说这件事，
        # 否则人按了 RESET 还纳闷「刚才不是好好的吗」。
        if _forensics.destructive(want):
            todo["动作"] = (todo.get("动作", "") +
                            "（注意：取证已把芯片带进下载模式，必须按 RESET 才能恢复运行）")

    base = {"forensics_result": fx_out} if fx_out else {}
    if not todo.get("做完之后"):
        return base                      # 没有可恢复的路径，直接收摊
    if tried >= MAX_HUMAN_RETRY:
        _log(f"\n（已经请你介入 {tried} 次仍未通过，不再等了）")
        return base
    if not _interactive():
        # 非交互（评测批跑 / CI）：不等待，直接收摊。
        # 但问题本身已经写进 decisions 的 question 字段了 ——
        # 「模型多久卡在一次『不知道意图』上」是评测想量的东西，
        # 而在这条路径上它是唯一的痕迹。
        head = "❓ agent 有问题" if todo.get("是提问") else "⏸ 需要人工"
        _log(f"\n{head}：{todo.get('动作')}（非交互模式，不等待）")
        return base

    # ★ 提问形态：拿到的是一句话，不是一个「做完了」。
    if todo.get("是提问"):
        ans = _ask_question(todo)
        if not ans:
            return base                  # 人也不知道 —— 那就真该收摊了
        return {**base, "human_retry": tried + 1,
                "human_resume": todo["做完之后"],
                "human_answers": [{"问": todo.get("动作", ""), "答": ans}]}

    if not _ask_human(todo):
        return base
    return {**base, "human_retry": tried + 1, "human_resume": todo["做完之后"]}


def after_wait_human(s: S) -> str:
    return s.get("human_resume") or "结束"


async def n_done(s: S) -> dict:
    v = s.get("verdict")
    if v == Verdict.PASS.value:
        msg = f"✅ PASS —— {s.get('reason')}"
        outcome = "PASS"
        # 复审的异议要跟着结论一起显示。
        # 它不改 outcome（评测靠 outcome 算修复率，必须可复现），
        # 但「代码说过了、模型说有问题」这件事本身就是最该被看到的 ——
        # 它意味着判据漏了东西。
        rv = s.get("review") or {}
        if rv and not rv.get("同意"):
            msg += "\n   ⚠ 模型复审有异议（判定未改，但建议核实）："
            for it in rv.get("问题", []):
                msg += f"\n      · {it}"
    elif s.get("infra_error"):
        msg = f"🔌 基础设施失败（非 agent 问题）—— {s.get('reason')}"
        outcome = "INFRA_ERROR"
    else:
        msg = f"⏸ 需要人工介入 —— {s.get('reason')}"
        outcome = "ASK_HUMAN"
        td = s.get("human_todo") or {}
        if td.get("动作"):
            msg += f"\n   → 你要做的：{td['动作']}"
        # 取证的【结论】要跟着报告一起给人 —— 原始 dict 没人愿意读，
        # 有用的是「板上跑的就是本地这份构建」这样一句话。
        for k, v in (s.get("forensics_result") or {}).items():
            concl = (v or {}).get("结论") or (v or {}).get("错误")
            if concl:
                msg += f"\n   [取证] {k}：{concl}"
    _log(f"\n=== 闭环结束：{msg} ===")
    return {"outcome": outcome, "final_message": msg}


# ─────────────────────────────── 条件边（终止条件全在这，写死）
def after_compile(s: S) -> str:
    if s.get("verdict") == Verdict.AUTO_FIX.value and \
            s.get("compile_result", {}).get("编译结果") == "成功":
        return "烧录"
    # 编译失败 → 先看硬性上限，再交给诊断（编译错多半直接改，
    # 但涉及 API 用法时模型可以选「查文档」）
    if judge.check_round_limit(s.get("fix_round", 0)):
        return "问人"
    return "诊断"


def after_flash(s: S) -> str:
    """烧录之后去哪。

    ★ 第三轮评测改的。原来一行：成功→读串口，否则→问人。
    于是 c04/r06 两个【代码已经改对了】的 case，被重烧那一下的连接失败
    判成「需要人工介入」——指标测到的是板子抖动，不是 agent 的判断力。

    现在分三岔：
      · 成功 → 读串口
      · 被拒绝（预算/锁/下载模式）→ 问人，重试没有意义
      · 连接类失败 → 进诊断，让模型决定是「重烧一次」还是别的
        （重试上限仍由代码强制，模型绕不过）
    """
    if s.get("flash_result", {}).get("烧录结果") == "成功":
        return "读串口"
    if s.get("verdict") == Verdict.ASK_HUMAN.value:
        return "问人"
    if judge.check_flash_retry_limit(s.get("flash_fail", 0)):
        return "问人"
    return "诊断"


def after_serial(s: S) -> str:
    """判定之后去哪。

    ★ 改动要点：AUTO_FIX 不再直奔「修复」，而是先进【诊断节点】让模型决定
    下一步。这就是从工作流变成 agent 的那一刀——失败有了多条出路。

    但注意：PASS 和 ASK_HUMAN 仍由代码直接决定，【不问模型】。
    模型只在「可以继续尝试」这个前提下，选择怎么继续。
    """
    v = s.get("verdict")
    if v == Verdict.PASS.value:
        return "结束"
    if v == Verdict.ASK_HUMAN.value:
        return "问人"
    # AUTO_FIX：先看硬性上限（代码强制，模型绕不过），再交给诊断
    if judge.check_round_limit(s.get("fix_round", 0)):
        return "问人"
    return "诊断"


def after_diagnose(s: S) -> str:
    """把模型选的动作派发到对应节点。

    动作空间是代码给的，模型只能从五个里选——它编不出新动作，
    也不能直接执行，执行永远由下面的节点做。
    """
    # ★ 总预算先查：不管模型选什么，决策次数用完就停。
    # 没有这一道的话，总选「重烧一次」可以无限空转（fix_round 不涨、
    # flash_retry 也不涨），只能靠 recursion_limit 兜底。
    if judge.check_decision_budget(len(s.get("decisions", []))):
        return "问人"
    action = s.get("action", "改代码")
    return {
        "查板子":   "取证",
        # ★ 2026-10-18 修：原来写的是 "等人"（节点名），而诊断的边映射里只有标签 "问人"
        # → 模型在预算内选「问人」时 LangGraph 抛 KeyError('等人')，整个 run 不落记录。
        # 路由函数一律返回【边映射的键】，由 build() 里的映射转到节点，和其他 after_* 一致。
        # 5c8227b 引入；sonnet 从没在预算内选过问人，haiku 第一次选就炸了。
        "问人":     "问人",
        "改代码":   "修复",
        "再采数据": "再采数据",
        "查文档":   "查文档",
        "重烧一次": "烧录",
        "升级给人": "问人",
    }.get(action, "修复")


def after_fix(s: S) -> str:
    """修完之后回去重编 —— 这就是闭环。

    唯一的例外是【基础设施失败】：鉴权过期 / 配额耗尽 / 连不上模型。
    那种情况再跑多少轮都是 0 处改动，只会白烧板子，还会被记成
    「agent 没修好」写进评测数字。当场停下，并在 outcome 里标明是
    基础设施问题，评测统计时可以整体剔除。
    """
    return "问人" if s.get("infra_error") else "编译"


def after_lookup(s: S) -> str:
    """查完文档就去修代码（带着检索结果）。

    infra_error 的处理和 after_fix 一致 —— 今天 docs_rag.lookup 把所有异常
    都吞成一句摘要、从不置 infra_error，所以这条分支【现在不可达】。
    留着是因为「不可达」靠的是另一个文件里的实现细节，没有任何地方保证它：
    哪天检索换成要鉴权的远端 embedder，鉴权一过期就会在这里
    白烧一轮修复，并且被记成「agent 没修好」。
    一行的代价，换掉一个只在换实现时才爆的坑。
    """
    if s.get("infra_error"):
        return "问人"

    # ★ ReAct 式回边（2026-10-06）：检索分数太低 → 回诊断，让模型【换个说法再查】
    #   或者判断「手册里本来就没有」而换个动作。
    #
    # 为什么要这条边：原来查完文档【只能去修复】，于是
    #     诊断 → 查文档 → 修复
    # 一条直路，模型没有机会说「这次没查到，我换个词再试」。
    # 而闭环最常问的恰恰是故障现象（q = s.get("reason")），
    # 实测「板子反复重启怎么排查」top1 只有 0.434 —— 手册压根不写这类，
    # 把 4 块低分内容塞进 fix_hint 比不给更糟，它会主动误导修复节点。
    #
    # 加了这条边之后，形状才是 ReAct：
    #     Thought  诊断的 why
    #     Action   五个动作（含再查一次文档，可带新 query）
    #     Observe  检索的最高分 + 已查过哪些 query
    #
    # ⚠️ 但【终止仍在代码手里】，和教科书 ReAct 的根本区别：
    #   · MAX_DOC_LOOKUPS 限制查文档次数
    #   · MAX_DECISIONS=8 限制决策总次数
    #   模型可以决定「再查一次」，但不能决定「一直查下去」。
    tried = s.get("doc_tried") or []
    poor = bool(tried) and tried[-1].get("疑似没有")
    if poor and s.get("doc_lookups", 0) < MAX_DOC_LOOKUPS:
        return "诊断"
    return "修复"


# 查文档最多几次。到顶就带着「没查到」去修复 ——
# 查不到文档不等于不能改代码，但要让修复节点知道别指望那几块低分内容。
MAX_DOC_LOOKUPS = 2


# 进 trace 的字段。只挑【展示要用且短】的 ——
# status / serial_result / doc_answer 这类大块【不进】：
# trace 是路径记录，不是状态快照，大块在 rounds 里已经有了。
#
# action / action_why 和 decisions[] 里的内容重复，这是【故意的】：
# 看板的卡片栈要能只读 trace 就自洽。前面做 decisions→rounds 的关联时
# 靠 reason_seen 做 join 只能命中 103/114，剩下 11 条挂不上 ——
# 重复几百字换掉一个会漏的 join，划算。
_TRACE_FIELDS = ("verdict", "reason", "action", "action_why", "action_note",
                 "outcome", "fix_round", "flash_fail", "infra_error", "board_offline")


def _traced(name: str, fn):
    """包一层，把「进了哪个节点、花了多久、写出了什么」追加进 trace。

    【为什么包在注册处，不改 11 个节点体】
    节点体里加一行等于 11 处重复，而且以后新增节点很容易忘。
    包在 build() 里只有一个地方，新节点注册时自然就带上了。

    【这一层顺带解决了一个歧义】
    build() 里 "读串口" 和 "再采数据" 注册的是【同一个函数】n_read_serial。
    节点体自己不知道它这次是以哪个身份被调用的，但注册处知道 ——
    name 是在这里传进来的，所以 trace 里两者可区分。

    返回值用 {**out, "trace": [...]} 合并：out 是节点原本的返回，
    一个键都不动；trace 是 Annotated[list, operator.add]，reducer 负责追加。
    """
    @functools.wraps(fn)
    async def wrapper(s: S) -> dict:
        t0 = time.time()
        out = await fn(s) or {}
        entry = {"node": name, "t0": round(t0, 3), "dt": round(time.time() - t0, 3)}
        for k in _TRACE_FIELDS:
            if k in out:
                entry[k] = out[k]
        return {**out, "trace": [entry]}

    return wrapper


def build():
    g = StateGraph(S)
    # 每个节点都过 _traced：路径记录在注册处统一加，节点体一行不动。
    g.add_node("状态", _traced("状态", n_status))
    g.add_node("编译", _traced("编译", n_compile))
    g.add_node("烧录", _traced("烧录", n_flash))
    g.add_node("读串口", _traced("读串口", n_read_serial))
    g.add_node("诊断", _traced("诊断", n_diagnose))          # ★ agent 自主性所在
    g.add_node("查文档", _traced("查文档", n_lookup_docs))
    g.add_node("再采数据", _traced("再采数据", n_read_serial))  # 复用读串口节点，trace 里靠 name 区分
    g.add_node("修复", _traced("修复", n_fix))
    g.add_node("取证", _traced("取证", n_probe))
    g.add_node("等人", _traced("等人", n_wait_human))
    g.add_node("结束", _traced("结束", n_done))

    g.add_edge(START, "状态")
    g.add_edge("状态", "编译")
    g.add_conditional_edges("编译", after_compile,
                            {"烧录": "烧录", "诊断": "诊断", "问人": "等人"})
    g.add_conditional_edges("烧录", after_flash,
                            {"读串口": "读串口", "诊断": "诊断", "问人": "等人"})
    g.add_conditional_edges("读串口", after_serial,
                            {"结束": "结束", "诊断": "诊断", "问人": "等人"})
    # ★ 诊断的六个出口 —— 失败不再只有「改代码」一条路
    #（模型可选 7 个动作，但「问人」和「升级给人」都落到 [等人]，所以边只有 6 条）
    g.add_conditional_edges("诊断", after_diagnose,
                            {"修复": "修复", "再采数据": "再采数据",
                             "查文档": "查文档", "烧录": "烧录",
                             "取证": "取证", "问人": "等人"})
    # 查板子：只查免费项就直接回诊断；动了破坏性的就先重烧把应用弄回来
    g.add_conditional_edges("取证", after_probe,
                            {"烧录": "烧录", "诊断": "诊断"})
    g.add_conditional_edges("查文档", after_lookup,
                            {"修复": "修复", "诊断": "诊断", "问人": "等人"})
    g.add_conditional_edges("再采数据", after_serial,
                            {"结束": "结束", "诊断": "诊断", "问人": "等人"})
    g.add_conditional_edges("修复", after_fix,
                            {"编译": "编译", "问人": "等人"})
    # 等人：做完了就回到待办指定的节点（通常是读串口，不重烧），
    # 放弃 / 超时 / 非交互 / 重试次数用完 → 收摊
    g.add_conditional_edges("等人", after_wait_human,
                            {"读串口": "读串口", "编译": "编译", "结束": "结束"})
    g.add_edge("结束", END)
    return g.compile()
