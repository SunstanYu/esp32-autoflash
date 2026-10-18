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

import cost

import config
import fixer
import memory as _memory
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
    # ★ 第七个动作（2026-09-21）。和「升级给人」是两回事：
    #
    #   升级给人 = 我判断完了，结论是【这不归代码管】
    #   问人     = 我判断不了，因为缺一个【只有你知道】的信息
    #
    # 之前没有后者，模型只能硬猜，或者把「不知道」包装成「硬件问题」——
    # 2026-09-20 实测见过一次：它声称 board_identity 显示了某个结果，
    # 而那个函数一次都没被调用。给不确定一条正规出路，
    # 比堵死它更能减少编造。
    "问人": "把一个具体问题抛给人，等他回答之后再继续。适用于：判据和源码都看过了，"
            "但缺一个只有人才知道的信息（这块板到底接了什么、某个常量的物理含义、"
            "这个行为是不是预期）。**必须在 question 字段里写出具体问题**，"
            "不要写「需要人工介入」这种没有信息量的话。",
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
    "forensics": ["你想要的板子取证项，可省略；见下面「可申请的取证」"],
    "question": "选「问人」时必填：要问的那个具体问题"}}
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
5. 【别从正常值里读出故障】怎么读这个工程的输出，见下面「阅读提示」一节。
6. 已经改了 {fix_round} 轮还没好，说明思路可能不对，考虑换个动作。

## 「查板子」能查什么（forensics 字段）

你的 Read/Grep/Glob 全部指向【源码】，看不到板子本身。但一次失败中间隔着
一整条链：源码 → 编译 → 二进制 → 写进 flash → bootloader 选分区 → CPU 执行
→ 外设初始化 → 串口输出。只看源码和串口，中间每一环都是你【假定成立】的。

下面这些能把某一环从「假定」变成「观察」：

{forensics}

board_identity 已经【替你查好了】，见上面「板子此刻的 USB 身份」——
不用申请，也不要声称你查过别的。其余三项要选「查板子」动作来申请。规则：

  · 结果会在【下一轮】回到你手里（见上面「已经查到的板子信息」），
    然后你可以据此再选动作。所以这是一个可以反复用的取信息手段，不是一次性的。
  · 标了 destructive 的会停掉运行中的应用，闭环随后【自动重烧恢复】，
    所以每次带 destructive 的「查板子」要花【一次烧录预算】。
    只查免费项（board_identity）不花预算。
  · 说不清「哪一环断了」就去查，别硬猜 —— 这套闭环栽过的最大一次，
    就是在「芯片根本没运行」的情况下连查三轮源码，
    而读回板上镜像比对这一个动作，当场就能排除一整类假设。

## 阅读提示（来自被测工程的档案）

{reading_notes}
{docs_block}

## 板子此刻的 USB 身份（每轮自动查，无需申请）

{board_now}

原生 USB 的 ESP32 板子，应用跑起来会接管 USB 换成【厂商 VID】
（这块板是 Adafruit 0x239A）。如果这里仍是 Espressif 0x303A 的
「USB JTAG_serial debug unit」，说明【应用从未运行】，
串口为空不是固件缺日志。如果这里一个设备都没有，芯片可能进了深睡。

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

    # 选「问人」时要问的那个具体问题。
    # human_todo 现在六处全是判定层（纯代码）写的 ——
    # 模型选了「升级给人」，人看到的却是判定层预设的那条，
    # 模型自己想说什么没有地方放。
    question: str = ""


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
#     board_identity  —— 见下面那段，结论是【不做成工具，直接塞进 prompt】
DIAGNOSE_TOOLS = ["Read", "Grep", "Glob"]


# ★ board_identity 做成工具试过，撤了（2026-09-20 当天验证后推翻自己）
#
# 它确实满足「不改变世界」这条边界，管道也是通的（直接叫它调，它能调通、
# 返回真实数据）。但在真实的诊断场景里跑，出了两个问题：
#
#   ① 模型【没去调】。工具是 deferred 的，要先 ToolSearch 才能发现，
#      而它在推理里通常不会主动多走这一步。
#   ② 更糟的是，它【假装调过了】——一次实测里它给出的理由是
#      「board_identity 显示已枚举成 Adafruit VID，说明应用确实在跑」，
#      而打桩计数显示这个函数【一次都没被调用】。
#      也就是说：它编了一个观察结果，还拿它当决策依据。
#
# 第二条是危险的。整套设计的前提是「归因必须有证据来源」，
# 而一个可选的工具给了模型「声称有证据」的空间。
#
# 既然它免费（主机侧查一次 USB 描述符，不通信、不占串口、不花预算），
# 那就【不该由模型决定要不要查】——代码每次都查好，把事实直接写进 prompt。
# 确定、零成本、而且没有「假装查过」的余地。
#
# 破坏性那三项仍然是提议制，因为它们有代价，必须由图来安排恢复。


