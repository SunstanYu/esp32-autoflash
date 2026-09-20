"""闭环的工作记忆 —— 跨节点、跨轮次共享的那份事实。

【为什么需要单独一层】
每一次 diagnose / fixer 都是一个【全新的 SDK 会话】。上一轮的推理过程
不存在了，模型能记住的只有我们显式序列化进 prompt 的东西。

而 2026-09-20 审计发现，两个调模型的节点记忆都不够，且程度不同：

  · diagnose 拿到「第N轮选了什么」，但【没有实际改了什么】，
    也没有【改完之后发生了什么】——于是它可能连着三轮选「改代码」，
    每轮都不知道上轮动了哪里、为什么没用。
  · fixer 更糟：它只收到一个 fix_hint 字符串。
    【真正动代码的那个节点，记忆最少】——第 3 轮的 fixer 完全不知道
    第 1、2 轮已经改过东西了，于是可能把同一处改回来又改过去。

所以把记忆抽成一份，两边共用。判据是：
**一个新会话要想不重复前人的失败，最少需要知道什么。**

答案是四件事，缺一不可：
    判定说什么 → 上一步选了什么 → 【实际做了什么】 → 【结果如何】

中间两项就是之前缺的那两项。「选了什么」和「实际做了什么」必须分开记：
模型说要改代码而一个字都没动，是个重要信号，不说破的话
下一轮它会以为改过了。
"""
from __future__ import annotations


def timeline(decisions: list, rounds: list, keep: int = 3) -> str:
    """把前几轮拼成一条【时间线】喂回给模型。

    ★ 为什么要做这个（2026-09-20）
    每一轮 diagnose 都是一个【全新的 SDK 会话】，上一轮的推理过程不存在了。
    模型能记住的，只有我们显式序列化进 prompt 的那些东西。

    而第一版只塞了一行：

        第N轮：选了「改代码」—— <理由>

    没有【实际改了什么】（edits 存在 rounds 里，但从不回流），
    也没有【改完之后发生了什么】。于是模型可能连着三轮选「改代码」，
    每轮都不知道上轮动了哪里、为什么没用 —— 它在重复一个自己看不见的失败。

    这比「取证结果没喂回去」更严重：取证是新增能力，而这个是
    闭环本来就有、却一直没接上的信息。

    所以按轮次把四件事串起来：判定 → 选了什么 → 实际做了什么 → 结果如何。
    """
    by_round: dict = {}
    for r in rounds or []:
        by_round.setdefault(r.get("round", 0), {}).update(r)
    for d in decisions or []:
        by_round.setdefault(d.get("round", 0), {}).update(
            {"action": d.get("action"), "why": d.get("why"),
             "forensics": d.get("forensics")})

    if not by_round:
        return ""

    out = ["之前几轮发生了什么（这是你唯一的记忆 —— 每轮都是新会话）："]
    for rn in sorted(by_round)[-keep:]:
        r = by_round[rn]
        out.append(f"\n  第 {rn} 轮")
        if r.get("reason"):
            out.append(f"    判定：{str(r['reason'])[:160]}")
        if r.get("action"):
            out.append(f"    选了：{r['action']} —— {str(r.get('why',''))[:120]}")
        if r.get("forensics"):
            out.append(f"    申请取证：{r['forensics']}")

        fix = r.get("fix") or {}
        edits = fix.get("edits") or []
        if r.get("action") == "改代码" or edits:
            if not edits:
                # ★ 0 处改动是重要信号：模型说要改却没动手。
                # 不说出来的话，下一轮它会以为改过了。
                out.append("    实际改动：【0 处】—— 上一轮说要改代码，但一个字都没动")
            else:
                out.append(f"    实际改动：{len(edits)} 处")
                for e in edits[:3]:
                    import os as _os
                    out.append(f"      · {_os.path.basename(e.get('file',''))}: "
                               f"{str(e.get('old',''))[:70]}  →  {str(e.get('new',''))[:70]}")

        res = []
        if r.get("compile"):
            res.append(f"编译{r['compile']}")
        if r.get("flash"):
            res.append(f"烧录{r['flash']}")
        if r.get("serial_lines") is not None:
            res.append(f"串口 {r['serial_lines']} 行")
        if res:
            out.append(f"    结果：{' / '.join(res)}")
    return "\n".join(out) + "\n"


def working_memory(state: dict, keep: int = 3) -> str:
    """给调模型的节点用的一整块记忆。state 是 LangGraph 的 S。"""
    import json
    blocks = []
    tl = timeline(state.get("decisions") or [], state.get("rounds") or [], keep)
    if tl:
        blocks.append(tl)
    fx = state.get("forensics_result")
    if fx:
        blocks.append("已经查到的板子信息（别重复查）：\n  " +
                      json.dumps(fx, ensure_ascii=False)[:1200])
    return "\n".join(blocks)
