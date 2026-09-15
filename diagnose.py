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
from dataclasses import dataclass

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                              ClaudeSDKClient, TextBlock)

import config

# ─────────────────────────── 动作菜单（模型只能从这里选）
ACTIONS = {
    "改代码": "根据现有信息直接修改 sketch.ino。适用于：编译错误、"
              "或者故障原因已经明确（比如 backtrace 清楚指向某一行）。",
    "再采数据": "重新读一次串口，采集更长时间。适用于：信息不足以判断，"
                "比如疑似复位环但只看到片段、或输出被截断。",
    "查文档": "检索 ESP-IDF / ESP32-S3 技术手册，查某个 API 或寄存器怎么用。"
              "适用于：涉及具体外设寄存器配置、API 用法不确定。",
    "重烧一次": "不改代码，重新烧录一次。适用于：怀疑上次烧录没生效、"
                "或板子状态异常（注意：会消耗烧录预算）。",
    "升级给人": "停下来交给人。适用于：判断这不是代码能修的问题"
                "（接线、供电、硬件损坏），或连续尝试无进展。",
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
   {{"action": "动作名", "why": "一句话理由", "note": "给下一环节的补充信息（可省略）"}}
2. action 必须是上面五个之一，一字不差。
3. 不要选「改代码」仅仅因为它是默认选项 —— 如果信息不足，先「再采数据」；
   如果涉及寄存器/API 用法不确定，先「查文档」；
   如果判断这不是代码能修的（读数恒 0/NaN、疑似接线），直接「升级给人」。
4. 已经改了 {fix_round} 轮还没好，说明思路可能不对，考虑换个动作。
"""


@dataclass
class Decision:
    action: str
    why: str = ""
    note: str = ""
    raw: str = ""


def _options() -> ClaudeAgentOptions:
    # 诊断节点【不给任何工具】—— 它只做决策，不执行。
    # 执行由 LangGraph 的对应节点做，这样每个动作都在代码的掌控下。
    return ClaudeAgentOptions(
        cwd=config.PROJECT_ROOT,
        tools=[],
        allowed_tools=[],
        permission_mode="default",
        model=config.AGENT_MODEL,
    )


def _parse(text: str) -> Decision:
    """从模型输出里抠出 JSON。模型偶尔会加解释文字或代码围栏。"""
    m = re.search(r"\{[^{}]*\"action\"[^{}]*\}", text, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            act = str(d.get("action", "")).strip()
            if act in ACTIONS:
                return Decision(act, str(d.get("why", "")), str(d.get("note", "")), text)
        except json.JSONDecodeError:
            pass
    # 兜底：文本里提到哪个动作就用哪个
    for name in ACTIONS:
        if name in text:
            return Decision(name, "（从文本推断）", "", text)
    # 最后兜底：改代码（保持旧行为，不让闭环卡死）
    return Decision("改代码", "（模型输出无法解析，回退到默认动作）", "", text)


async def decide(*, fix_round: int, max_rounds: int, reason: str,
                 details: dict, fix_hint: str, history: list,
                 log=print) -> Decision:
    """让模型决定下一步。"""
    hist = ""
    if history:
        lines = []
        for h in history[-4:]:
            if "action" in h:
                lines.append(f"  第{h.get('round', '?')}轮：选了「{h['action']}」—— {h.get('why','')}")
        if lines:
            hist = "之前几轮的决策：\n" + "\n".join(lines) + "\n"

    actions_txt = "\n".join(f"  · {k}：{v}" for k, v in ACTIONS.items())
    prompt = PROMPT.format(
        fix_round=fix_round, max_rounds=max_rounds, reason=reason,
        details=json.dumps(details, ensure_ascii=False)[:600],
        history_block=hist, fix_hint=(fix_hint or "（无）")[:2500],
        actions=actions_txt)

    texts: list[str] = []
    async with ClaudeSDKClient(options=_options()) as client:
        await client.query(prompt)
        async for msg in client.receive_response():
            if isinstance(msg, AssistantMessage):
                for b in msg.content:
                    if isinstance(b, TextBlock):
                        texts.append(b.text)
    d = _parse("\n".join(texts))
    log(f"    [决策] {d.action} —— {d.why}")
    return d
