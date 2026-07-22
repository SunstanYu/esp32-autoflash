"""Phase 3: wires config/hooks/system_prompt into a real Claude Agent SDK loop.

Compile -> confirm flash mode -> upload -> confirm run mode -> read serial ->
judge against test_spec.md -> repeat or stop, per system_prompt.md.

Two layers of safety, doing different jobs:

- hooks.py (PreToolUse/PostToolUse) is stateless and fast: command whitelist,
  protected-file guard, iteration cap, serial mutex. It explicitly
  allow/deny's every Bash and Edit/Write call *except* `mode_confirm.py`
  invocations, which it deliberately leaves undecided.
- can_use_tool (below) is where that undecided case lands. It's the one
  place we've *verified* (against the SDK's own examples/tool_permission_
  callback.py) that a plain blocking input() reaches the real terminal this
  script runs in. So it's the actual enforcement point for "a human really
  did flip the board's mode switch" -- not a hope that the model remembered
  to call AskUserQuestion first.

Why not rely on AskUserQuestion alone: this board is driven by the CLI as a
subprocess with stdin/stdout as plain pipes (no TTY), and nothing in the
claude-agent-sdk-python source or examples documents how a tool that needs
genuine human input (as opposed to a yes/no permission decision) surfaces
in that headless mode. system_prompt.md still tells the agent to call
AskUserQuestion first for a readable, conversational confirmation -- if
that works it's a nicer UX; if it doesn't, the can_use_tool gate below is
still what actually stops the flash/read from happening without you.
"""

import asyncio
import os

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    query,
)

import config
import hooks

AGENT_TOOLS = ["Bash", "Read", "Edit", "Glob", "Grep", "AskUserQuestion"]

# Deliberately excludes "Bash" and "Edit": hooks.py decides those explicitly
# per call, and the one case it leaves undecided (mode_confirm.py) needs to
# reach can_use_tool below, which allowed_tools would otherwise bypass.
PRE_APPROVED_TOOLS = ["Read", "Glob", "Grep", "AskUserQuestion"]


def _load_system_prompt():
    path = os.path.join(config.PROJECT_ROOT, "system_prompt.md")
    with open(path, encoding="utf-8") as f:
        return f.read()


async def confirm_mode_switch(tool_name, tool_input, context):
    """can_use_tool: block on a real terminal confirmation before mode_confirm.py runs."""
    if tool_name == "Bash":
        command = (tool_input or {}).get("command", "").strip()

        if command.startswith("python mode_confirm.py flash"):
            input(
                "\n>>> Agent 即将烧录固件。请把板子切换到烧录模式"
                "（按住 BOOT/IO0，点一下 RESET/EN，再松开 BOOT）。\n"
                ">>> 完成后按 Enter 继续..."
            )
            return PermissionResultAllow()

        if command.startswith("python mode_confirm.py run"):
            input(
                "\n>>> Agent 即将读串口。请把板子切换回运行模式（点一下 RESET/EN）。\n"
                ">>> 完成后按 Enter 继续..."
            )
            return PermissionResultAllow()

    # Everything else should already have an explicit allow/deny from hooks.py.
    # Landing here means that didn't happen -- fail closed instead of guessing.
    return PermissionResultDeny(
        message=(
            f"未预期的工具调用落到了权限确认层：{tool_name} {tool_input!r}。"
            "hooks.py 应该已经明确 allow/deny 了这次调用，出现在这里说明护栏有遗漏。"
        )
    )


def build_options():
    return ClaudeAgentOptions(
        system_prompt=_load_system_prompt(),
        cwd=config.PROJECT_ROOT,
        tools=AGENT_TOOLS,
        allowed_tools=PRE_APPROVED_TOOLS,
        permission_mode="default",
        hooks=hooks.build_hook_matchers(),
        can_use_tool=confirm_mode_switch,
        model=config.AGENT_MODEL,
    )


def _print_message(message):
    if isinstance(message, AssistantMessage):
        for block in message.content:
            if isinstance(block, TextBlock):
                print(block.text)
            elif isinstance(block, ToolUseBlock):
                print(f"[tool] {block.name} {block.input}")
    elif isinstance(message, ResultMessage):
        status = "错误" if message.is_error else "完成"
        print(f"\n--- 会话{status}：{message.num_turns} 轮，耗时 {message.duration_ms}ms ---")


async def _prompt_stream(prompt):
    """Yield a streaming-mode prompt required by can_use_tool callbacks."""
    yield {
        "type": "user",
        "message": {"role": "user", "content": prompt},
    }


async def main():
    options = build_options()
    prompt = "开始新一轮 ESP32 固件调试闭环：按 system_prompt.md 的流程走，从编译开始。"

    async for message in query(prompt=_prompt_stream(prompt), options=options):
        _print_message(message)


if __name__ == "__main__":
    asyncio.run(main())
