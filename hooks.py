"""PreToolUse/PostToolUse guardrails for the ESP32 auto-flash/debug agent loop.

Wired into agent.py (Phase 3) via ClaudeAgentOptions(hooks=build_hook_matchers()).
Every guard here is enforced from the tool call's own content -- state files
and command whitelisting -- not the agent's self-reported judgment about
whether it's safe to proceed. See test_spec.md for the separate PASS/fail
judgment rules; this file only decides what the agent is allowed to *run*.

Hook callback signature and HookMatcher/HookJSONOutput shapes follow the real
claude_agent_sdk API (verified against the SDK source + examples/hooks.py),
not the dataclass-style HookContext/HookResult used in an earlier draft of
this file, which doesn't exist in the actual package.
"""

import os

from claude_agent_sdk import HookMatcher

import config

PROTECTED_FILES = {"test_spec.md", "agent.py", "hooks.py", "config.py"}
BASIC_VIEW_COMMANDS = {"ls", "dir", "cat", "type", "pwd"}


def _command_allowed(command):
    if command.startswith("arduino-cli "):
        return True
    if command.startswith("python read_serial.py") or command.startswith("python mode_confirm.py"):
        return True
    first_word = command.split()[0] if command.split() else ""
    return first_word in BASIC_VIEW_COMMANDS


def _is_upload_command(command):
    return "arduino-cli" in command and "upload" in command


def _is_read_serial_command(command):
    return "read_serial.py" in command


def _is_serial_touching_command(command):
    return _is_upload_command(command) or _is_read_serial_command(command)


def _is_mode_confirm_command(command):
    return command.startswith("python mode_confirm.py")


def _read_iteration_count():
    if not os.path.exists(config.ITERATION_FILE):
        return 0
    with open(config.ITERATION_FILE) as f:
        return int(f.read().strip() or 0)


def _write_iteration_count(n):
    with open(config.ITERATION_FILE, "w") as f:
        f.write(str(n))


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


async def guard_bash(input_data, tool_use_id, context):
    """PreToolUse hook for the Bash tool: whitelist, mode gates, iteration cap, lock.

    `mode_confirm.py` calls are deliberately left undecided (return {}) instead
    of explicitly allowed: an explicit "allow" here would skip agent.py's
    can_use_tool callback entirely, and that callback is what actually blocks
    on real terminal input() to get a live human confirmation before a flash
    or run mode switch. Every other command gets an explicit allow/deny so it
    never falls through to that (comparatively expensive, interactive) path.
    """
    command = (input_data.get("tool_input") or {}).get("command", "").strip()

    if not _command_allowed(command):
        return _deny(
            f"命令不在白名单内，已拦截：{command!r}。"
            "只允许 arduino-cli / python read_serial.py / python mode_confirm.py / 基本文件查看命令。"
        )

    if _is_mode_confirm_command(command):
        return {}

    if _is_serial_touching_command(command) and os.path.exists(config.SERIAL_LOCK):
        return _deny("上一次烧录/读串口操作还没结束，不能并发占用同一 COM 口，请等它完成后再试。")

    if _is_upload_command(command):
        count = _read_iteration_count()
        if count >= config.MAX_ITERATIONS:
            return _deny(
                f"已达迭代上限 {config.MAX_ITERATIONS} 轮，为保护 flash 擦写寿命拦截本次烧录。"
                "请用 AskUserQuestion 问用户如何继续。"
            )
        if not os.path.exists(config.MODE_FLASH_MARKER):
            return _deny(
                "烧录前必须先确认已切换到烧录模式：调用 AskUserQuestion 问用户（按住 BOOT/IO0），"
                "用户确认后运行 `python mode_confirm.py flash`，再重试这次 upload。"
            )
        os.remove(config.MODE_FLASH_MARKER)
        _write_iteration_count(count + 1)
        open(config.SERIAL_LOCK, "w").close()
        return _allow()

    if _is_read_serial_command(command):
        if not os.path.exists(config.MODE_RUN_MARKER):
            return _deny(
                "读串口前必须先确认已切换回运行模式：调用 AskUserQuestion 问用户（按 RESET/EN），"
                "用户确认后运行 `python mode_confirm.py run`，再重试这次 read_serial.py。"
            )
        os.remove(config.MODE_RUN_MARKER)
        open(config.SERIAL_LOCK, "w").close()
        return _allow()

    return _allow()


async def release_serial_lock(input_data, tool_use_id, context):
    """PostToolUse: always release the mutex once a serial-touching Bash call finishes."""
    command = (input_data.get("tool_input") or {}).get("command", "").strip()
    if _is_serial_touching_command(command) and os.path.exists(config.SERIAL_LOCK):
        os.remove(config.SERIAL_LOCK)
    return {}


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
            HookMatcher(matcher="Bash", hooks=[guard_bash]),
            HookMatcher(matcher="Edit|Write", hooks=[guard_protected_files]),
        ],
        "PostToolUse": [
            HookMatcher(matcher="Bash", hooks=[release_serial_lock]),
        ],
    }
