"""修复节点：整个闭环里【唯一】让模型自主决策的地方。

它只做一件事：根据编译错误 / 串口输出，改 sketch.ino。

【能力被削到最小 —— 这是重写最重要的安全收益】
旧版给模型 Bash + Edit + 全部 MCP 工具，然后靠 hooks 逐个拦：
    guard_bash   拦 arduino-cli/esptool/idf.py（黑名单，写法一变就漏）
    guard_mcp_tool 拦 erase_flash
新版这些护栏【不需要了】，因为模型根本没有这些工具：

    allowed_tools = ["Read", "Edit", "Glob", "Grep"]     ← 没有 Bash、没有 MCP 工具

硬件操作由 LangGraph 节点直接做，模型碰不到。这是 capability-based security：
不授予 > 拦截。唯一保留的护栏是『禁改判定规则/护栏文件』——因为 Edit 确实给了。
"""
from __future__ import annotations

import asyncio
import os

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                              ClaudeSDKClient, ClaudeSDKError, ResultMessage,
                              TextBlock, ToolUseBlock)

import config
import cost

# ═══════════════════ 基础设施失败的三道识别 ═══════════════════
#
# 「基础设施失败」= 跑测试这套东西自己坏了（鉴权、配额、网络、SDK），
# 区别于「被测系统失败」= agent 判断错了、改错了。
#   · 被测系统失败是【数据】，要计入指标
#   · 基础设施失败是【噪声】，必须剔出分母
#
# 第四轮评测撞出来的：OAuth 过期后，SDK 把
#   "Failed to authenticate: OAuth session expired and could not be refreshed"
# 当成模型的正常文本回复返回。闭环分不出来，连改三轮、每轮 0 处改动，
# 还白烧了板子，最后记成「agent 没修好」——一次 token 过期 = −33 个百分点。
#
# 第一版只做了下面第③道（特征串匹配）。那是【黑名单】，而黑名单必漏——
# 这和本文件开头批判 guard_bash 的理由是同一条，我当时没意识到自己在重蹈。
# 实测反例：model 名写错时 SDK 回的是
#   "There's an issue with the selected model (...)"
# 一个特征串都不匹配，整个漏过去。
#
# 所以改成三道，从确定到模糊：
#   ① SDK 抛异常        —— 连不上、进程起不来，最确定
#   ② ResultMessage     —— terminal_reason / api_error_status / is_error，结构化
#   ③ 文本特征串        —— 最后一张网，只在前两道都没报时才看
#
# ①② 不依赖错误信息怎么措辞、什么语言，是真正的判据；③ 只是兜底。


def infra_error_from_result(rm: "ResultMessage | None") -> str:
    """从 ResultMessage 的结构化字段判断是不是基础设施失败。

    实测（2026-09-18）：
        正常  is_error=False  api_error_status=None  terminal_reason='completed'
        异常  is_error=True   api_error_status=404   terminal_reason='api_error'
    """
    if rm is None:
        return ""
    # API 层面报错 —— 鉴权 401/403、限流 429、服务端 5xx、模型不存在 404…
    # 一律不是 agent 的问题
    if rm.terminal_reason == "api_error" or rm.api_error_status:
        detail = (rm.result or "")[:200]
        return f"API 错误 status={rm.api_error_status} ({rm.terminal_reason}): {detail}"
    if rm.is_error:
        detail = "；".join(rm.errors or []) or (rm.result or "")
        return f"模型调用返回错误 subtype={rm.subtype}: {detail[:200]}"
    return ""


def infra_before_probe(result_msg, text: str, n_edits: int) -> tuple[str, bool]:
    """前三道的合并判断。返回 (已确定的基础设施失败, 还需不需要打探针)。

    抽成纯函数是为了【能离线测】：这张决策表比任何一条单独的判据都容易写错，
    而它决定了一个 case 进不进评测的分母。

        n_edits > 0   → 模型在干活，一律不算基础设施失败（哪怕 ② 报了错）
        ② 结构化报错  → 确定是，不用探针
        ③ 特征串命中  → 确定是，不用探针（便宜，先试）
        都没报 + 0 改动 → 【唯一】的可疑残余，需要探针来分辨
    """
    if n_edits > 0:
        return "", False                       # 干活了就不是基础设施失败
    structured = infra_error_from_result(result_msg)
    if structured:
        return structured, False
    marker = detect_infra_error(text)
    if marker:
        return marker, False
    return "", True                            # 可疑，去打探针


