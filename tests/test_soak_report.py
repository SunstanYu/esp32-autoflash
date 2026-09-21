"""soak 报告的渲染。

【一份只说「没问题」的报告，和没有报告是一样的】
所以这里钉的不是措辞，是几条结构性保证：

  · 每条声明的判据都要出现在报告里 —— 没出现 = 这次没查。
    加了判据忘了加渲染，报告就会漏报一条「我查过了」，
    那比不查更糟，因为它制造了「已经在看着」的错觉。
  · 「通过」必须带余量数字，否则读的人不知道离出事还有多远
  · 「未能判定」不能混进「通过」
  · 局限那一节不能省
"""
import pathlib
import re
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import soak                                       # noqa: E402
import soak_judge as sj                           # noqa: E402
import soak_report                                # noqa: E402
import soak_shape                                 # noqa: E402
import soak_spec                                  # noqa: E402

SPEC = soak_spec.load(str(ROOT / "soak_specs" / "starved-tasks.yaml"))


def body(heap=182000):
    return "\n".join(
        [f"[SUPERV] stack_free sensor=2576 storage=4760 net=6920 superv=2160"
         f"  heap={heap} min={heap-3000}"] * 12
        + ["Soil moisture raw value: 75", "[BAT] RAW=563 Vbat=1.361 V"] * 2)


def make_run(windows, findings=(), outcome="PASS", msg="跑满时长，无异常"):
    r = soak.SoakRun("t", SPEC, "--intent x")
    r.started = time.time() - 600
    for w in windows:
        r.add(w)
    more, rules = sj.judge_run(r.windows, SPEC)
    r.findings = list(findings) + list(more)
    r.rules = rules
    r.shape = soak_shape.summary(r.windows, SPEC)
    r.outcome, r.message = outcome, msg
    return r


def W(i, b, phase="steady", secs=60.0):
    return sj.observe({"输出": b, "行数": b.count("\n") + 1, "端口": "/dev/cu.x",
                       "客观统计": {"复位标记出现次数": 0}},
                      idx=i, phase=phase, requested_s=secs, wall_s=secs)


RUN = make_run([W(0, body(), "settle")] +
               [W(i, body(182000 - i * 40)) for i in range(1, 15)])
MD = soak_report.render(RUN, md=True)
TERM = soak_report.render(RUN, md=False)

print("★ 每条声明的判据都必须出现在报告里")
print("  （加了判据忘了加渲染 = 漏报一条「我查过了」，比不查更糟）")
for p in SPEC.periodic:
    check(f"periodic「{p.name}」在报告里", p.name in MD, True)
for t in SPEC.trend:
    check(f"trend「{t.name}」在报告里", t.name in MD, True)
check("每条 rule 都在 md 里",
      [r.name for r in RUN.rules if r.name not in MD], [])
check("终端摘要里也一条不漏",
      [r.name for r in RUN.rules if r.name not in TERM], [])

print("\n「通过」必须带余量")
_passed = [r for r in RUN.rules if r.verdict == "pass" and "阈值" in r.detail]
check("通过的判据都写了余量或阈值", bool(_passed), True)
check("余量出现在报告里", "余量" in MD, True)

print("\n「未能判定」不能混进「通过」")
_few = make_run([W(0, body(), "settle")] + [W(i, body()) for i in range(1, 4)])
_md2 = soak_report.render(_few, md=True)
check("样本不足时出现「未能判定」标记", "⁇" in _md2, True)
check("而且说清了是样本不足", "样本不足" in _md2, True)

print("\n★ 局限那一节不能省")
for key in ("采样不是全程录制", "尾部 4000 字符", "全量可信",
            "只能判声明过的东西", "一次烧录 = 一次观察"):
    check(f"局限里有「{key}」", key in MD, True)
check("终端摘要里也有局限", "局限" in TERM, True)
check("覆盖率有具体数字", "覆盖" in MD, True)

print("\n结论与发现")
_crash = sj.Finding("crash", "fatal", "崩溃关键字", "命中 ['Guru Meditation']", 7)
_bad = make_run([W(0, body(), "settle")] + [W(i, body()) for i in range(1, 6)],
                findings=[_crash], outcome="FATAL", msg="崩溃关键字")
_md3 = soak_report.render(_bad, md=True)
check("致命结论出现在开头", _md3.index("FATAL") < 200, True)
check("发现里有窗口号", "窗口 7" in _md3, True)
check("终端摘要也带上致命项",
      "崩溃关键字" in soak_report.render(_bad, md=False), True)

print("\n形状差分与附录")
check("md 里有形状差分一节", "没想到的变化" in MD, True)
check("md 里有复现命令", "soak.py" in MD, True)
check("md 里引用了意图文件路径", SPEC.source in MD, True)
check("md 里带上 intent 原文", SPEC.intent.splitlines()[0] in MD, True)
check("终端摘要不含 md 表格语法", "| --- |" in TERM, False)

# ★ 章节编号必须连续。取证那节没有取证时整节不出现，编号要跟着往前挪。
#   2026-09-21 实测跑出来的报告是「三、… 五、局限」—— 中间空了个四。
#   纯观感问题，但它说明编号是手写死的，加一节就会错位，所以钉住。
def _sections(md):
    return re.findall(r"^## ([一二三四五六七八九])、", md, re.M)


check("无取证时章节编号连续", _sections(MD), ["一", "二", "三", "四"])

_R2 = make_run([W(0, body(), "settle")] + [W(i, body()) for i in range(1, 15)])
_R2.forensics = {"coredump": {"崩溃任务": "sensor"}}
check("有取证时多一节且编号仍连续",
      _sections(soak_report.render(_R2, md=True)), ["一", "二", "三", "四", "五"])
check("有取证时取证那节真的出现",
      "崩溃任务" in soak_report.render(_R2, md=True), True)


print("\n落盘")
_d = pathlib.Path(tempfile.mkdtemp())
_p = soak_report.write(RUN, _d)
check("写出了 md 文件", pathlib.Path(_p).exists(), True)
check("文件名带 run id", "soak-t.md" in _p, True)
check("内容就是 md 渲染", pathlib.Path(_p).read_text(encoding="utf-8") == MD, True)

fakes.done()
