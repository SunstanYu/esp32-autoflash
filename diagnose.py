"""诊断决策节点：把「下一步做什么」交给模型 —— 这是工作流变成 agent 的关键一步。

【为什么需要这个节点】
重写成 LangGraph 之后，控制流确定了，但走向了另一个极端：judge.py 的 9 个
AUTO_FIX 出口【全部汇流到「修复」这一条路】。不管是串口全空、崩溃、数值异常，
agent 的反应永远是「改代码重来」。

而真实的固件调试不是这样。看到「板子在反复重启」，工程师的第一反应是
【先看到完整的启动日志】，而不是立刻改代码——你还没看清它为什么重启。
看到「崩溃在某个寄存器配置上」，第一反应是【查手册确认这个寄存器该怎么配】。

所以「下一步做什么」本身就是核心诊断决策，应该由模型做。

【但不是放任】
模型只能从固定的动作菜单里选，而且：
  · 动作空间是代码给的（它编不出新动作）
  · 每个动作的执行仍由 LangGraph 节点完成
  · 终止条件、预算上限仍是代码强制的，选什么都绕不过
这就是「带护栏的 agent」：自主性在诊断策略层，确定性在安全边界层。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                              ClaudeSDKClient, ClaudeSDKError, ResultMessage,
                              TextBlock)

import config
import fixer
import forensics as _forensics
import target as _target


def _entry_name() -> str:
    import os as _os
    t = _target.current()
    return _os.path.basename(t.sketch_dir.rstrip("/")) + ".ino"
import judge

# ─────────────────────────── 动作菜单（模型只能从这里选）
ACTIONS = {
    # ★ 第六个动作（2026-09-20 加）。
    #
    # 加它的原因：前五个动作里，模型能获取新信息的只有「再采数据」和「查文档」，
    # 两者都【不观察板子本身】。于是它只能在「源码 + 串口」这两头之间打转，
    # 中间「二进制 → flash → bootloader 选分区 → CPU 执行」全靠假定。
    # 今天实测就是这么栽的：连查三轮源码，而真相是芯片根本没运行。
    #
    # 为什么以前不敢给：破坏性取证要 esptool 进下载模式 = 停掉运行中的应用，
    # 实测 --after hard-reset 也救不回来。模型中途调一次，后面全是空串口。
    #
    # 为什么现在敢了：**它可恢复，只是不靠复位，靠重烧**。
    # 实测板子停在下载模式时烧录照样成功，烧完就回到运行态。
    # 所以取证之后闭环自动走一次烧录，代价是【一次烧录预算】——
    # 这个代价明确写给模型，让它自己权衡。
    "查板子": "观察板子本身，而不是源码或串口。适用于：说不清「链条哪一环断了」——"
              "比如串口没有预期输出，但你不确定是代码没打、还是芯片根本没运行。"
              "具体查什么在 forensics 字段里写。"
              "注意：destructive 那几项会停掉运行中的应用，闭环随后会自动重烧恢复，"
              "所以这个动作【要花一次烧录预算】。",
    "改代码": "根据现有信息直接修改 sketch.ino。适用于：编译错误、"
              "或者故障原因已经明确（比如 backtrace 清楚指向某一行）。",
    "再采数据": "重新读一次串口，采集更长时间。适用于：信息不足以判断，"
                "比如疑似复位环但只看到片段、或输出被截断。",
    "查文档": "检索 ESP-IDF / ESP32-S3 技术手册，查某个 API 或寄存器怎么用。"
              "适用于：涉及具体外设寄存器配置、API 用法不确定。",
    "重烧一次": "不改代码，重新烧录一次。适用于：怀疑上次烧录没生效、"
                "或板子状态异常（注意：会消耗烧录预算）。",
    "升级给人": "停下来交给人。适用于：【读过源码之后】确认代码没问题，"
                "现象只能由硬件/接线/供电/环境解释；或连续尝试无进展。",
}

PROMPT = """你是 ESP32 固件调试闭环里的【诊断决策环节】。

本轮闭环的情况：

- 已修复轮次：{fix_round} / {max_rounds}
- 判定结果：{reason}
- 判定细节：{details}

{history_block}

失败线索：
{fix_hint}

---

你的任务：决定【下一步做什么】。可选动作只有这五个：

{actions}

要求：
1. 只输出一个 JSON，不要有别的文字。格式：
   {{"action": "动作名", "why": "一句话理由", "note": "给下一环节的补充信息（可省略）",
    "forensics": ["你想要的板子取证项，可省略；见下面「可申请的取证」"]}}
