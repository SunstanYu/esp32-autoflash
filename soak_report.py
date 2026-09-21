"""soak 报告：终端摘要 + runs/soak-<id>.md。

【一份只说「没问题」的报告，和没有报告是一样的】
所以每一节都要回答「查了什么、看到了什么」，而不只是给个结论：

  · 每条判据都要出现在表里，哪怕它通过了 —— 没出现 = 这次没查
  · 「通过」必须带【余量】数字，否则读的人不知道离出事还有多远
  · 「未能判定」不能混进「通过」—— 那是把「我这次其实没查成」说出口
  · 最后一节交代本次观察的【局限】，不能省

最后一条尤其重要。2026-09-20 这个项目栽过的所有跟头，
归根到底都是「断言通过了，而它验的不是真正要保证的事」。
一份不交代自己局限的报告是同一个形状。

渲染骨架照搬 eval/report.py:81-138：同一份数据出终端和 markdown
两种形态，靠一个 md 布尔分叉。
"""
from __future__ import annotations

import time

import soak_shape

_MARK = {"pass": "✅", "watch": "⚠️", "fatal": "❌", "undecided": "⁇"}


def pct(a, b) -> str:
    return f"{a}/{b} = {100*a//b if b else 0}%"


def _fence(md: bool) -> str:
    return "" if md else ""