async def probe_model_alive(timeout_s: float = 45.0) -> str:
    """④ 探针：打一个最小请求，看模型还能不能答。

    【为什么需要这一道，以及为什么它不是"让模型给错误分类"】
    一个很自然的想法是：在 prompt 里写好错误分类表，让模型把故障归类，
    不认识就归到"未知"。但这条路有个死结——

        `detect_infra_error` 处理的文本，来自一次【可能已经失败的】模型调用。
        模型能答 → 它能分类，但这时候我们本来就不需要分类（它没坏）
        模型不能答 → 它坏了，没人能分类

    OAuth 过期那次，SDK 返回的【全部内容】就是一句 "Failed to authenticate"。
    没有 JSON、没有分类字段 —— **故障把整个回复替换掉了**。
    你不能问一个坏掉的组件"你坏了吗"。

    而"未知"这一类也解不开问题：拿到 unknown 之后仍要做决定，
    当成基础设施失败会剔掉合法的 0 处改动，当成正常就等于没做。
    **分类不能替代判据，决定需要证据。**

    所以换个问法：不问"你坏了吗"，而是**看它还能不能答别的**。
    探针通 → 模型是活的，刚才那个 0 处改动是【合法决定】
    探针不通 → 基础设施失败

    这是【观察】不是猜测，不依赖错误信息的措辞和语言。

    代价：一次很小的额外调用，且只在「一个字都没改、前三道都没报」
    这个很窄的区间里才打。一轮 13 个 case 大概触发 2~4 次。
    """
    # rm / outcome 提到 try 之前：finally 里的成本埋点要读它们（超时时 rm 可能已收到）
    rm: ResultMessage | None = None
    outcome = "interrupted"
    try:
        opts = ClaudeAgentOptions(allowed_tools=[], model=config.model_for("fixer.probe_model_alive"))
        texts: list[str] = []

        async def _ask() -> None:
            nonlocal rm
            async with ClaudeSDKClient(options=opts) as c:
                await c.query("回答一个字：好")
                async for m in c.receive_response():
                    if isinstance(m, ResultMessage):
                        rm = m
                    if isinstance(m, AssistantMessage):
                        for b in m.content:
                            if isinstance(b, TextBlock):
                                texts.append(b.text)

        await asyncio.wait_for(_ask(), timeout=timeout_s)
        outcome = "ok"
    except asyncio.TimeoutError:
        outcome = "timeout"
        return f"探针超时（{timeout_s:.0f}s 内模型没有回应）"
    except ClaudeSDKError as e:
        outcome = f"exception:{type(e).__name__}"
        return f"探针失败：{type(e).__name__}: {e}"[:300]
    finally:
        # 成本埋点（独立 site，不并进 fixer.fix：看得出探针打了几次、花多少）。绝不抛
        cost.record("fixer.probe_model_alive", rm, outcome)

    structured = infra_error_from_result(rm)
    if structured:
        return f"探针也失败：{structured}"
    joined = " ".join(texts)
    marker = detect_infra_error(joined)
    if marker:
        return f"探针也失败：{marker}"
    if not joined.strip():
        return "探针没有拿到任何回复"
    return ""          # 模型是活的


