"""soak.yaml 的加载与校验。

【这个文件存在的理由】
这个仓库被「声明了等于没执行」咬过三次：判据写进档案的 notes（自由文本，
没人读）、numeric_checks 写 stack_min 而组名是 sensor/storage、
numeric_checks 写 battery_mv_range 而组名是 battery。

长时监视把这个代价放大到一小时 —— 判据写错的话，你要占着板子跑满一小时，
才在报告里看到一条永远不会触发的规则。

所以凡是【跑之前就能算出来必然不成立】的，全部在加载时报错。
这个文件钉的就是那些「必然不成立」的形状。
"""
import io
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import soak_spec                                  # noqa: E402

SPEC = ROOT / "soak_specs" / "starved-tasks.yaml"
BASE = io.open(SPEC, encoding="utf-8").read()


def _load(text: str):
    p = os.path.join(tempfile.mkdtemp(), "s.yaml")
    io.open(p, "w", encoding="utf-8").write(text)
    return soak_spec.load(p)


def refuses(name: str, mutate, must_mention: str = ""):
    """断言这份 spec 被拒绝，且报错信息里提到了关键字。

    只断言「抛了异常」不够 —— 报错信息本身是这个功能的产品，
    它要能直接告诉人怎么改。
    """
    try:
        _load(mutate(BASE))
        check(name, "没拦住", "应当拒绝")
    except soak_spec.SpecError as e:
        ok = (must_mention in str(e)) if must_mention else True
        check(name + ("" if ok else f"（报错没提到 {must_mention!r}）"),
              ok, True)


print("真实的意图文件能加载")
s = soak_spec.load(str(SPEC))
check("target", s.target, "starved-tasks")
check("60 分钟 / 60s 窗口 → 60 个窗口", s.planned_windows, 60)
check("解析出 3 条 periodic", len(s.periodic), 3)
check("解析出 3 条 trend", len(s.trend), 3)
check("每条 periodic 都能命中自己的 sample",
      all(p.hits(p.sample) > 0 for p in s.periodic), True)
check("body 型 trend 都能从 sample 解出数字",
      all(t.values(t.sample) for t in s.trend if t.source == "body"), True)
check("intent 非空（报告里要引用）", bool(s.intent), True)

# ★ soak_specs/ 下每一份任务单都必须能加载。
#   任务单是【会被执行的东西】，一份加载不了的任务单等于一次白跑的机会 ——
#   而它只在你占着板子按下回车那一刻才会告诉你。
for _f in sorted((ROOT / "soak_specs").glob("*.yaml")):
    try:
        _s = soak_spec.load(str(_f))
        _ok = all(p.hits(p.sample) > 0 for p in _s.periodic) and bool(_s.intent)
        check(f"任务单 {_f.name} 能加载且每条 periodic 命中自己的 sample", _ok, True)
    except soak_spec.SpecError as e:
        check(f"任务单 {_f.name} 能加载", str(e)[:80], "应当能加载")

# 深睡型任务单必须显式忽略 DEEPSLEEP_RESET，否则每次唤醒都记一次复位
_lg = soak_spec.load(str(ROOT / "soak_specs" / "starved-logger.yaml"))
check("logger 任务单忽略深睡复位", "DEEPSLEEP_RESET" in _lg.ignore_reset_codes, True)
check("logger 任务单容忍端口缺席", _lg.tolerate_port_absent, True)

print("\n★ 「跑之前就能算出必然不成立」的，必须在加载时拒绝")

# 服务端会【静默】夹住。写 300 会悄悄变成 120，之后所有窗口数、
# 期望行数的推算全错，而没有任何东西会告诉你。
refuses("窗口超过 120s（服务端会静默夹住）",
        lambda t: t.replace("window: 60s", "window: 300s"), "静默")
check("上限与 embedded-mcp 的 schema 一致",
      soak_spec.MCP_MAX_WINDOW_S, 120)

# 周期比窗口长 → 健康固件的窗口也可能 0 命中 → 这条判据在窗口切分下没有意义
refuses("周期比窗口长",
        lambda t: t.replace("    period: 5s\n    max_gap: 90s",
                            "    period: 90s\n    max_gap: 200s"), "判不了")

# 告警门槛低于一个窗口 → 单次抖动就误报
refuses("max_gap < 窗口 + 周期",
        lambda t: t.replace("max_gap: 90s", "max_gap: 40s"), "至少要")

# ★ 跑满也攒不出这么长的静默 = 写在了不会被执行的地方
refuses("max_gap ≥ 总时长（永远触发不了）",
        lambda t: t.replace("max_gap: 90s", "max_gap: 2h"), "写了等于没写")