def _board_now() -> str:
    """每次诊断都查一次，结果直接进 prompt。查不到也如实说。"""
    import json as _j
    try:
        return _j.dumps(_forensics.board_identity(), ensure_ascii=False)[:500]
    except Exception as e:
        return f"（查询失败：{type(e).__name__}）"


def _target_dirs() -> list:
    """把【被测工程目录】加进模型可达范围。

    ★ 2026-09-20 发现的第六处「档案换了，这里没跟着换」。
    cwd 是 PROJECT_ROOT，而被测工程在档案指定的 sketch_dir ——
    换成占位固件以外的工程后，模型的 Read/Grep/Glob 全部落在
    autoflash 自己的目录里，【根本读不到要诊断/要修的那份源码】。

    表现有多隐蔽：诊断节点会去读 autoflash 自带的 sketch.ino，
    然后一本正经地分析一个和现象毫无关系的程序；
    修复节点则是想改也够不着文件，表现为「0 处改动」——
    而这很容易被误读成「模型判断这不是代码问题」。
    """
    import os as _os
    import target as _target
    d = _target.current().sketch_dir
    return [d] if d and _os.path.isdir(d) and not d.startswith(config.PROJECT_ROOT) else []


def _options() -> ClaudeAgentOptions:
    # ★ 2026-09-21：这里原来【没有 tools=】，只设了 allowed_tools，
    # 注释还写着「只读工具，无 Edit 可接受」—— 那个前提从来不成立。
    #
    # SDK 里这两个参数不是一回事：
    #   tools=          能力清单。不在里面的工具【模型根本看不到】
    #   allowed_tools=  自动批准清单。不在里面的工具【没有被移除】，
    #                   只是要走一遍许可流程
    #
    # 而 permission_mode="acceptEdits" 恰好把编辑那一遍许可自动放行了。
    # 合起来的效果是：诊断节点拿到全套默认工具（含 Edit/Write/Bash），
    # 而且它的编辑自动获批。
    #
    # 实测撞上了：2026-09-21 跑 avgmeter 靶子，诊断节点【自己把源码改了】，
    # 决策理由里写着「…已改为除以 SCALE」（过去时），
    # 随后修复节点报告「0 处改动，源码里已经不存在该问题」。
    #
    # 为什么测试没抓到：断言查的是 `"Edit" in DIAGNOSE_TOOLS` —— 一个
    # 【常量列表】。常量是对的，而决定能力的是这里构造出来的 options。
    # 「断言验的不是真正要保证的那件事」，又一例。
    return ClaudeAgentOptions(
        cwd=config.PROJECT_ROOT,
        add_dirs=_target_dirs(),          # ← 不加这个，换了档案就读不到被测源码
        tools=list(DIAGNOSE_TOOLS),       # ★ 能力边界在这一行，不在 allowed_tools
        allowed_tools=list(DIAGNOSE_TOOLS),
        permission_mode="acceptEdits",    # 三个只读工具直接放行，不卡许可
        model=config.model_for("diagnose.decide"),
    )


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
                                text, forensics=fx,
                                question=str(d.get("question", "")))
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


def history_block(history: list, rounds: list | None = None,
                  answers: list | None = None) -> str:
    """拼装喂给模型的「之前发生了什么」。

    ★ 单独抽成纯函数，是为了让「回答有没有真的进 prompt」可断言。
    原先这段内联在 decide 里，能验的只有「节点把 answers 传给了 decide」——
    那是【接缝】，不是【效果】：把渲染那一行删掉，接缝断言照样全绿。
    变异测试当场抓到了这一点。
    """
    hist = _memory.timeline(history, rounds or [])
    # 选过「问人」并且真拿到回答时，回答必须回到这里 ——
    # 否则「问人」是个死胡同：问完了，下一轮模型看不见答案，只好再问一遍。
    qa = _memory.answers_block(answers or [])
    if qa:
        hist = (hist + "\n" + qa) if hist else qa
    return hist