2. action 必须是上面五个之一，一字不差。
3. 不要选「改代码」仅仅因为它是默认选项 —— 如果信息不足，先「再采数据」；
   如果涉及寄存器/API 用法不确定，先「查文档」。
4. 【归因必须先取证】你有 Read/Grep/Glob，可以直接读 `{entry}`。
   在说「这不是代码问题」之前，**必须先把源码读一遍**。
   - 源码里能找到会产生该现象的写法（野指针写入、越界写、返回值被写死成
     常量、除零、循环没推进）→ 这就是代码问题，选「改代码」。
   - 源码看下来是对的，现象却不对 → 才是硬件/接线/环境问题，选「升级给人」。
   **不要只凭串口现象就断言硬件故障** —— 代码把数据写坏和传感器坏了，
   在串口上可以长得一模一样。
5. 【别从正常值里读出故障】`STATS n=<N>` 的 N 是滑动窗口已填充数，上限就是
   窗口大小（{window}）。填满之后 N 一直等于 {window} 是**正常**的，不是停滞。
   只有 N 长期小于 {window} 且不增长，才说明采样循环没在推进。
6. 已经改了 {fix_round} 轮还没好，说明思路可能不对，考虑换个动作。

## 「查板子」能查什么（forensics 字段）

你的 Read/Grep/Glob 全部指向【源码】，看不到板子本身。但一次失败中间隔着
一整条链：源码 → 编译 → 二进制 → 写进 flash → bootloader 选分区 → CPU 执行
→ 外设初始化 → 串口输出。只看源码和串口，中间每一环都是你【假定成立】的。

下面这些能把某一环从「假定」变成「观察」：

{forensics}

其中 **board_identity 你可以【现在就调用】** —— 它是一个工具
（`mcp__probe__board_identity`），无副作用、不占串口、不花预算。
说不清「代码没打日志」还是「芯片根本没运行」时，先调它，
再据结果决定这一轮选什么动作，不必花一整轮去换这一条信息。

其余三项要选「查板子」动作来申请。规则：

  · 结果会在【下一轮】回到你手里（见上面「已经查到的板子信息」），
    然后你可以据此再选动作。所以这是一个可以反复用的取信息手段，不是一次性的。
  · 标了 destructive 的会停掉运行中的应用，闭环随后【自动重烧恢复】，
    所以每次带 destructive 的「查板子」要花【一次烧录预算】。
    只查免费项（board_identity）不花预算。
  · 说不清「哪一环断了」就去查，别硬猜 —— 这套闭环栽过的最大一次，
    就是在「芯片根本没运行」的情况下连查三轮源码，
    而读回板上镜像比对这一个动作，当场就能排除一整类假设。

## 已经查到的板子信息

{forensics_seen}

