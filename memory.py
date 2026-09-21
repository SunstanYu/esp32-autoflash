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
    每一次 diagnose / fixer 都是【全新的 SDK 会话】，上一轮的推理过程
    不存在了。模型能记住的只有我们显式序列化进 prompt 的东西。

    判据：**一个新会话要想不重复前人的失败，最少需要知道什么。**
    答案是四件事，缺一不可：
        判定说什么 → 上一步选了什么 → 【实际做了什么】 → 【结果如何】

    「选了什么」和「实际做了什么」必须分开记：模型说要改代码而一个字都没动，
    是个重要信号，不说破的话下一轮它会以为改过了。

    ★ 第一版的 bug（自审时发现）
    第一版按 round 号把 decisions 合进一个 dict，用 .update() 覆盖。
    但 **fix_round 只在修复节点 +1** —— 一轮里可以决策很多次：

        诊断 → 再采数据 → 诊断 → 取证 → 诊断 → 改代码   ← 全程同一个 round

    于是同轮的多次决策互相覆盖，只剩最后一次。实测：

        输入 [再采数据, 查板子(申请 verify_image), 改代码]
        输出 只有「改代码」

    **连取证申请一起丢了** —— 而那恰恰是「别重复查」要防的东西，
    丢了下一轮就会重复申请，白烧一次烧录预算。

    所以决策必须存成【有序列表】，不能按 round 合并。
    """
    facts: dict = {}          # round → 这一轮的事实（编译/烧录/串口/改动）
    acts: dict = {}           # round → 决策【列表】，保持顺序
    for r in rounds or []:
        facts.setdefault(r.get("round", 0), {}).update(r)
    for d in decisions or []:
        acts.setdefault(d.get("round", 0), []).append(d)

    all_rounds = sorted(set(facts) | set(acts))
    if not all_rounds:
        return ""

    out = ["之前几轮发生了什么（这是你唯一的记忆 —— 每轮都是新会话）："]
    for rn in all_rounds[-keep:]:
        r = facts.get(rn, {})
        out.append(f"\n  第 {rn} 轮")
        if r.get("reason"):
            out.append(f"    判定：{str(r['reason'])[:160]}")

        for d in acts.get(rn, []):
            line = f"    → 选了：{d.get('action')} —— {str(d.get('why', ''))[:120]}"
            if d.get("forensics"):
                line += f"（申请取证 {d['forensics']}）"
            out.append(line)

        fix = r.get("fix") or {}
        edits = fix.get("edits")
        # ★ 2026-09-21：修复环节【自己的说明】此前一直没渲染。
        # n_fix 把整个 out 存进 rounds（含「说明」），也传到了这里，
        # 但这个函数只读 edits —— 于是「上一轮想解决什么」从没到过下一轮眼前。
        # 哨兵扫（给每个入参一个独特字串，看它到不到得了 prompt）系统性抓到的。
        #
        # 为什么值得加：edits 是 old→70 字符→new 的文本片段，
        # 看得见【改了什么】看不见【想干什么】。而这个函数的判据本来就写着
        # 「一个新会话要想不重复前人的失败，最少需要知道什么」——
        # 前一次尝试的【目的】正是避免重复的关键。
        note = str(fix.get("说明") or "").strip()
        chose_edit = any(d.get("action") == "改代码" for d in acts.get(rn, []))
        if chose_edit or edits:
            if not edits:
                # 0 处改动是重要信号：说要改却没动手。
                # 不说出来的话，下一轮它会以为改过了。
                out.append("       实际改动：【0 处】—— 说要改代码，但一个字都没动")
            else:
                out.append(f"       实际改动：{len(edits)} 处")
                for e in edits[:3]:
                    import os as _os
                    out.append(f"         · {_os.path.basename(e.get('file', ''))}: "
                               f"{str(e.get('old', ''))[:70]}  →  "
                               f"{str(e.get('new', ''))[:70]}")
            # 放在改动【之后】：先看它做了什么，再看它说想做什么。
            # 0 处改动时这条尤其有用 —— 「说了一大段却一个字没动」
            # 比单纯一句「0 处」信息量大得多。
            if note:
                out.append(f"       它当时的说法：{note[:150]}")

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


def answers_block(answers: list, keep: int = 3) -> str:
    """人对模型提问的回答。

    只有一处渲染，诊断节点和修复节点共用 —— 两边措辞不一致的话，
    模型在两个节点看到的「事实」就不是同一份。
    """
    qa = [a for a in (answers or []) if a.get("答")]
    if not qa:
        return ""
    out = ["你问过人，人已经回答了（这是【人给的事实】，比你的推断可信；别再问同样的问题）："]
    for a in qa[-keep:]:
        out.append(f"  问：{a.get('问', '')}")
        out.append(f"  答：{a.get('答', '')}")
    return "\n".join(out) + "\n"


def working_memory(state: dict, keep: int = 3) -> str:
    """给调模型的节点用的一整块记忆。state 是 LangGraph 的 S。"""
    import json
    blocks = []
    tl = timeline(state.get("decisions") or [], state.get("rounds") or [], keep)
    if tl:
        blocks.append(tl)
    qa = answers_block(state.get("human_answers") or [], keep)
    if qa:
        blocks.append(qa)
    fx = state.get("forensics_result")
    if fx:
        blocks.append("已经查到的板子信息（别重复查）：\n  " +
                      json.dumps(fx, ensure_ascii=False)[:1200])
    return "\n".join(blocks)
