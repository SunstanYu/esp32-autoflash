"""Phase 3: wires config/hooks/system_prompt into a real Claude Agent SDK loop.

Compile -> confirm flash mode -> upload -> confirm run mode -> read serial ->
judge against test_spec.md -> repeat or stop, per system_prompt.md.

Two layers of human-in-the-loop, doing different jobs:

- can_use_tool (confirm_mode_switch) gates a single tool call *within* a
  turn: hooks.py leaves `mode_confirm.py` calls undecided so they fall
  through here, and this blocks on a real terminal input() before letting
  them run. Verified against examples/tool_permission_callback.py -- this
  runs in agent.py's own process, not the CLI subprocess, so it can
  actually reach your terminal. The turn keeps going once you confirm.

- The recovery loop in main() handles the case a single tool call can't:
  the agent needs a *decision* from you (upload failed, iteration cap hit,
  a PASS condition is ambiguous), not just a mode-switch confirmation. Per
  the 2026-07-22 end-to-end test, the one-shot query() function ends the
  whole process after its first response -- there's no channel left for
  your answer to reach the same session. ClaudeSDKClient fixes that: each
  receive_response() call is one turn, and if the model's final message
  isn't the AGENT_DONE sentinel (see system_prompt.md), main() blocks on a
  real input() and feeds your reply back into the *same* session with
  another client.query(). This is also why AskUserQuestion isn't in the
  tool list any more -- the 2026-07-22 test confirmed the agent calls it,
  but headless mode never turns it into an answerable exchange. The model
  is instructed to just write a plain-text question and stop instead.
"""

import asyncio
import os

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)

import config
import hooks

AGENT_TOOLS = ["Bash", "Read", "Edit", "Glob", "Grep"]

# Deliberately excludes "Bash" and "Edit": hooks.py decides those explicitly
# per call, and the one case it leaves undecided (mode_confirm.py) needs to
# reach can_use_tool below, which allowed_tools would otherwise bypass.
PRE_APPROVED_TOOLS = ["Read", "Glob", "Grep"]

DONE_MARKERS = ("AGENT_DONE: PASS", "AGENT_DONE: STOP")
LOCAL_STOP_WORDS = {"stop", "quit", "exit", "q", "退出", "算了", "停止"}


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
    """Print a message; return the done-marker line if this turn just finished."""
    done = None
    if isinstance(message, AssistantMessage):
        for block in message.content:
            if isinstance(block, TextBlock):
                print(block.text)
                for marker in DONE_MARKERS:
                    if marker in block.text:
                        done = marker
            elif isinstance(block, ToolUseBlock):
                print(f"[tool] {block.name} {block.input}")
    elif isinstance(message, ResultMessage):
        status = "错误" if message.is_error else "完成"
        print(f"\n--- 本轮{status}：{message.num_turns} 轮内部工具调用，耗时 {message.duration_ms}ms ---")
    return done


async def _run_turn(client, prompt):
    """Send one message, print the response, return the done-marker if the loop is over."""
    await client.query(prompt)
    done = None
    async for message in client.receive_response():
        marker = _print_message(message)
        done = done or marker
    return done


async def main():
    options = build_options()
    prompt = "开始新一轮 ESP32 固件调试闭环：按 system_prompt.md 的流程走，从编译开始。"

    async with ClaudeSDKClient(options=options) as client:
        while True:
            done = await _run_turn(client, prompt)
            if done:
                print(f"\n=== 闭环结束：{done} ===")
                return

            reply = input(
                "\n>>> agent 在等你的回复（上面是它的说明/问题）。"
                "输入你的决定后回车继续；直接输入 stop/退出 结束本次运行...\n>>> "
            ).strip()
            if reply.lower() in LOCAL_STOP_WORDS:
                print("已在本地终止，没有再发消息给 agent。")
                return
            prompt = reply


if __name__ == "__main__":
    asyncio.run(main())
