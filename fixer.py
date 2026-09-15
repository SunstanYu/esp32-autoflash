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
                              ClaudeSDKClient, TextBlock, ToolUseBlock)

import config

# ★ 基础设施失败的特征串（不是被测系统的失败，是跑测试这套东西自己坏了）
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
    "Failed to authenticate",
    "OAuth session expired",
    "Invalid API key",
    "credit balance is too low",
    "rate limit",
    "Unable to connect",
    "ECONNREFUSED",
)


def detect_infra_error(text: str) -> str:
    """文本里有没有基础设施失败的特征。有就返回那句话，没有返回空串。"""
    if not text:
        return ""
    low = text.lower()
    for m in INFRA_ERROR_MARKERS:
        if m.lower() in low:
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
    async with ClaudeSDKClient(options=_options()) as client:
        await client.query(FIXER_PROMPT.format(fix_hint=fix_hint))
        async for msg in client.receive_response():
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
    joined = " ".join(texts)
    infra = detect_infra_error(joined)
    if infra and not edits:
        log(f"    ⚠️ 基础设施失败（不是 agent 的问题）：{infra[:120]}")
    return {"edits": edits, "说明": joined[:800], "基础设施失败": infra}
