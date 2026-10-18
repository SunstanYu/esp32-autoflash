"""PASS 复审：让模型读完整串口，给出它自己的看法。

【为什么需要这一层】
判定层是纯代码，好处是确定、可复现、可单测，评测的修复率才有意义。
代价是【只能判你事先想到的东西】。

2026-09-20 实测踩到这个代价：`⚠ sensor task stalled` 在串口里刷了一整屏，
四条判据一条都没碰到它 —— 不是崩溃关键字、不缺期望关键字、数值也没越界。
于是代码判 PASS、闭环成功结束，【模型根本没被叫醒】。
不是模型没发现，是没有人问过它。

补判据（fail_markers）只能解决「想到了但没写进代码」那一类。
「压根没想到」那一类，靠的只能是一双会读全文的眼睛。

【为什么以前让模型判会失败】
把串口原样丢给模型，它会看到：

    [DHT11] Failed to read from DHT11
    [TASK] storage not ready, record kept in RAM only
    [BAT] T13=HIGH

这三条在台面板上全是预期之内（没接传感器、没插卡、没接电池），
在田里的节点上却全是严重故障。**区分它们的信息不在日志里** ——
它是「这块板现在到底接了什么」的属性。不告诉模型，它只能猜，
而且每轮猜得可能不一样。

所以这里把档案里的 hardware_present / expected_absent 一并喂进去。
这不是「把判据换成散文又写一遍」—— 它声明的是台面事实，
声明一次即可，不用穷举所有可能的故障串。

【它改不改判定】
不改 outcome。outcome 仍然是代码给的，评测那 30 条用例的修复率
必须可复现。模型的意见单独记在 review 字段里，并在终端上打出来。
两者不一致时，那本身就是最值得看的信号：说明判据该补了。
"""
from __future__ import annotations

import json
import os

import config
import cost
import target as _target

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions,
                              ClaudeSDKClient, ClaudeSDKError, ResultMessage,
                              TextBlock)

PROMPT = """你在复审一次嵌入式固件的自动化测试。代码判据已经判它【通过】了，
你的任务是读完整的串口输出，看有没有判据没覆盖到的问题。

## 被测目标
{display_name}

## 这块板【实际接了什么】—— 很重要，别拿它当故障
已接入：{present}
【明知没接】：{absent}

没接的外设，它们的初始化失败 / 读数失败日志【属于预期】，不要报为问题。
判断一条日志是不是故障，先看它涉及的硬件在不在上面这两行里。

## 代码判据检查了什么（这些已经过了，不用重复检查）
{checks}

## 完整串口输出
{serial}

## 你要回答的
只找【判据没覆盖、但确实值得人看一眼】的东西。典型的有：
  · 某条告警反复出现，但和旁边的日志自相矛盾
  · 某个模块本该定期输出却停了
  · 数值在允许区间内，但趋势不对（比如堆在持续下降）
不要复述已经通过的判据，不要报上面声明为「没接」的硬件的失败。

严格按这个格式回答，不要有别的内容：

同意: 是|否
问题:
- <一行一条；没有就写「无」>
说明: <一到两句话>
"""


def _options() -> ClaudeAgentOptions:
    # 只读，而且【连 Read 都不给】—— 复审的判据就是那段串口文本本身。
    # 给它读源码反而会诱导它去讲代码逻辑，而不是盯着观察结果。
    #
    # ★ 2026-09-21：tools=[] 才是「一个工具都不给」。
    # 原来只写 allowed_tools=[]，那是【自动批准清单为空】，
    # 不等于【没有工具】—— 工具还在，只是每次要走许可流程。
    # 诊断节点就是栽在这个区别上（见 diagnose._options 的注释）。
    return ClaudeAgentOptions(cwd=config.PROJECT_ROOT,
                              tools=[],            # ★ 能力边界在这一行
                              allowed_tools=[],
                              model=config.model_for("review.review"))


def enabled() -> bool:
    """评测批跑关掉：判定必须纯代码，而且 30 条用例不该各多一次模型调用。"""
    v = os.environ.get("ESP32_AUTOFLASH_REVIEW")
    if v is not None:
        return v != "0"
    return os.environ.get("ESP32_AUTOFLASH_INTERACTIVE") != "0"


def _parse(text: str) -> dict:
    agree, issues, note = True, [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("同意:"):
            agree = "否" not in line
        elif line.startswith("- "):
            item = line[2:].strip()
            if item and item != "无":
                issues.append(item)
        elif line.startswith("说明:"):
            note = line[3:].strip()
    return {"同意": agree, "问题": issues, "说明": note}


async def review(serial: str, checks: dict, log=print) -> dict:
    """返回 {"同意": bool, "问题": [...], "说明": str}；调不通就返回 {}。"""
    if not serial.strip():
        return {}
    t = _target.current()
    prompt = PROMPT.format(
        display_name=t.display_name,
        present=", ".join(t.hardware_present) or "（档案未声明）",
        absent=", ".join(t.expected_absent) or "（档案未声明）",
        checks=json.dumps(checks, ensure_ascii=False)[:800],
        serial=serial[-12000:])          # 留尾部：异常通常出现在后面

    texts: list[str] = []
    rm: ResultMessage | None = None      # 只给成本埋点用，复审逻辑不看它
    outcome = "interrupted"
    try:
        async with ClaudeSDKClient(options=_options()) as client:
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, ResultMessage):
                    rm = msg
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock):
                            texts.append(b.text)
        outcome = "ok"
    except ClaudeSDKError as e:
        outcome = f"exception:{type(e).__name__}"
        # 复审挂了不该让整跑失败 —— 它是增量信息，不是判定依据。
        log(f"   （复审调用失败，跳过：{type(e).__name__}）")
        return {}
    finally:
        cost.record("review.review", rm, outcome)     # 绝不抛

    r = _parse("\n".join(texts))
    return r
