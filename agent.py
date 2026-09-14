"""Wires config/hooks/system_prompt into a real Claude Agent SDK loop.

Compile -> flash -> read serial -> judge against test_spec.md -> repeat or
stop, per system_prompt.md. As of the embedded-mcp migration, compile/flash/
read_serial/status are no longer our own Bash-driven wrappers around
arduino-cli -- they're tools on the `embedded` MCP server (a separate local
project, github.com's local checkout at EMBEDDED_MCP_PATH below), connected
via ClaudeAgentOptions.mcp_servers. See hooks.py's module docstring and the
vault note ("为什么改用 embedded-mcp") for the full reasoning; the short
version is that embedded-mcp already solves per-port serial locking, a real
flash-iteration budget, and board-specific flash behavior (some boards
reset into bootloader on their own, some need a human to press BOOTSEL)
more robustly than this repo's own file-marker guardrails did, and it's
meant to be reused across this project's other boards later.

Two human-in-the-loop mechanisms remain, and they're doing different jobs
than in the pre-MCP version:

- Mode-switch confirmation is now embedded-mcp's own problem, not ours: its
  `flash` tool checks the board profile itself and either flashes straight
  away (auto_download_mode boards) or refuses with instructions for the
  model to relay to you, telling you to run `embedded-mcp confirm <port>`
  yourself in your own terminal once you've flipped the board into
  bootloader mode. There is no more can_use_tool callback gating a
  `mode_confirm.py` Bash call -- that script and the callback are both
  gone, because there's no in-session tool call left to gate. This is a
  real simplification, not a missing feature.

- The recovery loop in main() is still needed for everything else that
  requires a decision from you (flash failed, a `flash`/`erase_flash` call
  comes back asking you to run `embedded-mcp confirm` first, the iteration
  budget is exhausted, a PASS condition is ambiguous). Per the 2026-07-22
  end-to-end test, the one-shot query() function ends the whole process
  after its first response -- there's no channel left for your answer to
  reach the same session. ClaudeSDKClient fixes that: each receive_response()
  call is one turn, and if the model's final message isn't the AGENT_DONE
  sentinel (see system_prompt.md), main() blocks on a real input() and
  feeds your reply back into the *same* session with another client.query().
  This is also why AskUserQuestion still isn't in the tool list -- headless
  mode never turns it into an answerable exchange (confirmed on 2026-07-22).
"""

import asyncio
import os
import sys

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)

import config
import hooks

AGENT_TOOLS = ["Bash", "Read", "Edit", "Glob", "Grep"]

# Read/Glob/Grep are read-only, safe to pre-approve. Bash and Edit are
# deliberately left OUT: hooks.py's guard_bash/guard_protected_files give an
# explicit allow/deny for every call to those, which is authoritative and
# skips this list anyway -- leaving them out here is just documentation of
# "hooks.py decides these, not this list."
PRE_APPROVED_TOOLS = ["Read", "Glob", "Grep"]

DONE_MARKERS = ("AGENT_DONE: PASS", "AGENT_DONE: STOP")
LOCAL_STOP_WORDS = {"stop", "quit", "exit", "q", "退出", "算了", "停止"}


def _load_system_prompt():
    path = os.path.join(config.PROJECT_ROOT, "system_prompt.md")
    with open(path, encoding="utf-8") as f:
        return f.read()


def _embedded_mcp_server_config():
    # --allow-root widens the project-path whitelist (tools.py's Runtime._allowed)
    # beyond just the sketch/ dir passed as --project -- matches the .mcp.json
    # already checked into this repo for interactive `claude` sessions, so both
    # entry points agree on what the model's allowed to point project_dir at.
    args = ["-m", "embedded_mcp", "serve", "--project", config.SKETCH_DIR,
             "--allow-root", config.PROJECT_ROOT,
             "--budget", str(config.FLASH_BUDGET)]
    if config.EMBEDDED_MCP_BOARD:
        args += ["--board", config.EMBEDDED_MCP_BOARD]
    return {
        "type": "stdio",
        "command": sys.executable,
        "args": args,
        "env": {"PYTHONPATH": config.EMBEDDED_MCP_PATH},
    }


def build_options():
    return ClaudeAgentOptions(
        system_prompt=_load_system_prompt(),
        cwd=config.PROJECT_ROOT,
        tools=AGENT_TOOLS,
        allowed_tools=PRE_APPROVED_TOOLS,
        permission_mode="default",
        hooks=hooks.build_hook_matchers(),
        mcp_servers={hooks.MCP_SERVER_NAME: _embedded_mcp_server_config()},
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
    prompt = "开始新一轮 ESP32 固件调试闭环：按 system_prompt.md 的流程走，从 status 开始。"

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