# ③ 最后一张网：特征串（黑名单，必漏，所以排在最后）
#
# ★★ 加词之前先读这条规则 ★★
#
# 这一层【只在模型一个字都没改时】才看。而「一个字都没改」恰恰是两种
# 【合法】情况：诊断层选了「重烧一次」，或者修复层判断这不是代码问题。
# 所以这一层的误报会精确落在最重要的几个 case 上，
# 而误报的后果是它们被当成噪声【从分母里剔掉】—— 静默销毁有效样本。
#
#   漏报：闭环多空转几轮，现象明显（反复 0 处改动），事后看得出来
#   误报：一个合法的 ASK_HUMAN 变成 INFRA_ERROR，直接从数据里消失
#
# **误报比漏报贵得多。** 所以这里的规则是：
#
#   ▸ 只收录【在本项目的领域里不可能出现】的字符串。
#
# 本项目的领域词汇包括：串口、USB、esptool、烧录、连接、超时、重试。
# 于是下面这些【绝对不能加】，哪怕它们看起来很像基础设施错误：
#
#   "failed to connect"   ← esptool 的原话就是 Failed uploading / Could not
#                            configure port，模型转述时几乎一定这么说
#   "unable to connect"   ← 同上（这条昨天误加了，已移除）
#   "timed out"           ← waitForHost() 有 3000ms 超时，讨论它就会说这个
#   "connection reset"    ← USB 重新枚举，领域内的正常描述
#   "max retries exceeded"← 烧录重试预算，领域内的正常描述
#
# 想扩这个表时，先问一句：**修复节点在正常干活时，可能说出这句话吗？**
# 会 → 不能加。不确定 → 不能加。
# 真正的判据在 ② infra_error_from_result()，不在这里。
INFRA_ERROR_MARKERS = (
    # 鉴权 —— 这些词在固件调试语境里不会出现
    "failed to authenticate", "oauth session expired", "invalid api key",
    "authentication_error", "permission_error",
    # 配额 / 限流 —— API 层面的概念，领域内没有
    "credit balance is too low", "rate limit", "usage limit",
    "overloaded_error", "overloaded",
    # 网络 —— 用【完整的、协议层】措辞，不用 "connect" 这种领域高频词
    "econnrefused", "connection reset by peer", "certificate verify failed",
    "max retries exceeded with url",          # urllib 的固定措辞
    "request timed out",                      # 不是裸的 "timed out"
    # 模型 / 服务端
    "issue with the selected model", "unrecognized_model",
    "internal server error", "service unavailable", "bad gateway",
)


def detect_infra_error(text: str) -> str:
    """文本里有没有基础设施失败的特征。有就返回那句话，没有返回空串。

    ⚠️ 这是黑名单，【必漏】。它只是第三道网——真正的判据是
    infra_error_from_result() 读的结构化字段。扩充这个元组永远只是
    亡羊补牢，不要指望它穷尽。
    """
    if not text:
        return ""
    low = text.lower()
    for m in INFRA_ERROR_MARKERS:
        if m in low:            # 元组里已全部小写
            return text.strip()[:300]
    return ""


# 唯一保留的护栏：模型有 Edit，所以要挡住它改判定规则和护栏本身
PROTECTED_FILES = {"test_spec.md", "config.py", "judge.py", "graph.py",
                   "fixer.py", "mcp_tools.py", "run.py"}

FIXER_PROMPT = """你是 ESP32 固件调试闭环里的【修复环节】。

你的唯一任务：读 {entry}，根据下面的失败信息修复它，然后停下。

严格约束：
- 只能改 {sketch_dir} 下的固件源码。禁止改判定规则、配置、闭环代码。
- 不要尝试编译、烧录、读串口 —— 那些由闭环的其他环节负责，你也没有这些工具。
- 改完直接停下，不要输出总结报告，不要说"我已经修好了"之类的话。
- 如果你判断这【不是代码能修的问题】（比如硬件接线、供电），不要乱改代码，
  直接说明理由并停下。
{docs_block}
{memory_block}
本轮失败信息：
{fix_hint}
"""


async def _guard_protected(input_data, tool_use_id, context):
    """PreToolUse hook：唯一保留的护栏。"""
    path = (input_data.get("tool_input") or {}).get("file_path", "")
    base = os.path.basename(path)
    if base in PROTECTED_FILES:
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": f"{base} 是判定规则/闭环代码，修复环节禁止修改。"}}
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "allow"}}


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
    from claude_agent_sdk import HookMatcher
    return ClaudeAgentOptions(
        add_dirs=_target_dirs(),  # 换了档案要够得着被测源码
        cwd=config.PROJECT_ROOT,
        # ★ 能力清单：没有 Bash、没有 MCP 工具。模型只能读和改文件。
        tools=["Read", "Edit", "Glob", "Grep"],
        allowed_tools=["Read", "Glob", "Grep", "Edit"],
        permission_mode="default",
        hooks={"PreToolUse": [HookMatcher(matcher="Edit|Write",
                                          hooks=[_guard_protected])]},
        model=config.model_for("fixer.fix"),
    )


