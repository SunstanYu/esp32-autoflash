"""长时监视的判据：把一串采集窗口判成「通过 / 告警 / 致命」。

【为什么不能直接复用 judge.judge_serial】
它假定「一次采集 = 一次完整启动 + 稳态」。soak 的任意中间窗口都可能
恰好没采到某个低频关键字，于是 `③期望关键字` 会判 AUTO_FIX 并给出
「请检查 sketch.ino 是否打印了它」—— 而代码根本没问题。
`①非空` 在深睡窗口同理，`④数值范围` 只看最后一个样本也同理。

所以窗口判据重写，但复用它的数据结构（Verdict / Judgment / todo）
和下游（bootinfo / backtrace / coredump）。

【最重要的一个决定：三态而非二态】
每条正文类判据在每个窗口的结果是 **命中 / 未命中 / 不可判**，不是 true/false。

    不可判 = 窗口不是 ok（缺席/被占/异常），或者正文被截断且没命中

「命中」永远可信 —— 存在性是单调的，截断只会让你看漏、不会让你看多。
「未命中」在截断窗口里不可信。把不可判当成未命中，就会把
「我这次没看清」报成「它停了」。

报告里每条规则都要写出【可判窗口 / 总窗口】。超过一半不可判的规则，
结论是「未能判定」而不是「通过」—— 那是把「我这次其实没查成」说出口。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import bootinfo as _bi

# 服务端 tail() 截断时贴的前缀（embedded_mcp/util.py:17）
_TRUNC_RE = re.compile(r"^…（已省略前 (\d+) 字符）\n?")


# ─────────────────────────────────────────────── 窗口

@dataclass
class Window:
    """一次采集的归一化结果。

    shape 是四种返回形状的归一：
      ok     正常拿到输出
      absent 端口不在（检测不到开发板 / 打不开）→ 深睡或真死
      busy   串口被别的程序占着 → 【基础设施问题，不是固件的】
      error  工具内部异常穿透（采集中途设备消失，serialio 的 try 只有 finally）
             —— 这第三种形状没有 拒绝原因/输出/行数/客观统计，
             不显式处理就会 KeyError 或被静默当成空窗口
    """
    idx: int
    phase: str                    # settle | steady
    shape: str
    requested_s: float
    wall_s: float
    body: str = ""
    lines: int = 0
    empty: bool = True
    crash_hits: tuple = ()
    n_reset: int | None = None
    reset_src: str = ""
    truncated: bool = False
    dropped_chars: int = 0
    note: str = ""
    port: str = ""

    @property
    def judgable(self) -> bool:
        """正文类判据在这个窗口能不能下结论。"""
        return self.shape == "ok" and not self.truncated

    @property
    def listened_s(self) -> float:
        """真正在听的秒数。窗口间隙不算 —— 那段时间板子在跑但没人听。"""
        return self.wall_s if self.shape in ("ok", "error") else 0.0


def observe(r: dict, *, idx: int, phase: str, requested_s: float,
            wall_s: float) -> Window:
    """把 read_serial 的四种返回形状归一成一个 Window。"""
    mk = lambda **kw: Window(idx=idx, phase=phase, requested_s=requested_s,
                             wall_s=wall_s, **kw)

    # ★ 第三种形状：工具内部异常。没有 拒绝原因/输出/行数/客观统计。
    if "错误" in r and "拒绝原因" not in r:
        return mk(shape="error", note=str(r.get("错误"))[:200])

    why = r.get("拒绝原因")
    if why:
        # 串口被占是【我们这套东西自己的问题】，不能记成固件异常 ——
        # 和 eval/report.py 把基础设施失败剔出分母是同一个道理
        shape = "busy" if "占用" in why else "absent"
        return mk(shape=shape, note=str(why)[:200])

    body = r.get("输出", "") or ""
    dropped = 0
    m = _TRUNC_RE.match(body)
    if m:
        dropped = int(m.group(1))
        body = _TRUNC_RE.sub("", body, count=1)
        # 按【字符】切的，所以留下来的第一行几乎总是残行。
        # 不丢掉它，形状差分会把它当成「从没见过的形状」，每窗口一条假阳性。
        nl = body.find("\n")
        body = body[nl + 1:] if nl >= 0 else ""

    stats = r.get("客观统计") or {}
    # 「键不存在」才回退，「键存在且为 0」是权威答案（judge.py 那个 or 的坑）
    if "复位标记出现次数" in stats:
        n_reset, src = int(stats["复位标记出现次数"]), "全量统计"
    else:
        n_reset, src = len(_bi._RST_RE.findall(body)), "正文（已截断，可能少数）"

    return mk(shape="ok", body=body, lines=int(r.get("行数") or 0),
              empty=bool(stats.get("输出为空", not r.get("行数"))),
              crash_hits=tuple(stats.get("崩溃关键字命中") or ()),
              n_reset=n_reset, reset_src=src,
              truncated=bool(m), dropped_chars=dropped,
              port=r.get("端口", ""))


# ─────────────────────────────────────────────── 结论

@dataclass
class Finding:
    kind: str                     # crash | reset_loop | marker | silence | port | trend | floor
    level: str                    # fatal | watch
    title: str
    detail: str
    window: int | None = None
    evidence: dict = field(default_factory=dict)


@dataclass
class RuleResult:
    name: str
    verdict: str                  # pass | watch | fatal | undecided
    detail: str
    judgable: int = 0
    total: int = 0
    source: str = "正文"          # 正文 | 全量


# ─────────────────────────────────────────────── 单窗口（致命类）

def judge_window(w: Window, spec, *, steady_only: bool = True) -> list[Finding]:
    """单个窗口的致命判据。返回空列表表示这一窗没问题。

    优先建在【全量可信】的四项上（行数/输出为空/崩溃关键字/复位标记次数）——
    它们是服务端在 tail() 截断【之前】算的。正文只当补充证据，
    而且凡是基于正文的结论都要标注口径。
    """
    out: list[Finding] = []
    if w.shape in ("busy",):
        return out                # 基础设施问题，由调用方处理
    if w.shape != "ok":
        return out                # 缺席/异常窗口由跨窗口判据处理

    # ① 崩溃 —— 全量，服务端全窗扫描。不在正文上重扫：
    #    正文只有尾部，而 panic 在原生 USB 上本来就常常到不了主机
    if w.crash_hits:
        out.append(Finding("crash", "fatal", "崩溃关键字",
                           f"命中 {list(w.crash_hits)}",
                           w.idx, {"来源": "全量统计"}))

    # ② 复位环 —— 计数用全量，归因用正文解码
    seen = _bi.all_resets(w.body)
    live = [c for c in seen
            if c.get("指向") not in ("host",)
            and c.get("复位原因") not in spec.ignore_reset_codes]
    if (w.n_reset or 0) >= spec.reset_loop_count and (live or not seen):
        codes = "、".join(c.get("复位原因", "?") for c in seen) or "（正文里没解出复位码）"
        out.append(Finding("reset_loop", "fatal", "复位环",
                           f"rst×{w.n_reset}（{w.reset_src}），解出：{codes}",
                           w.idx, {"计数口径": w.reset_src, "复位码": codes}))
    elif steady_only and w.phase == "steady" and live:
        out.append(Finding("reset_loop", "fatal", "稳态阶段出现非正常复位",
                           "、".join(f"{c['复位原因']}（{c['指向']}）" for c in live),
                           w.idx, {"计数口径": w.reset_src}))

    # ③ 致命标记 —— 只能在正文上匹配，所以【会漏头部】，口径要标注
    hit = [m for m in spec.fail_markers if m in w.body]
    if hit:
        out.append(Finding("marker", "fatal", "出现致命标记", f"{hit}", w.idx,
                           {"来源": "正文（已截断）" if w.truncated else "正文（完整）"}))
    return out


# ─────────────────────────────────────────────── 跨窗口

def _median(xs: list[float]) -> float:
    s = sorted(xs)
    return s[(len(s) - 1) // 2] if s else 0.0     # 下中位数，不做浮点平均


def _theil_sen(pts: list[tuple[float, float]]) -> float:
    """所有点对斜率的下中位数。对离群窗口稳健，而且完全确定。"""
    sl = [(b[1] - a[1]) / (b[0] - a[0])
          for i, a in enumerate(pts) for b in pts[i + 1:] if b[0] != a[0]]
    return _median(sl) if sl else 0.0


def judge_run(windows: list[Window], spec) -> tuple[list[Finding], list[RuleResult]]:
    """跨窗口判据。纯函数、幂等：同样的输入连调两次结果完全相同。"""
    steady = [w for w in windows if w.phase == "steady"]
    findings: list[Finding] = []
    rules: list[RuleResult] = []

    # ── 周期性缺席（最重要的一类）───────────────────────────
    for p in spec.periodic:
        judg = [w for w in steady if w.judgable]
        # 只在【连续可判】的段里累计静默秒数。
        # 不可判窗口打断静默段，既不延长也不跨越 —— 宁可漏报不误报，
        # 漏掉的那部分由 line_rate 那条兜底。
        longest, cur, first = 0.0, 0.0, None
        worst_at = None
        for w in steady:
            if not w.judgable:
                cur, first = 0.0, None
                continue
            if p.hits(w.body) > 0:
                cur, first = 0.0, None
                continue
            if first is None:
                first = w.idx
            cur += w.listened_s
            if cur > longest:
                longest, worst_at = cur, first
        if longest >= p.max_gap_s:
            findings.append(Finding(
                "silence", "fatal", f"周期性输出停止：{p.name}",
                f"连续静默 {longest:.0f}s ≥ 阈值 {p.max_gap_s:g}s", worst_at,
                {"判据来源": "soak.yaml", "理由": p.why}))
            v, d = "fatal", f"静默 {longest:.0f}s ≥ {p.max_gap_s:g}s"
        elif len(judg) < max(1, len(steady) // 2):
            v, d = "undecided", f"可判窗口不足（{len(judg)}/{len(steady)}）"
        else:
            margin = 100 * (1 - longest / p.max_gap_s) if p.max_gap_s else 100
            v, d = "pass", f"最长静默 {longest:.0f}s / 阈值 {p.max_gap_s:g}s（余量 {margin:.0f}%）"
        rules.append(RuleResult(p.name, v, d, len(judg), len(steady)))

    # ── 趋势 ────────────────────────────────────────────────
    for t in spec.trend:
        pts: list[tuple[float, float]] = []
        elapsed = 0.0
        for w in steady:
            # ★ 时间轴用【计划时长】而不是实测 wall_s。
            #
            # 实测值在假 MCP 下接近 0（瞬间返回），x 轴一塌缩，
            # Theil–Sen 的分母就变成微秒级，斜率炸成 1e16/小时 ——
            # 第一版就是这样，而且它还「通过」了。
            #
            # 计划时长是确定的、与主机快慢无关，也正是「第几分钟」
            # 这件事在报告里的含义。覆盖率单独报，不混进趋势。
            elapsed += w.requested_s
            if t.source == "line_rate":
                # 速率仍然用实测秒数（它是「每秒多少行」的真实分母），
                # 但窗口太短时这个比值没有意义，跳过。
                if w.shape == "ok" and w.wall_s >= 1.0:
                    pts.append((elapsed, w.lines / w.wall_s))
                continue
            if not w.judgable:
                continue
            vs = t.values(w.body)
            if not vs:
                continue
            pts.append((elapsed, {"median": _median, "min": min,
                                  "max": max, "value": _median}[t.stat](vs)))
        src = "全量" if t.source == "line_rate" else "正文"
        if len(pts) < t.min_windows:
            rules.append(RuleResult(t.name, "undecided",
                                    f"样本不足（{len(pts)}/{t.min_windows} 窗）",
                                    len(pts), len(steady), src))
            continue

        slope_h = _theil_sen(pts) * 3600.0
        k = max(1, len(pts) // 3)
        net = _median([v for _, v in pts[:k]]) - _median([v for _, v in pts[-k:]])
        # ★ 两条【同时】成立才告警：斜率对端点敏感，净落差对中段形状不敏感。
        #   真泄漏两条都满足；一次抖动只满足一条。
        fired = (-slope_h >= t.max_drop_per_hour > 0) and (net >= t.min_net_drop > 0)
        if fired:
            findings.append(Finding(
                "trend", "watch", f"趋势告警：{t.name}",
                f"{slope_h:+.0f}/小时（阈值 {-t.max_drop_per_hour:+.0f}），"
                f"首尾净落差 {net:+.0f}（阈值 {t.min_net_drop:+.0f}）",
                None, {"判据来源": "soak.yaml", "理由": t.why}))
        # 不管过不过都报数字 ——「通过」必须带余量，否则报告等于没写
        margin = 100 * (1 - (-slope_h) / t.max_drop_per_hour) if t.max_drop_per_hour else 100
        rules.append(RuleResult(
            t.name, "watch" if fired else "pass",
            f"{slope_h:+.0f}/小时（阈值 {-t.max_drop_per_hour:+.0f}）" +
            ("" if fired else f"，余量 {max(0, margin):.0f}%"),
            len(pts), len(steady), src))

        if t.floor is not None and pts and min(v for _, v in pts) < t.floor:
            findings.append(Finding(
                "floor", "watch", f"跌破下限：{t.name}",
                f"最低 {min(v for _, v in pts):.0f} < 下限 {t.floor:g}"))

    # ── 端口缺席 ────────────────────────────────────────────
    #
    # 两种语义，别混：
    #   未声明容忍 → 板子本来就不该消失，【任何】缺席都是故障
    #   声明了容忍 → 深睡是设计的一部分，只有【连续】缺席超过阈值才算死了
    absent_s, streak, worst = 0.0, 0.0, None
    port_fatal = None
    for w in steady:
        if w.shape in ("absent", "error"):
            streak += w.requested_s
            absent_s += w.requested_s
            if worst is None:
                worst = w.idx
            if not spec.tolerate_port_absent:
                port_fatal = Finding(
                    "port", "fatal", "端口消失（本档案未声明容忍深睡）",
                    f"第 {w.idx} 个窗口端口不在（{w.shape}）", worst)
                break
            if streak > spec.max_absent_s:
                port_fatal = Finding(
                    "port", "fatal", "端口消失超过容忍时长",
                    f"连续缺席 {streak:.0f}s > {spec.max_absent_s:g}s", worst)
                break
        else:
            streak, worst = 0.0, None
    if port_fatal:
        findings.append(port_fatal)
    n_absent = sum(1 for w in steady if w.shape in ("absent", "error"))
    rules.append(RuleResult(
        "端口在位", "fatal" if any(f.kind == "port" for f in findings) else "pass",
        f"{n_absent} 个缺席窗口" if n_absent else "全程在位",
        len(steady) - n_absent, len(steady), "全量"))

    # ── 整体静默（兜底：没被声明成 periodic 的东西悄悄停了）──
    if spec.min_lines_per_window:
        run_ = 0
        for w in steady:
            if w.shape == "ok" and w.lines < spec.min_lines_per_window:
                run_ += 1
                if run_ >= spec.silence_consecutive:
                    findings.append(Finding(
                        "silence", "fatal", "整体输出塌陷",
                        f"连续 {run_} 个窗口行数 < {spec.min_lines_per_window}", w.idx,
                        {"来源": "全量统计"}))
                    break
            else:
                run_ = 0

    return findings, rules