async def decide(*, fix_round: int, max_rounds: int, reason: str,
                 details: dict, fix_hint: str, history: list,
                 rounds: list | None = None,
                 forensics_seen: dict | None = None,
                 answers: list | None = None,
                 docs_tried: list | None = None,
                 log=print) -> Decision:
    """让模型决定下一步。

    forensics_seen：之前几轮「查板子」拿到的证据。必须喂回去 ——
    否则模型申请了取证却看不到结果，会一遍遍重复申请同一项。
    """
    hist = history_block(history, rounds, answers)

    actions_txt = "\n".join(f"  · {k}：{v}" for k, v in ACTIONS.items())

    fx_seen = "（还没查过板子）"
    if forensics_seen:
        fx_seen = json.dumps(forensics_seen, ensure_ascii=False)[:1500]
    # ★ 查文档的历史。让模型看见「我查过什么、分数多少」，
    # 否则它会用同一个 query 再查一遍（ReAct 回边退化成死循环）。
    #
    # ⚠️ 变量名不能叫 docs_block —— 那个名字已经被 PROMPT 里的
    # {docs_block}（档案声明的意图文档，README 之类）占了。
    # 撞名之后 PROMPT.format 拿到的是检索历史而不是 README，
    # tests/test_prompt_plumbing.py 的 TS6 当场红了。
    doc_tries_block = ""
    if docs_tried:
        lines = [f"  · 「{t.get('query','')[:70]}」→ 最高分 {t.get('最高分')}"
                 f"{'（疑似手册里没有）' if t.get('疑似没有') else ''}"
                 for t in docs_tried[-3:]]
        doc_tries_block = ("已经查过的文档检索：\n" + "\n".join(lines) +
                           "\n如果上面都是低分，说明手册里【大概没有这个内容】——"
                           "要么换个更贴近手册术语的说法，要么别再查了。\n")
    prompt = PROMPT.format(
        fix_round=fix_round, max_rounds=max_rounds, reason=reason,
        details=json.dumps(details, ensure_ascii=False)[:600],
        history_block=hist + doc_tries_block, fix_hint=(fix_hint or "（无）")[:2500],
        window=judge.WINDOW_TARGET,
        actions=actions_txt,
        forensics_seen=fx_seen,
        board_now=_board_now(),
        reading_notes=_target.current().reading_notes or "（这个档案没写阅读提示）",
        docs_block=_target.docs_block(),
        # 入口文件名从档案取。写死 "sketch/sketch.ino" 是占位固件的名字，
        # 换了被测工程之后会把模型直接引到不存在的文件上 ——
        # 2026-09-20 实测它就是被这么引去查一个根本不存在的 waitForHost()。
        entry=_entry_name(),
        forensics="\n".join(
            f"  · {k}（{v['代价']}）：{v['回答']}"
            for k, v in _forensics.CATALOG.items()))

    texts: list[str] = []
    result_msg: ResultMessage | None = None
    outcome = "interrupted"      # 成本埋点用；初值不能是 ok，理由见 cost.record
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
        outcome = "ok"
    except ClaudeSDKError as e:
        outcome = f"exception:{type(e).__name__}"
        # SDK 层面挂了。别回退到「改代码」——那会让闭环拿着一个假决策空转。
        err = f"{type(e).__name__}: {e}"
        log(f"    ⚠️ 诊断节点 SDK 异常（基础设施失败）：{err[:140]}")
        return Decision("升级给人", f"基础设施失败：{err[:120]}", "", err,
                        infra_error=err[:300])
    finally:
        # 成本埋点：只读 result_msg、绝不抛。finally = 每次调用恰好一条
        cost.record("diagnose.decide", result_msg, outcome)

    # 结构化判据优先于文本特征串（见 fixer.infra_error_from_result 的注释）
    infra = fixer.infra_error_from_result(result_msg)
    if infra:
        log(f"    ⚠️ 诊断节点 API 错误（基础设施失败）：{infra[:140]}")
        return Decision("升级给人", f"基础设施失败：{infra[:120]}", "",
                        " ".join(texts), infra_error=infra)

    d = _parse("\n".join(texts))
    log(f"    [决策] {d.action} —— {d.why}")
    return d