async def fix(fix_hint: str, memory_block: str = "", log=print) -> dict:
    """让模型改一次代码。返回这一轮的结构化记录（进 State，供评测用）。

    memory_block：前几轮实际发生了什么。

    ★ 2026-09-20 加。在此之前 fixer 只收到一个 fix_hint 字符串 ——
    【真正动代码的那个节点，记忆最少】。第 3 轮的 fixer 完全不知道
    第 1、2 轮已经改过东西，于是可能把同一处改回来又改过去，
    或者重复一个已经被证明无效的修法。
    """
    edits: list[dict] = []
    texts: list[str] = []
    result_msg: ResultMessage | None = None
    outcome = "interrupted"      # 成本埋点用；初值不能是 ok，理由见 cost.record
    try:
        async with ClaudeSDKClient(options=_options()) as client:
            import os as _os
            import target as _tgt
            _t = _tgt.current()
            await client.query(FIXER_PROMPT.format(
                fix_hint=fix_hint,
                memory_block=(memory_block + "\n") if memory_block else "",
                # 入口路径从档案取。写死 sketch/sketch.ino 是占位固件的名字，
                # 换了被测工程之后会把模型引到不存在的文件上。
                entry=_os.path.join(_t.sketch_dir,
                                    _os.path.basename(_t.sketch_dir.rstrip("/")) + ".ino"),
                sketch_dir=_t.sketch_dir,
                docs_block=_tgt.docs_block()))
            async for msg in client.receive_response():
                if isinstance(msg, ResultMessage):
                    result_msg = msg
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            texts.append(block.text)
                            log(f"    [模型] {block.text.strip()[:120]}")
                        elif isinstance(block, ToolUseBlock):
                            log(f"    [工具] {block.name}")
                            if block.name in ("Edit", "Write"):
                                # 记下改了哪个文件、改成什么 —— 评测要的就是这个
                                edits.append({
                                    "file": (block.input or {}).get("file_path", ""),
                                    "old": str((block.input or {}).get("old_string", ""))[:400],
                                    "new": str((block.input or {}).get("new_string", ""))[:400],
                                })
        outcome = "ok"
    except ClaudeSDKError as e:
        outcome = f"exception:{type(e).__name__}"
        # ① 最确定的一道：SDK 层面就挂了（连不上、CLI 找不到、进程崩了）。
        # 原来这里不捕获，异常一路抛到 run_eval 的 try，记成「跑挂了」+
        # 行为正确=False —— 同样是把基础设施噪声写进了指标。
        msg = f"{type(e).__name__}: {e}"
        log(f"    ⚠️ SDK 异常（基础设施失败）：{msg[:140]}")
        return {"edits": [], "说明": msg[:800], "基础设施失败": msg[:300]}
    finally:
        # 成本埋点：只读 result_msg、绝不抛，不影响上面的返回值。
        # 放 finally = 每次调用恰好一条，且 rm 在异常前已收到时不会被记成「量不到」
        cost.record("fixer.fix", result_msg, outcome)

    joined = " ".join(texts)

    # 三道识别，从确定到模糊。②③ 要求「一个字都没改」才算——
    # 模型正常干活时，说明里完全可能提到 "rate limit"（比如它改的就是限流代码）。
    # ① 已经在上面的 except 里处理（抛异常直接返回）。
    infra, need_probe = infra_before_probe(result_msg, joined, len(edits))
    if need_probe:
        # ④ 前三道都没报，但一个字都没改 —— 这是【唯一】残余的可疑区间。
        # 两种可能：模型合法地决定不改（重烧一次 / 这不是代码问题），
        # 或者模型压根没答而错误措辞我没见过。用探针分开这两种。
        probe = await probe_model_alive()
        if probe:
            infra = f"模型 0 处改动，且存活探针失败 → {probe}"
    if infra:
        log(f"    ⚠️ 基础设施失败（不是 agent 的问题）：{infra[:120]}")
    return {"edits": edits, "说明": joined[:800], "基础设施失败": infra}
