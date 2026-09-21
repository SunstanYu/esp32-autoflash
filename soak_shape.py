"""窗口之间的形状差分：抓「压根没人想到要检查」的那一类变化。

【为什么复活】
2026-09-20 我做过一版基线差分，当天又撤掉了，理由是：
「这个闭环每轮修复都在改固件，差分几乎每次都非空 ——
于是又变成一个天天喊狼来了的告警，正是它本来要解决的那个毛病。」

**在长时监视里这个理由不成立**：固件全程不变，比的是同一次运行里
窗口 N 和前面的窗口。工具是对的，之前放错了地方。

【它抓什么】
periodic 判据抓的是「你说过它必须在」；形状差分抓的是
「它以前在，现在没了」和「它以前没有，现在冒出来了」——
**不需要任何人预先声明**。长时测试里最值钱的信号往往属于后者。

【成败在归一化】
固件日志里到处是变动的数值。逐字比会把每一行都当成「新出现」，
噪声淹没信号。抹成占位符之后比的是【行的形状】，具体读数交给趋势判据。
"""
from __future__ import annotations

import re

# ★ 必须【单遍交替匹配】。
#
# 分两遍（先抹 hex 再抹数字）的话，第二遍会吃掉第一遍的产物：
#     0x4200abcd --(hex)--> 0xX --(num)--> #xX
# 因为占位符 "0xX" 里那个 0 本身就是数字。这是正则替换的经典坑 ——
# 替换出来的文本会参与后续匹配。
#
# 交替里 hex 写在前面，所以 "0x42" 整体命中 hex，
# 而不是被拆成 "0" + "x42"。
_TOKEN = re.compile(r"0x[0-9a-fA-F]+|\d+(?:\.\d+)?")
_WS = re.compile(r"\s+")


def canon(line: str) -> str:
    line = _TOKEN.sub(lambda m: "0xX" if m.group(0)[:2].lower() == "0x" else "#", line)
    return _WS.sub(" ", line).strip()


def shapes(text: str) -> set[str]:
    return {c for c in (canon(l) for l in (text or "").splitlines()) if c}


def summary(windows, spec, *, head_frac: float = 0.2, min_each: int = 2) -> dict:
    """比「前 head_frac 的窗口」和「后 head_frac 的窗口」的形状并集。

    ★ 为什么用【并集】而不是「窗口 1 vs 窗口 N」：
    低频行（比如 30 秒才出现一次的采样块）不会每个窗口都有，
    逐窗口比的话它会在大部分窗口里显示成「不见了」—— 每窗口一条假阳性。
    取一段窗口的并集就能吸收这种相位差。

    ★ 这也是原版 update() 那条「差分非空就不刷新基线」规则的替代。
    那条规则在 soak 里会让一个持续渐变的现象在第一次变化后
    每个窗口都报同一条。取首尾两段就没有这个问题。

    热身窗口不参与 —— 启动日志是一次性的，否则整屏「不见了」。
    """
    steady = [w for w in windows
              if getattr(w, "phase", "steady") == "steady" and getattr(w, "judgable", True)]
    n = len(steady)
    k = max(min_each, int(n * head_frac))
    if n < 2 * min_each:
        # 「没有可比对象」和「没有差异」必须说得不一样 ——
        # 第一版两者都返回空，人分不清是没话说还是没得比
        return {"status": "窗口不足", "detail": f"可判窗口 {n} 个，至少要 {2 * min_each} 个"}

    head: set[str] = set()
    tail: set[str] = set()
    first_seen: dict[str, int] = {}
    for w in steady[:k]:
        head |= shapes(w.body)
    for w in steady:
        for sh in shapes(w.body):
            first_seen.setdefault(sh, w.idx)
    for w in steady[-k:]:
        tail |= shapes(w.body)

    benign = {canon(b) for b in (spec.benign_lines or ())}

    def _keep(sh: str) -> bool:
        return not any(b and b in sh for b in benign)

    added = sorted(x for x in (tail - head) if _keep(x))
    gone = sorted(x for x in (head - tail) if _keep(x))
    return {"status": "有差异" if (added or gone) else "一致",
            "新出现": [{"shape": a, "首见窗口": first_seen.get(a)} for a in added],
            "不见了": gone, "对比": f"前 {k} 窗 vs 后 {k} 窗（共 {n} 个可判窗口）"}


def describe(d: dict, limit: int = 6) -> str:
    """渲染给人看。四种状态说法必须各不相同。"""
    st = d.get("status")
    if st == "窗口不足":
        return f"（{d.get('detail')}，这次没做形状差分）"
    if st == "一致":
        return f"（{d.get('对比')}：形状一致，没有新出现也没有消失的行）"
    out = [d.get("对比", "")]
    add, gone = d.get("新出现") or [], d.get("不见了") or []
    if add:
        out.append("新出现：")
        out += [f"    + [窗口 {a['首见窗口']}] {a['shape'][:110]}" for a in add[:limit]]
        if len(add) > limit:
            out.append(f"    …还有 {len(add) - limit} 条")
    if gone:
        out.append("不见了：")
        out += [f"    - {g[:110]}" for g in gone[:limit]]
        if len(gone) > limit:
            out.append(f"    …还有 {len(gone) - limit} 条")
    return "\n".join(out)