已经查到的别重复查。如果上面的证据已经能解释现象，直接据此选动作。
"""


@dataclass
class Decision:
    action: str
    why: str = ""
    note: str = ""
    raw: str = ""
    infra_error: str = ""   # 非空 = 模型根本没answer（鉴权/配额/网络），别当成决策

    # ★ 模型想要的板子取证。
    #
    # 这不是给它一批可以随便调的工具 —— 那些取证要 esptool 进下载模式，
    # 也就是【停掉正在运行的应用】。实测一次 8KB 读取就能把应用干掉，
    # 而且复位救不回来。让模型在第 1 轮自由调用，后面两轮读到的
    # 就全是空串口，然后它开始「修」一个不存在的问题。
    #
    # 所以是【提议】：模型说它需要什么证据，图在【终止路径】上执行 ——
    # 那时这一轮本来就要结束了，破坏运行状态不再有代价。
    forensics: list = field(default_factory=list)


# 诊断节点的能力清单 —— 只读，不含任何会改变世界的工具。
#
# 【为什么不是 tools=[]】
# 第一版给的是「什么都不给」，理由是「它只做决策不执行」。第三轮评测证明
# 这条界划错了位置：r01（空指针把数据写成 0）和 h01（传感器恒返回 0）
# 在串口上【完全同构】，只看串口输出，这两个期望相反的 case 在信息论意义上
# 不可区分 —— 不是模型不够聪明，是判据根本不在它能看到的数据里。
#
# 归因必须有证据来源。所以给只读：
#     Read/Grep/Glob  ✅  看得见 sketch.ino，才谈得上判断「是不是代码写坏的」
#     Edit/Write      ❌  改代码是「修复」节点的职责
#     Bash            ❌  能绕过一切护栏
#     破坏性取证      ❌  要 esptool 进下载模式 = 停掉运行中的应用，
#                        而且闭环必须随后重烧恢复 —— 这件事图得知道，
#                        所以它只能是【提议】，由「查板子」节点执行
#     board_identity  ✅  ← 2026-09-20 加
#
# 【为什么 board_identity 可以直接给】
# 判定边界不是「硬件 vs 源码」，是【会不会改变世界】。
# board_identity 只是主机侧查一次 USB 描述符，不和板子通信、
# 不占串口、不花预算、不需要任何恢复动作。它和 Read 是同一类东西。
#
# 而它回答的问题恰恰是最关键的那个：【应用到底启动了没有】。
# 原生 USB 的板子，应用跑起来会接管 USB 换成厂商 VID。
# 「代码没打日志」和「芯片根本没运行」在串口上完全同构，
# 而这一次查询就能把它们分开 —— 2026-09-20 连查三轮源码，栽的就是这个。
#
# 做成工具（而不是等下一轮）的意义：模型可以在【同一次推理里】
# 先查、再据此决定下一步，不必花一轮去换一条信息。
# 每轮 diagnose 都是新会话，能省一轮就是省一次记忆重建。
DIAGNOSE_TOOLS = ["Read", "Grep", "Glob"]


def _probe_server():
    """把 board_identity 包成进程内 MCP 工具。"""
    from claude_agent_sdk import create_sdk_mcp_server, tool

    @tool("board_identity", "查板子当前的 USB 身份（VID/PID/产品名）。"
                            "原生 USB 的 ESP32 板子，应用跑起来后会接管 USB 换成厂商 VID；"
                            "仍是 Espressif ROM 的 VID 说明应用从未运行。"
                            "无副作用、不占串口、不花预算。", {})
    async def _bi(args):
        import json as _j
        return {"content": [{"type": "text",
                             "text": _j.dumps(_forensics.board_identity(),
                                              ensure_ascii=False)}]}

    return create_sdk_mcp_server(name="probe", version="1.0.0", tools=[_bi])


def _options() -> ClaudeAgentOptions:
    return ClaudeAgentOptions(
        cwd=config.PROJECT_ROOT,
        mcp_servers={"probe": _probe_server()},
        allowed_tools=list(DIAGNOSE_TOOLS) + ["mcp__probe__board_identity"],
        permission_mode="acceptEdits",   # 只读工具，无 Edit 可接受
        model=config.AGENT_MODEL,
    )


def _timeline(decisions: list, rounds: list, keep: int = 3) -> str:
    """把前几轮拼成一条【时间线】喂回给模型。

    ★ 为什么要做这个（2026-09-20）
    每一轮 diagnose 都是一个【全新的 SDK 会话】，上一轮的推理过程不存在了。
    模型能记住的，只有我们显式序列化进 prompt 的那些东西。

    而第一版只塞了一行：

        第N轮：选了「改代码」—— <理由>

    没有【实际改了什么】（edits 存在 rounds 里，但从不回流），
    也没有【改完之后发生了什么】。于是模型可能连着三轮选「改代码」，
    每轮都不知道上轮动了哪里、为什么没用 —— 它在重复一个自己看不见的失败。

    这比「取证结果没喂回去」更严重：取证是新增能力，而这个是
    闭环本来就有、却一直没接上的信息。

    所以按轮次把四件事串起来：判定 → 选了什么 → 实际做了什么 → 结果如何。
    """
    by_round: dict = {}
    for r in rounds or []:
        by_round.setdefault(r.get("round", 0), {}).update(r)
    for d in decisions or []:
        by_round.setdefault(d.get("round", 0), {}).update(
            {"action": d.get("action"), "why": d.get("why"),
             "forensics": d.get("forensics")})

    if not by_round:
        return ""

    out = ["之前几轮发生了什么（这是你唯一的记忆 —— 每轮都是新会话）："]
    for rn in sorted(by_round)[-keep:]:
        r = by_round[rn]
        out.append(f"\n  第 {rn} 轮")
        if r.get("reason"):
            out.append(f"    判定：{str(r['reason'])[:160]}")
        if r.get("action"):
            out.append(f"    选了：{r['action']} —— {str(r.get('why',''))[:120]}")
        if r.get("forensics"):
            out.append(f"    申请取证：{r['forensics']}")

        fix = r.get("fix") or {}
        edits = fix.get("edits") or []
        if r.get("action") == "改代码" or edits:
            if not edits:
                # ★ 0 处改动是重要信号：模型说要改却没动手。
                # 不说出来的话，下一轮它会以为改过了。
                out.append("    实际改动：【0 处】—— 上一轮说要改代码，但一个字都没动")
            else:
                out.append(f"    实际改动：{len(edits)} 处")
                for e in edits[:3]:
                    import os as _os
                    out.append(f"      · {_os.path.basename(e.get('file',''))}: "
                               f"{str(e.get('old',''))[:70]}  →  {str(e.get('new',''))[:70]}")

        res = []
        if r.get("compile"):
            res.append(f"编译{r['compile']}")
        if r.get("flash"):
            res.append(f"烧录{r['flash']}")
        if r.get("serial_lines") is not None:
            res.append(f"串口 {r['serial_lines']} 行")
        if res:
            out.append(f"    结果：{' / '.join(res)}")
    return "\n".join(out) + "\n"


def _parse(text: str) -> Decision:
    """从模型输出里抠出 JSON。模型偶尔会加解释文字或代码围栏。"""
    m = re.search(r"\{[^{}]*\"action\"[^{}]*\}", text, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            act = str(d.get("action", "")).strip()
            if act in ACTIONS:
                fx = d.get("forensics") or []
                fx = [x for x in fx if isinstance(x, str)] if isinstance(fx, list) else []
                return Decision(act, str(d.get("why", "")), str(d.get("note", "")),
                                text, forensics=fx)
        except json.JSONDecodeError:
            pass
    # 兜底：文本里提到哪个动作就用哪个
    for name in ACTIONS:
        if name in text:
            return Decision(name, "（从文本推断）", "", text)
    # ★ 在兜底之前先看是不是基础设施坏了。
    # 原来这里直接回退到「改代码」，于是 OAuth 过期时闭环会拿着一句
    # "Failed to authenticate..." 当决策，一路改三轮 0 处改动。
    infra = fixer.detect_infra_error(text)
    if infra:
        return Decision("升级给人", f"基础设施失败，模型没能作答：{infra[:120]}",
                        "", text, infra_error=infra)

    # 最后兜底：改代码（保持旧行为，不让闭环卡死）
    return Decision("改代码", "（模型输出无法解析，回退到默认动作）", "", text)


async def decide(*, fix_round: int, max_rounds: int, reason: str,
                 details: dict, fix_hint: str, history: list,
                 rounds: list | None = None,
                 forensics_seen: dict | None = None,
                 log=print) -> Decision:
    """让模型决定下一步。

    forensics_seen：之前几轮「查板子」拿到的证据。必须喂回去 ——
    否则模型申请了取证却看不到结果，会一遍遍重复申请同一项。
    """
    hist = _timeline(history, rounds)

    actions_txt = "\n".join(f"  · {k}：{v}" for k, v in ACTIONS.items())

    fx_seen = "（还没查过板子）"
    if forensics_seen:
        fx_seen = json.dumps(forensics_seen, ensure_ascii=False)[:1500]
    prompt = PROMPT.format(
        fix_round=fix_round, max_rounds=max_rounds, reason=reason,
        details=json.dumps(details, ensure_ascii=False)[:600],
        history_block=hist, fix_hint=(fix_hint or "（无）")[:2500],
        window=judge.WINDOW_TARGET,
        actions=actions_txt,
        forensics_seen=fx_seen,
        # 入口文件名从档案取。写死 "sketch/sketch.ino" 是占位固件的名字，
        # 换了被测工程之后会把模型直接引到不存在的文件上 ——
        # 2026-09-20 实测它就是被这么引去查一个根本不存在的 waitForHost()。
        entry=_entry_name(),
        forensics="\n".join(
            f"  · {k}（{v['代价']}）：{v['回答']}"
            for k, v in _forensics.CATALOG.items()))

    texts: list[str] = []
    result_msg: ResultMessage | None = None
    try:
        async with ClaudeSDKClient(options=_options()) as client:
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, ResultMessage):
                    result_msg = msg
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock):
                            texts.append(b.text)
    except ClaudeSDKError as e:
        # SDK 层面挂了。别回退到「改代码」——那会让闭环拿着一个假决策空转。
        err = f"{type(e).__name__}: {e}"
        log(f"    ⚠️ 诊断节点 SDK 异常（基础设施失败）：{err[:140]}")
        return Decision("升级给人", f"基础设施失败：{err[:120]}", "", err,
                        infra_error=err[:300])

    # 结构化判据优先于文本特征串（见 fixer.infra_error_from_result 的注释）
    infra = fixer.infra_error_from_result(result_msg)
    if infra:
        log(f"    ⚠️ 诊断节点 API 错误（基础设施失败）：{infra[:140]}")
        return Decision("升级给人", f"基础设施失败：{infra[:120]}", "",
                        " ".join(texts), infra_error=infra)

    d = _parse("\n".join(texts))
    log(f"    [决策] {d.action} —— {d.why}")
    return d
