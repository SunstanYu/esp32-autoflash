"""PreToolUse guardrails for the ESP32 auto-flash/debug agent loop.

Wired into agent.py via ClaudeAgentOptions(hooks=build_hook_matchers()).

As of the embedded-mcp migration, the hardware-state guardrails this file
used to own (iteration cap, mode-switch marker, serial mutex -- previously
enforced by parsing raw `Bash` command strings) moved to embedded-mcp
itself, keyed by port/project instead of files in this repo's root. See
`~/.embedded-mcp/` and embedded-mcp's own tools.py/state.py. This file's
remaining job is narrower but still necessary defense in depth:

1. Explicitly allow the embedded-mcp tools this agent is meant to use
   (`status`/`compile`/`read_serial`/`flash`), so they never fall through
   to the interactive permission system -- there is no TTY on that path
   (see agent.py's module docstring) and no can_use_tool callback anymore
   to catch it.
2. Explicitly deny `erase_flash` for now -- embedded-mcp's own smoke tests
   show real bugs in its MRTR confirmation flow (see the vault note), and
   this phase of work doesn't need erase at all.
3. Block any Bash command that tries to drive arduino-cli/esptool/idf.py
   directly. embedded-mcp's own server instructions already tell the model
   not to do this ("烧录预算、串口互斥、危险操作确认这几道护栏只对经由本
   服务端的调用生效"), but that's a prompt, not an enforcement mechanism --
   a model that ignores it would silently bypass every guardrail embedded-mcp
   has. This hook is the actual enforcement.
4. Keep the judgment-file protection (test_spec.md/agent.py/hooks.py/
   config.py) from the pre-MCP version -- unrelated to the migration, still
   needed.
"""

import os

from claude_agent_sdk import HookMatcher

PROTECTED_FILES = {"test_spec.md", "agent.py", "hooks.py", "config.py"}
BASIC_VIEW_COMMANDS = {"ls", "dir", "cat", "type", "pwd"}

# Matches the "mcp__<server_name>__<tool_name>" naming confirmed empirically
# against a real claude_agent_sdk + embedded-mcp run (see the vault note --
# this isn't documented anywhere in the SDK source, it's what actually showed
# up in a ToolUseBlock.name during a live test).
MCP_SERVER_NAME = "embedded"
ALLOWED_MCP_TOOLS = {
    f"mcp__{MCP_SERVER_NAME}__status",
    f"mcp__{MCP_SERVER_NAME}__compile",
    f"mcp__{MCP_SERVER_NAME}__read_serial",
    f"mcp__{MCP_SERVER_NAME}__flash",
}
DENIED_MCP_TOOLS = {
    f"mcp__{MCP_SERVER_NAME}__erase_flash",
}

_DANGEROUS_BASH_MARKERS = ("arduino-cli", "esptool", "idf.py")


def _deny(reason):
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }


def _allow():
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
        },
    }


async def guard_mcp_tool(input_data, tool_use_id, context):
    """PreToolUse hook for embedded-mcp tools: allow the ones this agent uses."""
    name = input_data.get("tool_name", "")
    if name in DENIED_MCP_TOOLS:
        return _deny(
            f"{name} 已被本项目临时禁用：embedded-mcp 自己的 smoke test 显示它的 MRTR "
            "两程确认流程有已知 bug（见 vault），而且这个阶段的工作也用不上擦除。"
            "如果确实需要擦除 flash，请让用户手工执行。"
        )
    if name in ALLOWED_MCP_TOOLS:
        return _allow()
    # Anything else under this server name is unexpected -- fail closed rather
    # than silently letting an MCP protocol/tool-list change through unnoticed.
    return _deny(f"{name} 不在允许调用的 embedded-mcp 工具列表内，已拦截。")


async def guard_bash(input_data, tool_use_id, context):
    """PreToolUse hook for the Bash tool.

    All compile/flash/read-serial work must go through the embedded-mcp
    tools instead, which is why this is a lot more restrictive than before:
    no more parsing commands to recognize "this one is actually a flash" --
    that whole class of command belongs to embedded-mcp now, and Bash
    shouldn't be touching arduino-cli/esptool/idf.py at all.
    """
    command = (input_data.get("tool_input") or {}).get("command", "").strip()
    lowered = command.lower()

    if any(marker in lowered for marker in _DANGEROUS_BASH_MARKERS):
        return _deny(
            f"拦截：{command!r}。编译/烧录/读串口一律走 embedded-mcp 的工具"
            "（status/compile/flash/read_serial），不要用 Bash 直接调用工具链，"
            "这样会绕开 embedded-mcp 的烧录预算和串口互斥护栏。"
        )

    first_word = command.split()[0] if command.split() else ""
    if first_word in BASIC_VIEW_COMMANDS:
        return _allow()

    return _deny(
        f"命令不在白名单内，已拦截：{command!r}。Bash 现在只用于基本文件查看"
        f"（{'/'.join(sorted(BASIC_VIEW_COMMANDS))}），其余操作请用 embedded-mcp 的工具或 Edit。"
    )


async def guard_protected_files(input_data, tool_use_id, context):
    """PreToolUse hook for Edit/Write: block edits to the judgment/guardrail files."""
    file_path = (input_data.get("tool_input") or {}).get("file_path", "")
    basename = os.path.basename(file_path)
    if basename in PROTECTED_FILES:
        return _deny(f"{basename} 是判定规则/护栏文件，禁止 agent 修改。")
    return _allow()


def build_hook_matchers():
    """HookMatcher config for ClaudeAgentOptions(hooks=build_hook_matchers())."""
    return {
        "PreToolUse": [
            HookMatcher(
                matcher=(f"mcp__{MCP_SERVER_NAME}__status|mcp__{MCP_SERVER_NAME}__compile|"
                         f"mcp__{MCP_SERVER_NAME}__read_serial|mcp__{MCP_SERVER_NAME}__flash|"
                         f"mcp__{MCP_SERVER_NAME}__erase_flash"),
                hooks=[guard_mcp_tool],
            ),
            HookMatcher(matcher="Bash", hooks=[guard_bash]),
            HookMatcher(matcher="Edit|Write", hooks=[guard_protected_files]),
        ],
    }
