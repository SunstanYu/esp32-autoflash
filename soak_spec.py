"""soak.yaml 的加载与【加载时校验】。

【为什么校验必须在加载时】
这个仓库已经被「声明了等于没执行」咬过三次：

  · 判据写进档案的 notes —— 自由文本，没有任何代码读它
  · numeric_checks 写 stack_min，而 stats_re 的组名是 sensor/storage/...
  · numeric_checks 写 battery_mv_range，而组名是 battery

共同点是：**写下来了，但它永远不会触发**，而且要等很久才有人发现。
长时监视把这个代价放大到一小时 —— 判据写错的话，你要占着板子跑满
一小时，才在报告里看到一条永远不会触发的规则。

所以凡是【跑之前就能算出来必然不成立】的，全部在加载时报错：
  · window_s > 120（服务端会【静默】夹住，写 300 会悄悄变成 120，
    之后所有窗口数/期望行数的推算全错）
  · periodic 的 period_s > window_s（健康固件的窗口也可能 0 命中，
    这条判据在窗口切分下没有意义）
  · max_gap_s < window_s + period_s（告警门槛低于一个窗口 = 必然误报）
  · max_gap_s >= 总时长（跑满也攒不出这么长的静默 = 永远不触发）
  · trend 的 min_windows × window_s > 总时长（同上，时间维度）
  · pattern 匹配不上作者自己给的 sample（`[SUPERV]` 当正则是字符类，
    匹配不到任何东西 —— 这条在加载时零成本抓住）

【为什么每条规则都要 sample 和 why】
sample 让「这个 pattern 到底匹不匹配得上」在加载时就能验。
why 逼作者写下理由，于是意图文件本身就是文档，报告里可以直接引用。

【只依赖 pyyaml + stdlib】
绝不 import judge / config / target —— 那两个在 import 时就冻结档案
（judge.py 顶层执行 `_T = _target.current()`），而 soak.py 必须
先读完这份 spec、设好环境变量，才能 import 它们。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# 与 embedded-mcp 的契约：read_serial 的 duration 被 schema 和服务端
# 双重夹在 [1,120]（embedded_mcp/tools.py:189,401）。
# tests/test_mcp_contract.py 那边也钉着这个数，两边必须一致。
MCP_MAX_WINDOW_S = 120


class SpecError(ValueError):
    """意图文件有问题。错误信息要能直接告诉人怎么改。"""


# ─────────────────────────────────────────────── 数据结构

@dataclass(frozen=True)
class Periodic:
    name: str
    pattern: str
    sample: str
    period_s: float
    max_gap_s: float
    why: str
    match: str = "contains"          # contains | regex

    def hits(self, text: str) -> int:
        if self.match == "regex":
            return len(re.findall(self.pattern, text or ""))
        return (text or "").count(self.pattern)


@dataclass(frozen=True)
class Trend:
    name: str
    why: str
    source: str = "body"             # body | line_rate
    pattern: str = ""
    sample: str = ""
    stat: str = "median"             # median | min | value
    direction: str = "down"
    max_drop_per_hour: float = 0.0
    min_net_drop: float = 0.0
    min_windows: int = 8
    floor: float | None = None

    def values(self, text: str) -> list[float]:
        out: list[float] = []
        for m in re.finditer(self.pattern, text or ""):
            g = m.groupdict()
            raw = next(iter(g.values())) if g else (
                m.group(1) if m.groups() else m.group(0))
            try:
                out.append(float(raw))
            except (TypeError, ValueError):
                continue
        return out


@dataclass(frozen=True)
class Spec:
    target: str
    total_s: float
    window_s: float
    settle_s: float
    intent: str
    periodic: tuple[Periodic, ...]
    trend: tuple[Trend, ...]
    fail_markers: tuple[str, ...]
    ignore_reset_codes: tuple[str, ...]
    tolerate_port_absent: bool
    max_absent_s: float
    benign_lines: tuple[str, ...]
    min_lines_per_window: int
    silence_consecutive: int
    reset_loop_count: int
    reset_max_total: int
    project: dict = field(default_factory=dict)
    source: str = ""

    @property
    def planned_windows(self) -> int:
        return max(1, int(self.total_s // self.window_s))


# ─────────────────────────────────────────────── 时长解析

_DUR = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$", re.I)
_MULT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, None: 1}


def parse_duration(v, where: str) -> float:
    """'90s' / '1h' / 60 → 秒。单位写错要当场报，不要静默当成秒。"""
    if isinstance(v, (int, float)):
        return float(v)
    m = _DUR.match(str(v))
    if not m:
        raise SpecError(f"{where}：看不懂的时长 {v!r}，用 90s / 5m / 1h 这样的写法")
    return float(m.group(1)) * _MULT[(m.group(2) or "").lower() or None]


# ─────────────────────────────────────────────── 校验助手

def _only(d: dict, allowed: set, where: str) -> None:
    """未知键一律报错，不静默忽略。

    `spread_max` 写成 `spread-max` 的话，静默忽略会让它变成「没配」，
    而作者以为配了 —— 这正是本仓库踩过三次的那个形状。
    """
    extra = set(d) - allowed
    if extra:
        raise SpecError(f"{where}：不认识的键 {sorted(extra)}；"
                        f"可用的是 {sorted(allowed)}")


def _need(d: dict, keys, where: str) -> None:
    miss = [k for k in keys if not d.get(k)]
    if miss:
        raise SpecError(f"{where}：缺少必填项 {miss}")


# ─────────────────────────────────────────────── 加载

def load(path: str) -> Spec:
    import yaml

    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    if not isinstance(raw, dict):
        raise SpecError(f"{path}：顶层必须是一个映射")

    _only(raw, {"schema", "target", "project", "run", "intent",
                "periodic", "trend", "tolerate", "fatal"}, "顶层")
    if raw.get("schema") != 1:
        raise SpecError(f"schema 必须是 1（拿到 {raw.get('schema')!r}）")
    if not raw.get("target"):
        raise SpecError("必须写 target：这份意图对应哪个档案")

    run = raw.get("run") or {}
    _only(run, {"total_minutes", "total", "window_s", "window", "settle_s", "settle"}, "run")
    total_s = parse_duration(run.get("total") or f"{run.get('total_minutes', 60)}m", "run.total")
    window_s = parse_duration(run.get("window") or run.get("window_s", 60), "run.window")
    settle_s = parse_duration(run.get("settle") or run.get("settle_s", 20), "run.settle")

    # ★ 服务端会【静默】夹住。写 300 会悄悄变成 120，
    #   之后所有窗口数、期望行数的推算全错，而没有任何东西会告诉你。
    if not (1 <= window_s <= MCP_MAX_WINDOW_S):
        raise SpecError(
            f"run.window = {window_s:g}s 超出 [1, {MCP_MAX_WINDOW_S}]。"
            f"embedded-mcp 的 read_serial 会【静默】把它夹到 {MCP_MAX_WINDOW_S}，"
            f"于是你以为在采 {window_s:g}s、实际只采了 {MCP_MAX_WINDOW_S}s。")
    if settle_s > total_s:
        raise SpecError(f"run.settle（{settle_s:g}s）比总时长（{total_s:g}s）还长")

    periodic = []
    for i, p in enumerate(raw.get("periodic") or []):
        where = f"periodic[{i}]（{p.get('name', '未命名')}）"
        _only(p, {"name", "match", "pattern", "sample",
                  "period_s", "period", "max_gap_s", "max_gap", "why"}, where)
        # period / max_gap 也是必填，但它们有两种写法（period / period_s），
        # 所以不能直接塞进 _need 的键表 —— 得先归一再查。
        # 不查的话，下面 parse_duration(None) 报的是「看不懂的时长 None」，
        # 而真正的毛病是【这个字段压根没写】。
        # 「每条拒绝都要能照着改」是这一层唯一的规矩，这条不能例外。
        _need({**p,
               "period": p.get("period") or p.get("period_s"),
               "max_gap": p.get("max_gap") or p.get("max_gap_s")},
              ("name", "pattern", "sample", "period", "max_gap", "why"), where)
        match = p.get("match", "contains")
        if match not in ("contains", "regex"):
            raise SpecError(f"{where}：match 只能是 contains 或 regex")
        period = parse_duration(p.get("period") or p.get("period_s"), f"{where}.period")
        gap = parse_duration(p.get("max_gap") or p.get("max_gap_s"), f"{where}.max_gap")

        r = Periodic(name=p["name"], pattern=p["pattern"], sample=p["sample"],
                     period_s=period, max_gap_s=gap, why=p["why"], match=match)

        # ★ pattern 必须命中自己的 sample。
        #   `[SUPERV] stack_free` 当正则是【字符类】，匹配不到任何东西 ——
        #   这个坑在加载时零成本抓住，跑一小时才发现就太贵了。
        if match == "regex":
            try:
                re.compile(r.pattern)
            except re.error as e:
                raise SpecError(f"{where}：正则编译失败 {e}") from None
        if r.hits(r.sample) == 0:
            hint = ("（方括号在正则里是字符类。想按字面量匹配就用 match: contains）"
                    if match == "regex" and "[" in r.pattern else "")
            raise SpecError(f"{where}：pattern {r.pattern!r} 匹配不上你自己给的 "
                            f"sample {r.sample!r}{hint}")
        # ★ 周期比窗口长 → 健康固件的窗口也可能 0 命中 → 判据没有意义
        if period > window_s:
            raise SpecError(
                f"{where}：period（{period:g}s）比窗口（{window_s:g}s）长。"
                f"健康固件也会有窗口 0 命中，这条判据在窗口切分下判不了。"
                f"把 run.window 提到 ≥{period:g}s，或降低这条的 period。")
        # ★ 告警门槛至少要跨两个连续静默窗口，否则一次抖动就误报
        need = window_s + period
        if gap < need:
            raise SpecError(f"{where}：max_gap（{gap:g}s）太小，至少要 {need:g}s"
                            f"（= 窗口 {window_s:g} + 周期 {period:g}），"
                            f"否则单个窗口的抖动就会误报")
        # ★ 跑满也攒不出这么长的静默 = 这条判据永远不会触发
        if gap >= total_s:
            raise SpecError(f"{where}：max_gap（{gap:g}s）≥ 总时长（{total_s:g}s），"
                            f"跑满也触发不了 —— 这条写了等于没写")
        periodic.append(r)

    trend = []
    for i, t in enumerate(raw.get("trend") or []):
        where = f"trend[{i}]（{t.get('name', '未命名')}）"
        _only(t, {"name", "source", "pattern", "sample", "stat", "direction",
                  "max_drop_per_hour", "max_drop_pct_per_hour",
                  "min_net_drop", "min_net_drop_pct",
                  "min_windows", "floor", "why"}, where)
        _need(t, ("name", "why"), where)
        src = t.get("source", "body")
        if src not in ("body", "line_rate"):
            raise SpecError(f"{where}：source 只能是 body 或 line_rate")
        r = Trend(name=t["name"], why=t["why"], source=src,
                  pattern=t.get("pattern", ""), sample=t.get("sample", ""),
                  stat=t.get("stat", "median"), direction=t.get("direction", "down"),
                  max_drop_per_hour=float(t.get("max_drop_per_hour",
                                                t.get("max_drop_pct_per_hour", 0)) or 0),
                  min_net_drop=float(t.get("min_net_drop",
                                           t.get("min_net_drop_pct", 0)) or 0),
                  min_windows=int(t.get("min_windows", 8)),
                  floor=(float(t["floor"]) if t.get("floor") is not None else None))
        if src == "body":
            _need(t, ("pattern", "sample"), where)
            try:
                re.compile(r.pattern)
            except re.error as e:
                raise SpecError(f"{where}：正则编译失败 {e}") from None
            if not r.values(r.sample):
                raise SpecError(f"{where}：pattern {r.pattern!r} 从你给的 sample 里"
                                f"解不出数字 —— 记得用捕获组")
        if r.stat not in ("median", "min", "max", "value"):
            raise SpecError(f"{where}：stat 只能是 median / min / max / value")
        # ★ 样本数要求超过总时长能产生的窗口数 = 永远判不了
        if r.min_windows * window_s > total_s:
            raise SpecError(
                f"{where}：min_windows（{r.min_windows}）× 窗口（{window_s:g}s）"
                f"= {r.min_windows * window_s:g}s > 总时长（{total_s:g}s），"
                f"跑满也攒不够样本 —— 这条永远判不了")
        trend.append(r)

    tol = raw.get("tolerate") or {}
    _only(tol, {"port_absent", "benign_lines"}, "tolerate")
    pa = tol.get("port_absent") or {}
    _only(pa, {"enabled", "reason", "max_absent_s", "max_absent",
               "must_return_within_s", "confirm_reset"}, "tolerate.port_absent")

    fatal = raw.get("fatal") or {}
    _only(fatal, {"markers", "reset", "silence"}, "fatal")
    rst = fatal.get("reset") or {}
    _only(rst, {"max_total", "loop_count", "ignore_codes"}, "fatal.reset")
    sil = fatal.get("silence") or {}
    _only(sil, {"min_lines_per_window", "consecutive"}, "fatal.silence")

    max_absent = parse_duration(pa.get("max_absent") or pa.get("max_absent_s", 45),
                                "tolerate.port_absent.max_absent")
    # ★ 和「周期比窗口长」同一族：max_absent 比窗口还短的话，
    # 【单个】缺席窗口就必然触发，等于把容忍度设成了 0 —— 而作者
    # 以为自己配了容忍。这种「配了等于没配」正是加载时该拦的。
    # 只有【声明了容忍】时这条才有意义 —— 不容忍的档案下任何缺席都算故障，
    # max_absent 根本不参与判定
    if bool(pa.get("enabled")) and max_absent < window_s:
        raise SpecError(
            f"tolerate.port_absent.max_absent（{max_absent:g}s）比窗口"
            f"（{window_s:g}s）还短：单个缺席窗口就会触发，容忍度等于 0。"
            f"至少设成 {window_s:g}s，想容忍 N 个窗口就设 {window_s:g}×N。")

    return Spec(
        target=raw["target"],
        total_s=total_s, window_s=window_s, settle_s=settle_s,
        intent=(raw.get("intent") or "").strip(),
        periodic=tuple(periodic), trend=tuple(trend),
        fail_markers=tuple(fatal.get("markers") or ()),
        ignore_reset_codes=tuple(rst.get("ignore_codes") or ()),
        tolerate_port_absent=bool(pa.get("enabled")),
        max_absent_s=max_absent,
        benign_lines=tuple(tol.get("benign_lines") or ()),
        min_lines_per_window=int(sil.get("min_lines_per_window", 0)),
        silence_consecutive=int(sil.get("consecutive", 2)),
        reset_loop_count=int(rst.get("loop_count", 2)),
        reset_max_total=int(rst.get("max_total", 0)),
        project=dict(raw.get("project") or {}),
        source=os.path.abspath(path),
    )


def bind_env(spec: Spec) -> None:
    """设 ESP32_AUTOFLASH_TARGET。必须在 import judge/config 之前调。

    冲突时报错而不是猜 —— 猜错的话判据会静默地来自另一个工程。
    """
    cur = os.environ.get("ESP32_AUTOFLASH_TARGET")
    if cur and cur != spec.target:
        raise SpecError(f"环境变量 ESP32_AUTOFLASH_TARGET={cur!r} 与意图文件里的 "
                        f"target={spec.target!r} 不一致。改一个，不要让我猜。")
    os.environ["ESP32_AUTOFLASH_TARGET"] = spec.target
