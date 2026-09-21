#!/usr/bin/env python3
"""长时串口监视（soak）：烧一次，连续监视，出报告。

    .venv/bin/python soak.py --intent soak_specs/starved-tasks.yaml
    .venv/bin/python soak.py --intent ... --calibrate    # 2 窗口试水，不烧录

【为什么是独立入口，不塞进 graph.py】
那张图每条路径最终都指向「改代码」，而长时测试【根本不该改代码】——
它的产物是报告。混在一起会让两种模式的终止语义互相污染，
MAX_FIX_ROUNDS 这些预算也对不上。共用判定层/记忆层/报告层，但图是两张。

这条不是口号，是四条可断言的不变量（tests/test_soak_loop.py 钉着）：
    I1  窗口循环里只调 read_serial
    I2  全程不调 diagnose / fixer
    I3  循环开始后不调 nudge / recover（它们会复位板子，
        一小时的观察对象当场归零）
    I4  破坏性取证只发生在停下之后

【采样不是全程录制】
read_serial 的 duration 被夹在 120s，端口每次调用开/关，返回只有尾部
4000 字符。所以这是采样。三层兜底让它对目标场景仍然够用：
趋势类本来就是采样、崩溃会在下一个窗口留下复位痕迹、
崩溃现场有 coredump（写 flash 不走串口）。报告里必须把这条说清楚。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# ★ 顶层【只有】stdlib + soak_spec。
# judge.py 和 config.py 在 import 时就执行 `_T = _target.current()` 冻结档案，
# 所以必须先读完意图文件、设好 ESP32_AUTOFLASH_TARGET，才能 import 它们。
# tests/test_soak_spec.py 有一条 AST 断言钉死这个时序。
import soak_spec                                   # noqa: E402

RUNS = ROOT / "runs"


class SoakRun:
    def __init__(self, run_id: str, spec, argv: str):
        self.id, self.spec, self.argv = run_id, spec, argv
        self.started = time.time()
        self.windows: list = []
        self.findings: list = []
        self.rules: list = []
        self.shape: dict = {}
        self.forensics: dict = {}
        self.outcome = "UNKNOWN"
        self.message = ""
        self.port = ""
        self.build = ""
        self.stop_requested = False

    def add(self, w):
        self.windows.append(w)
        if getattr(w, "port", ""):
            self.port = w.port

    @property
    def listened_s(self) -> float:
        return sum(w.listened_s for w in self.windows)

    @property
    def wall_s(self) -> float:
        return time.time() - self.started


async def _window(mcp, secs, *, idx, phase):
    import soak_judge as sj
    t0 = time.monotonic()
    try:
        r = await mcp.read_serial(duration=int(secs))
    except Exception as e:                  # MCP 层自己断了 ≠ 板子的问题
        r = {"错误": f"MCP 调用异常：{type(e).__name__}: {e}"}
    return sj.observe(r, idx=idx, phase=phase,
                      requested_s=secs, wall_s=time.monotonic() - t0)


async def _run(a, spec) -> int:
    import judge
    import soak_judge as sj
    import soak_report
    import soak_shape
    from mcp_tools import EmbeddedMCP

    run = SoakRun(a.run_id, spec, " ".join(sys.argv[1:]))

    # 一条连接贯穿全程 —— 预算和串口锁都是 server 进程侧的状态
    async with EmbeddedMCP() as mcp:
        st = await mcp.status()
        print(f"[status] 预算 {st.get('烧录预算')} | 串口 {st.get('串口占用')} "
              f"| 板子 {st.get('检测到的板子')}")
        if st.get("串口占用") not in (None, "", "空闲"):
            return _finish(run, "INFRA", f"串口被占着：{st.get('串口占用')}")

        if not a.calibrate:
            print("\n[compile] 编译…")
            c = await mcp.compile()
            if c.get("编译结果") != "成功":
                # ★ 与 graph 的分岔点：soak 不改代码
                return _finish(run, "ABORTED",
                               "soak 不改代码 —— 先把它编过再来。\n" +
                               str(c.get("错误输出", ""))[-800:])
            run.build = c.get("构建产物", "")

            print("[flash] 烧录…")
            f = await mcp.flash(
                f"soak {run.id}：烧一次，然后连续监视 {spec.total_s/60:.0f} 分钟")
            if f.get("烧录结果") != "成功":
                return _finish(run, "INFRA", f"烧录没成功：{f.get('拒绝原因') or f}")

        # ① 热身窗：ROM 横幅 + 初始化日志，不进稳态判据
        settle = spec.settle_s if not a.calibrate else min(spec.window_s, 30)
        print(f"\n[settle] 热身窗 {settle:g}s（不进稳态判据）")
        w = await _window(mcp, settle, idx=0, phase="settle")
        run.add(w)
        _print_window(w)
        if fatal := sj.judge_window(w, spec, steady_only=False):
            return await _stop(run, fatal, mcp)

        # ② 稳态窗口循环
        planned = 2 if a.calibrate else spec.planned_windows
        print(f"\n[soak] {planned} 个窗口 × {spec.window_s:g}s"
              f"（预计 {planned * spec.window_s / 60:.0f} 分钟）")
        busy_streak = 0
        for i in range(1, planned + 1):
            if run.stop_requested:
                break
            w = await _window(mcp, spec.window_s, idx=i, phase="steady")
            run.add(w)
            _print_window(w, i, planned)
            _persist(run)                   # 每窗口落盘，kill -9 也留证据

            if w.shape == "busy":
                busy_streak += 1
                if busy_streak >= 2:
                    return _finish(run, "INFRA", "串口被别的程序占着")
                continue
            busy_streak = 0

            if fatal := sj.judge_window(w, spec):
                return await _stop(run, fatal, mcp)

            fatal_run, _ = sj.judge_run(run.windows, spec)
            if hard := [f for f in fatal_run if f.level == "fatal"]:
                return await _stop(run, hard, mcp)

    return await _stop(run, [], None)


def _print_window(w, i=None, total=None):
    tag = f"  [{i}/{total}]" if i else "  [热身]"
    if w.shape != "ok":
        print(f"{tag} {w.shape} —— {w.note[:70]}")
        return
    print(f"{tag} {w.lines:3d} 行 / {len(w.body):5d}B"
          f"{'（已截断）' if w.truncated else ''}"
          f"  复位×{w.n_reset}"
          f"{'  崩溃:' + str(list(w.crash_hits)) if w.crash_hits else ''}")


def _persist(run) -> None:
    RUNS.mkdir(exist_ok=True)
    (RUNS / f"soak-{run.id}.json").write_text(
        json.dumps(_record(run), ensure_ascii=False, indent=1), encoding="utf-8")


def _record(run) -> dict:
    return {
        "run_id": run.id, "outcome": run.outcome, "message": run.message,
        "argv": run.argv, "spec": run.spec.source,
        "started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(run.started)),
        "wall_s": round(run.wall_s, 1), "listened_s": round(run.listened_s, 1),
        "port": run.port, "build": run.build,
        "findings": [f.__dict__ for f in run.findings],
        "rules": [r.__dict__ for r in run.rules],
        "shape": run.shape,
        "forensics": run.forensics,
        # ★ 原始窗口必须留档：判据改进之后要能拿历史运行【回溯重判】，
        # 不用重新占用一小时和一次烧录
        "windows": [w.__dict__ for w in run.windows],
    }


async def _stop(run, fatal, mcp) -> int:
    import soak_judge as sj
    import soak_report
    import soak_shape

    more, rules = sj.judge_run(run.windows, run.spec)
    seen = {(f.kind, f.title) for f in fatal}
    run.findings = list(fatal) + [f for f in more if (f.kind, f.title) not in seen]
    run.rules = rules
    run.shape = soak_shape.summary(run.windows, run.spec)

    # ★ 取证分两档，按【应用还活着吗】决定。
    # 崩溃类：应用已死，破坏性取证的代价为零，正是该做的时候。
    kinds = {f.kind for f in fatal}
    if kinds & {"crash", "reset_loop"}:
        import coredump
        import backtrace
        import forensics
        elf = backtrace.find_elf(run.build) if run.build else None
        run.forensics["coredump"] = coredump.read(run.port, elf) \
            if hasattr(coredump, "read") else {"说明": "coredump.read 不可用"}
        run.forensics.update(forensics.run(
            ["board_identity"], port=run.port, build_bin=None, log=lambda *a: None))
    elif fatal:
        import forensics
        import recover_board
        run.forensics["board_identity"] = forensics.board_identity()
        run.forensics["usb_present"] = recover_board.usb_present()
        run.forensics["说明"] = ("板子可能仍在运行，现场保留着；"
                                 "要做破坏性取证请手动跑 forensics.py")

    hard = [f for f in run.findings if f.level == "fatal"]
    watch = [f for f in run.findings if f.level == "watch"]
    run.outcome = "FATAL" if hard else ("WATCH" if watch else "PASS")
    run.message = (hard[0].title if hard else
                   (f"{len(watch)} 条趋势告警" if watch else "跑满时长，无异常"))

    print("\n" + soak_report.render(run, md=False))
    path = soak_report.write(run, RUNS)
    _persist(run)
    print(f"\n报告：{path}")
    return {"PASS": 0, "FATAL": 1, "WATCH": 2, "INFRA": 3, "ABORTED": 4}[run.outcome]


def _finish(run, outcome: str, msg: str) -> int:
    run.outcome, run.message = outcome, msg
    print(f"\n=== {outcome} —— {msg} ===")
    _persist(run)
    return {"PASS": 0, "FATAL": 1, "WATCH": 2, "INFRA": 3, "ABORTED": 4}[outcome]


def main() -> int:
    from datetime import datetime
    ap = argparse.ArgumentParser()
    ap.add_argument("--intent", required=True, help="soak.yaml 的路径")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--minutes", type=float, default=None,
                    help="覆盖意图文件里的总时长（先跑个短的看看合不合理）")
    ap.add_argument("--calibrate", action="store_true",
                    help="只跑 2 个窗口、不烧录：看截断情况和判据在真实输出下成不成立")
    a = ap.parse_args()

    spec = soak_spec.load(a.intent)
    if a.minutes:
        # 只覆盖时长，不碰判据 —— 判据的加载时校验已经按原时长过了一遍，
        # 缩短之后某些「跑满才攒得够」的判据会落在「未能判定」，
        # 那是诚实的结果，不是失败
        import dataclasses
        spec = dataclasses.replace(spec, total_s=a.minutes * 60)
    soak_spec.bind_env(spec)                # 必须在 import judge 之前
    a.run_id = a.run_id or f"{spec.target}-{datetime.now():%Y%m%d-%H%M%S}"

    print(f"=== soak {a.run_id} ===")
    print(f"    意图：{spec.source}")
    print(f"    目标：{spec.target} | {spec.total_s/60:.0f} 分钟 / 窗口 {spec.window_s:g}s"
          f" → {spec.planned_windows} 个窗口")
    print(f"    判据：periodic {len(spec.periodic)} 条、trend {len(spec.trend)} 条、"
          f"fail_markers {len(spec.fail_markers)} 条")
    if a.calibrate:
        print("    【试水模式】只跑 2 个窗口、不烧录")
    return asyncio.run(_run(a, spec))


if __name__ == "__main__":
    sys.exit(main())