# ★ 漏字段时的报错要说【漏了哪个字段】，不能说「看不懂的时长 None」。
#   period / max_gap 有两种写法（period / period_s），不能直接进 _need 的键表，
#   于是一度漏查 —— 报错变成「看不懂的时长 None」，而真正的毛病是压根没写。
#   「每条拒绝都要能照着改」是这一层唯一的规矩，漏一个字段也不能例外。
refuses("periodic 漏写 period → 说清是缺字段",
        lambda t: t.replace("    period: 5s\n    max_gap: 90s\n", "    max_gap: 90s\n"),
        "缺少必填项")
refuses("periodic 漏写 max_gap → 说清是缺字段",
        lambda t: t.replace("    period: 5s\n    max_gap: 90s\n", "    period: 5s\n"),
        "缺少必填项")
refuses("报错要点名是 period 那个字段",
        lambda t: t.replace("    period: 5s\n    max_gap: 90s\n", "    max_gap: 90s\n"),
        "period")

refuses("trend 样本数要求超过总窗口数",
        lambda t: t.replace("min_windows: 8", "min_windows: 999"), "永远判不了")

# ★ 方括号在正则里是字符类，匹配不到任何东西。零成本在加载时抓住
refuses("把 [SUPERV] 当正则",
        lambda t: t.replace('    pattern: "[SUPERV] stack_free"',
                            '    match: regex\n    pattern: "[SUPERV] stack_free"'),
        "字符类")
refuses("trend 的 pattern 解不出数字",
        lambda t: t.replace("'heap=(?P<heap>\\d+)'", "'heap='"), "捕获组")

# 未知键静默忽略 = 作者以为配了、实际没配。这正是踩过三次的形状
refuses("键名 typo（window → windows）",
        lambda t: t.replace("  window: 60s", "  windows: 60s"), "不认识的键")
refuses("顶层出现未知键",
        lambda t: t.replace("schema: 1", "schema: 1\nwindwo: 60"), "不认识的键")

refuses("没写 why（逼作者写下理由）",
        lambda t: t.replace(
            '    why: "supervisor 是唯一会喊 stalled 的那个。它自己停了，四任务就没人看着了"',
            '    why: ""'), "why")
refuses("schema 版本不对", lambda t: t.replace("schema: 1", "schema: 2"), "schema")
refuses("没写 target", lambda t: t.replace("target: starved-tasks\n", ""), "target")
refuses("时长单位写错", lambda t: t.replace("total: 1h", "total: 1 hour"), "看不懂")
refuses("热身比总时长还长",
        lambda t: t.replace("settle: 20s", "settle: 2h"), "还长")

print("\n时长解析")
check("90s", soak_spec.parse_duration("90s", "x"), 90.0)
check("5m", soak_spec.parse_duration("5m", "x"), 300.0)
check("1h", soak_spec.parse_duration("1h", "x"), 3600.0)
check("裸数字按秒", soak_spec.parse_duration(45, "x"), 45.0)

print("\nbind_env —— 必须在 import judge 之前调")
_old = os.environ.get("ESP32_AUTOFLASH_TARGET")
try:
    os.environ.pop("ESP32_AUTOFLASH_TARGET", None)
    soak_spec.bind_env(s)
    check("没设时按 spec 设上", os.environ["ESP32_AUTOFLASH_TARGET"], "starved-tasks")
    # ★ 冲突要报错而不是猜 —— 猜错的话判据会静默来自另一个工程
    os.environ["ESP32_AUTOFLASH_TARGET"] = "selftest"
    try:
        soak_spec.bind_env(s)
        check("与环境变量冲突时拒绝", "没拦住", "应当拒绝")
    except soak_spec.SpecError as e:
        check("与环境变量冲突时拒绝（不猜）", "不要让我猜" in str(e), True)
finally:
    if _old is None:
        os.environ.pop("ESP32_AUTOFLASH_TARGET", None)
    else:
        os.environ["ESP32_AUTOFLASH_TARGET"] = _old

print("\n★ soak_spec 不许 import judge/config/target")
print("  （它们在 import 时就冻结档案，而 spec 必须先读完才能设环境变量）")
_src = io.open(ROOT / "soak_spec.py", encoding="utf-8").read()
import ast                                        # noqa: E402
_top = [n for n in ast.parse(_src).body if isinstance(n, (ast.Import, ast.ImportFrom))]
_names = {a.name.split(".")[0] for n in _top if isinstance(n, ast.Import) for a in n.names}
_names |= {(n.module or "").split(".")[0] for n in _top if isinstance(n, ast.ImportFrom)}
check("顶层只 import stdlib", _names & {"judge", "config", "target", "graph"}, set())

fakes.done()
