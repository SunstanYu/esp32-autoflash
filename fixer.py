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

import os

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                              ClaudeSDKClient, ClaudeSDKError, ResultMessage,
                              TextBlock, ToolUseBlock)

import config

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


# ③ 最后一张网：特征串（黑名单，必漏，所以排在最后）
#
# 第四轮评测撞出来的：OAuth 过期后，SDK 把
#   "Failed to authenticate: OAuth session expired and could not be refreshed"
# 当成模型的正常文本回复返回。闭环分不出来，于是【连改三轮、每轮 0 处改动】，
# 还白烧了板子，最后记成「agent 没修好」——
# 一次 token 过期就这样被写进了评测数字里。
#
# 被测系统失败（agent 判断错、改错）是数据；基础设施失败（鉴权、配额、网络）
# 是噪声。噪声必须当场停下并明确报出来，绝不能混进指标。
INFRA_ERROR_MARKERS = (
    # 鉴权
    "failed to authenticate", "oauth session expired", "invalid api key",
    "authentication_error", "permission_error",
    # 配额 / 限流
    "credit balance is too low", "rate limit", "quota", "usage limit",
    "overloaded",
    # 网络 / 连接
    "unable to connect", "econnrefused", "connection reset",
    "max retries exceeded", "certificate verify failed", "timed out",
    # 模型 / 服务端（实测：model 名写错时 SDK 的原话）
    "issue with the selected model", "unrecognized_model",
    "internal server error", "service unavailable",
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

你的唯一任务：读 sketch/sketch.ino，根据下面的失败信息修复它，然后停下。

严格约束：
- 只能改 sketch/ 目录下的固件源码。禁止改判定规则、配置、闭环代码。
- 不要尝试编译、烧录、读串口 —— 那些由闭环的其他环节负责，你也没有这些工具。
- 改完直接停下，不要输出总结报告，不要说"我已经修好了"之类的话。
- 如果你判断这【不是代码能修的问题】（比如硬件接线、供电），不要乱改代码，
  直接说明理由并停下。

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


def _options() -> ClaudeAgentOptions:
    from claude_agent_sdk import HookMatcher
    return ClaudeAgentOptions(
        cwd=config.PROJECT_ROOT,
        # ★ 能力清单：没有 Bash、没有 MCP 工具。模型只能读和改文件。
        tools=["Read", "Edit", "Glob", "Grep"],
        allowed_tools=["Read", "Glob", "Grep", "Edit"],
        permission_mode="default",
        hooks={"PreToolUse": [HookMatcher(matcher="Edit|Write",
                                          hooks=[_guard_protected])]},
        model=config.AGENT_MODEL,
    )


async def fix(fix_hint: str, log=print) -> dict:
    """让模型改一次代码。返回这一轮的结构化记录（进 State，供评测用）。"""
    edits: list[dict] = []
    texts: list[str] = []
    result_msg: ResultMessage | None = None
    try:
        async with ClaudeSDKClient(options=_options()) as client:
            await client.query(FIXER_PROMPT.format(fix_hint=fix_hint))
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
    except ClaudeSDKError as e:
        # ① 最确定的一道：SDK 层面就挂了（连不上、CLI 找不到、进程崩了）。
        # 原来这里不捕获，异常一路抛到 run_eval 的 try，记成「跑挂了」+
        # 行为正确=False —— 同样是把基础设施噪声写进了指标。
        msg = f"{type(e).__name__}: {e}"
        log(f"    ⚠️ SDK 异常（基础设施失败）：{msg[:140]}")
        return {"edits": [], "说明": msg[:800], "基础设施失败": msg[:300]}

    joined = " ".join(texts)

    # 三道识别，从确定到模糊。②③ 要求「一个字都没改」才算——
    # 模型正常干活时，说明里完全可能提到 "rate limit"（比如它改的就是限流代码）。
    # ① 已经在上面的 except 里处理（抛异常直接返回）。
    infra = infra_error_from_result(result_msg)          # ② 结构化，硬判据
    if not infra and not edits:
        infra = detect_infra_error(joined)               # ③ 特征串，兜底
    if infra and edits:
        # 结构化报错但确实改了东西 —— 记下来但不中止，让判定层用真实结果说话
        log(f"    ⚠️ 有 API 错误但模型仍改了 {len(edits)} 处，不中止：{infra[:80]}")
        infra = ""
    if infra:
        log(f"    ⚠️ 基础设施失败（不是 agent 的问题）：{infra[:120]}")
    return {"edits": edits, "说明": joined[:800], "基础设施失败": infra}