def render(run, *, md: bool = False) -> str:
    """md=False 出终端摘要，md=True 出完整报告。"""
    sp = run.spec
    L: list[str] = []
    add = L.append

    ok_w = [w for w in run.windows if w.shape == "ok" and w.phase == "steady"]
    steady = [w for w in run.windows if w.phase == "steady"]
    trunc = [w for w in steady if w.truncated]
    absent = [w for w in steady if w.shape in ("absent", "error")]
    cover = 100 * run.listened_s / run.wall_s if run.wall_s else 0

    if md:
        add(f"# Soak 报告 · {sp.target} · "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(run.started))}\n")

    icon = {"PASS": "✅", "WATCH": "⚠️", "FATAL": "❌"}.get(run.outcome, "🔌")
    add(f"**结论：{icon} {run.outcome} —— {run.message}**\n")

    hard = [f for f in run.findings if f.level == "fatal"]
    watch = [f for f in run.findings if f.level == "watch"]
    if hard or watch:
        for f in (hard + watch)[: (99 if md else 3)]:
            add(f"- {_MARK['fatal' if f.level == 'fatal' else 'watch']} "
                f"**{f.title}**：{f.detail}"
                + (f"（窗口 {f.window}）" if f.window is not None else ""))
            if md and f.evidence.get("理由"):
                add(f"  - 判据理由：{f.evidence['理由']}")
        add("")

    # ★ 章节序号用计数器，不手写。
    # 「取证」那节没有取证时整节不出现，手写序号就会在中间留个洞 ——
    # 实测跑出来过「三、… 五、局限」。第一次修的时候我改成了 f"{_n}、"，
    # 于是变成「三、… 4、局限」，中文数字里混进阿拉伯数字，
    # 一个洞换成了另一个洞。这次让序号只有一个来源。
    _CN = "一二三四五六七八九"
    _sec = [0]

    def sec(title_md, title_term=None):
        _sec[0] += 1
        add(f"## {_CN[_sec[0] - 1]}、{title_md}" if md else (title_term or title_md))

    # ── 这次查了什么 ──────────────────────────────────────
    sec("这次监视查了什么", "查了什么：")
    add("")
    if md:
        add("「数据来源」决定这条结论有多硬：**全量** = 服务端在截断前算的；"
            "**正文** = 只看到每窗口尾部 4000 字符。\n")
        add("| 判据 | 结果 | 数据来源 | 可判窗口 |")
        add("| --- | --- | --- | --- |")
    for r in run.rules:
        mark = _MARK.get(r.verdict, "·")
        if md:
            add(f"| {r.name} | {mark} {r.detail} | {r.source} | "
                f"{r.judgable}/{r.total} |")
        else:
            add(f"  {mark} {r.name:14s} {r.detail}")
    add("")

    # ── 覆盖率 ────────────────────────────────────────────
    sec("观察覆盖率", "覆盖率：")
    rows = [
        ("计划 / 实际", f"{sp.total_s/60:.0f} min / {run.wall_s/60:.1f} min"
                        f"（{len(steady)} 个稳态窗口 + 1 个热身窗）"),
        ("实际采集", f"{run.listened_s/60:.1f} min → 覆盖 {cover:.1f}%"),
        ("窗口间隙", f"{(run.wall_s - run.listened_s)/60:.1f} min"
                     "（板子在跑，但没人在听）"),
        ("正文截断", f"{len(trunc)}/{len(steady)}"
                     + (f"（最大正文 {max((len(w.body) for w in ok_w), default=0)} B）"
                        if ok_w else "")),
        ("端口缺席", f"{len(absent)}/{len(steady)} 个窗口"),
        ("端口", run.port or "（未知）"),
    ]
    if md:
        add("")
        add("| | |")
        add("| --- | --- |")
        for k, v in rows:
            add(f"| {k} | {v} |")
    else:
        for k, v in rows[:3]:
            add(f"  {k}：{v}")
    add("")

    # ── 没想到的变化 ──────────────────────────────────────
    if md:
        sec("没想到的变化（形状差分，不改结论）")
        add("")
        add(soak_shape.describe(run.shape))
        add("")
        add("> 这一节比的是**形状**（数字已抹成占位符），不是含义。"
            "它抓的是「压根没想到要检查」的那一类 —— "
            "值得固化的，请写进 soak.yaml 的 periodic 或 fail_markers。")
        add("")

    # ── 取证（没有取证时这一节整节不出现）────────────────
    if md and run.forensics:
        sec("取证")
        add("")
        for k, v in run.forensics.items():
            add(f"- **{k}**：{str(v)[:400]}")
        add("")

    # ── 局限 ──────────────────────────────────────────────
    sec("本次观察的局限（读结论前先读这段）", "局限：")
    add("")
    lim = [
        f"**采样不是全程录制。** {run.wall_s/60:.1f} 分钟里实际在听 "
        f"{run.listened_s/60:.1f} 分钟（{cover:.1f}%）。剩下的分散在窗口间隙里，"
        f"板子照跑，但那段时间发生的事这份报告一个字都没有。",
        "**窗口间端口是关着的**，此时固件的 `Serial.write` 立即返回 0，"
        "输出被丢弃但**不阻塞固件** —— 间隙只让你看不见，不改变被测对象。",
        f"**每窗口正文只保留尾部 4000 字符**，且按字符切不按行切"
        f"（首行残行已丢弃）。本次 {len(trunc)}/{len(steady)} 个窗口被截断"
        + ("，被截断的那些窗口，正文类判据的结论只到「未能判定」。"
           if trunc else "，所以正文类判据这次是满效的。"),
        "**只有四项是全量可信的**：行数、是否为空、崩溃关键字命中、"
        "复位标记次数 —— 它们在服务端截断【之前】算，其余全部基于截断后的正文。",
        f"**判据只能判声明过的东西。** 生效的就是上面那 {len(run.rules)} 条。"
        "没写进 soak.yaml 或档案的，这次没有被检查过。",
        f"**一次烧录 = 一次观察。** 本报告只对这一次构建 + `{sp.source}` 成立。",
    ]
    for i, s in enumerate(lim if md else lim[:3], 1):
        add(f"{i}. {s}" if md else f"  · {s[:110]}")
    add("")

    if md:
        add("## 附录")
        add("")
        add(f"- 复现：`ESP32_AUTOFLASH_TARGET={sp.target} "
            f".venv/bin/python soak.py {run.argv}`")
        add(f"- 意图文件：`{sp.source}`")
        add(f"- 逐窗口原始数据：`runs/soak-{run.id}.json`")
        if sp.intent:
            add("")
            add("### 意图（来自 soak.yaml）")
            add("")
            add("```")
            add(sp.intent)
            add("```")
    else:
        add(f"  完整报告见 runs/soak-{run.id}.md")
    return "\n".join(L)


def write(run, out_dir) -> str:
    import pathlib
    d = pathlib.Path(out_dir)
    d.mkdir(exist_ok=True)
    p = d / f"soak-{run.id}.md"
    p.write_text(render(run, md=True), encoding="utf-8")
    return str(p)
