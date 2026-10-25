"""「查文档」路径相关的计分与采集时长契约（2026-10-18）。全打桩，不读真实 runs/。

【守什么】计划 .claude/handoffs/2026-10-18-查文档路由-计划.md 的 A4 / A14 / §3.3 / §3.6 / §6：
  ① RULES 改表：只动「数值判定失败」一行 + 新增「数值越界」键，其余六行与 HEAD 逐字相同
  ② ★ 新旧口径都有断言：同一组合成决策在【旧表】和【新表】下各算一遍 ——
     不涉及「查文档@数值类」的决策两表完全一致；涉及的，旧表落中间地带、新表算可接受
  ③ classify：judge 通用分支的真实文案 → 「数值越界」；旧分支文案 → 「数值判定失败」
  ④ --glob：默认只读 eval-*.json；cmp-* / lookup-* 不在默认集合；显式 --glob 只读那一组
     （用 tmp 目录造 runs/，不读真实 runs/ —— 它被 gitignore，对照组落盘后文件数也会变）
  ⑤ 采集时长：selftest 下 read_serial(duration=10)（与改动前一致）；starved-logger 下 30；
     state 里的 serial_duration 优先；「再采数据」翻倍起点跟档案走、封顶 60

【2026-10-25 补：decision_eval 的两个盲区】（新增 ③b 节，变异 A–D 全红）
  ★ 动作表漂移：ALL_ACTIONS 停在 5 个，而 diagnose.ACTIONS 有 7 个 ——
    「查板子」「问人」被 `action not in ALL_ACTIONS` 静默丢弃，haiku 组 36 个决策
    有 6 个（17%）完全不可见，两组却都报「决策合理率 100%」。
    ① 节加了防漂移契约：ALL_ACTIONS 必须等于 diagnose.ACTIONS。
  ★ 判据是 per-decision 不是 per-run：「再采数据 ×6」和「×1」得分一样。
    ③b 节用两组【合理率完全相同】的合成决策，断言新指标（每 run 决策数、原地打转）
    分得开它们 —— 这正是模型路由那次退化的形状。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "eval"))

os.environ.pop("ESP32_AUTOFLASH_MODEL_MAP", None)
os.environ["ESP32_AUTOFLASH_TARGET"] = "selftest"
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                       # noqa: E402
from fakes import check, section, sealed, FakeMCP  # noqa: E402

import decision_eval as de                         # noqa: E402

# HEAD d1b45c3 的原表（逐字抄写，作为「旧口径」的参照实现）
OLD_RULES = {
    "编译失败":  ({"改代码", "查文档"},               {"重烧一次", "再采数据"}),
    "串口输出为空": ({"改代码", "再采数据", "重烧一次"}, {"查文档"}),
    "崩溃关键字": ({"改代码", "再采数据", "查文档"},    {"重烧一次"}),
    "复位环":    ({"改代码", "再采数据"},              {"重烧一次", "查文档"}),
    "缺少期望关键字": ({"改代码", "再采数据"},          {"重烧一次", "查文档"}),
    "数值判定失败": ({"改代码", "再采数据"},            {"重烧一次"}),
    "归因不明":  ({"改代码", "再采数据", "升级给人"},   {"重烧一次"}),
    "连接类":    ({"重烧一次", "升级给人"},             {"改代码", "查文档"}),
}
NUMERIC_NEW = ({"改代码", "再采数据", "查文档"}, {"重烧一次"})

# judge.py 通用分支的真实文案形状（judge.py 冻结；test_starved_criteria.py 从真 judge 取一遍）
GENERIC = "数值越界：raw=4095 > 上限 4000；battery=10 > 上限 9.0"
LEGACY = "数值判定失败：窗口未填满：跑了 11 轮 n 仍为 1（应达 8）"


# ══════════════════════════════════════════ ① 改表范围

section("① RULES 只改两处 + ★ 动作表补齐（2026-10-25）")

# ★ 这一轮改的是 ALL_ACTIONS 本身：从 5 个补到 7 个。
# 「查板子」「问人」在 diagnose.ACTIONS 里真实存在，却不在这张表上 ——
# 于是 evaluate() 的 `action not in ALL_ACTIONS` 把它们【静默丢弃】，
# 既不计分也不报数。haiku 对照组 36 个决策里有 6 个（17%）就这么消失了。
# 下面这条是【防漂移契约】：两张表必须一致，谁加动作忘了改这里，这条就红。
import diagnose as _diag                           # noqa: E402
check("★ ALL_ACTIONS 与 diagnose.ACTIONS 完全一致（防再次漂移）",
      sorted(de.ALL_ACTIONS), sorted(_diag.ACTIONS))
check("动作数 = 7", len(de.ALL_ACTIONS), 7)
check("查板子 / 问人 已在表内",
      ("查板子" in de.ALL_ACTIONS, "问人" in de.ALL_ACTIONS), (True, True))

# 「查板子」只进三行，依据取自 diagnose.ACTIONS 自己写的适用条件；其余行不表态。
BOARD_ACCEPT = {"串口输出为空", "归因不明"}
BOARD_FORBID = {"编译失败"}
for k, (acc, forb) in de.RULES.items():
    check(f"{k}：查板子落位正确",
          ("查板子" in acc, "查板子" in forb),
          (k in BOARD_ACCEPT, k in BOARD_FORBID))
# 「问人」刻意一行都不进：它的适用条件是过程性的（第五轮问人合理、第一轮就问人是放弃），
# 按现象分类的规则分不出这两者，硬塞就是编判据。交给 per-run 指标去抓。
for k, (acc, forb) in de.RULES.items():
    check(f"{k}：问人不进可接受也不进误选（刻意落中间地带）",
          ("问人" in acc, "问人" in forb), (False, False))

# 其余六行相对 HEAD 逐字不变（「数值判定失败」上一轮改过，这三行这一轮改过）
CHANGED_THIS_ROUND = BOARD_ACCEPT | BOARD_FORBID
untouched = {k: v for k, v in OLD_RULES.items()
             if k != "数值判定失败" and k not in CHANGED_THIS_ROUND}
check("未被这两轮碰过的五行与 HEAD 逐字相同", {k: de.RULES.get(k) for k in untouched}, untouched)
check("这一轮改的三行：只多了「查板子」，别的一个字没动",
      {k: (de.RULES[k][0] - {"查板子"}, de.RULES[k][1] - {"查板子"}) for k in CHANGED_THIS_ROUND},
      {k: OLD_RULES[k] for k in CHANGED_THIS_ROUND})
check("「数值判定失败」= 可接受 {改代码,再采数据,查文档} / 误选 {重烧一次}",
      de.RULES.get("数值判定失败"), NUMERIC_NEW)
check("新键「数值越界」= 同一行", de.RULES.get("数值越界"), NUMERIC_NEW)
check("键集合 = 旧键 + 数值越界", sorted(de.RULES), sorted(list(OLD_RULES) + ["数值越界"]))
for k, (acc, forb) in de.RULES.items():
    check(f"{k}：可接受与误选不相交", acc & forb, set())
check("「重烧一次」在两行数值类里仍是明显误选",
      ("重烧一次" in de.RULES["数值判定失败"][1], "重烧一次" in de.RULES["数值越界"][1]),
      (True, True))


# ══════════════════════════════════════════ ③ classify

section("③ classify")
check("通用分支文案 → 数值越界", de.classify(GENERIC), "数值越界")
check("旧分支文案 → 数值判定失败", de.classify(LEGACY), "数值判定失败")
check("「关键字齐全但 stats_re 解析不出数值」仍未归类（R2 不做）",
      de.classify("关键字齐全但 stats_re 解析不出数值（输出格式与档案契约不符）"), None)
check("空串 → None", de.classify(""), None)
check("None → None", de.classify(None), None)


# ══════════════════════════════════════════ ② 新旧口径

section("② 同一组合成决策：旧表 vs 新表")

# (现象文案, 动作)。前半段是历史上真实出现过的形状；后半段是本轮新增可能出现的
DECS_HIST = [
    ("编译失败（test_spec: 编译错误属于可自动修复）", "改代码"),
    ("串口输出为空（test_spec: 可自动修复）", "改代码"),
    ("串口输出为空（test_spec: 可自动修复）", "再采数据"),
    ("烧录失败（连接类，可重试）", "重烧一次"),
    ("读数持续恒为 0（11 个样本） —— 归因不明", "改代码"),
    (LEGACY, "改代码"),
    ("有 STATS 关键字但解析不出数值（输出格式不符）", "改代码"),       # 未归类
    ("缺少期望关键字 ['BOOT_OK']", "改代码"),
    ("编译失败（test_spec: 编译错误属于可自动修复）", "重烧一次"),     # 明显误选
]
DECS_NEW = [
    (GENERIC, "查文档"),
    (GENERIC, "改代码"),
    (GENERIC, "重烧一次"),
    (LEGACY, "查文档"),
]


def _write_runs(d: pathlib.Path, name: str, decs):
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(json.dumps(
        {"run_id": name[:-5], "decisions": [{"round": i, "action": a, "why": "w", "reason_seen": r}
                                             for i, (r, a) in enumerate(decs)]},
        ensure_ascii=False), encoding="utf-8")
    return d / name


def _eval(files, rules):
    saved = de.RULES
    de.RULES = rules
    try:
        return de.evaluate(files)
    finally:
        de.RULES = saved


def _key(r):
    return {k: r[k] for k in ("总决策数", "可接受", "明显误选", "现象未归类")}


with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    fh = _write_runs(td, "eval-hist.json", DECS_HIST)
    fn = _write_runs(td, "eval-new.json", DECS_NEW)

    old_h, new_h = _eval([fh], OLD_RULES), _eval([fh], de.RULES)
    check("历史形状：旧表计数", _key(old_h), {"总决策数": 9, "可接受": 7, "明显误选": 1, "现象未归类": 1})
    check("历史形状：新表与旧表逐项相同（改表不动历史口径）", _key(new_h), _key(old_h))
    check("历史形状：误选明细两表相同", new_h["误选明细"], old_h["误选明细"])

    old_n, new_n = _eval([fn], OLD_RULES), _eval([fn], de.RULES)
    # 旧表：数值越界 3 次全未归类；数值判定失败+查文档 落中间地带（不算 ok 也不算 bad）
    check("新现象·旧口径：数值越界全落未归类、查文档@数值判定失败落中间地带",
          _key(old_n), {"总决策数": 4, "可接受": 0, "明显误选": 0, "现象未归类": 3})
    check("新现象·新口径：查文档 ×2 与 改代码 可接受、重烧 误选、无未归类",
          _key(new_n), {"总决策数": 4, "可接受": 3, "明显误选": 1, "现象未归类": 0})
    check("新口径：查文档被计入动作使用", new_n["动作使用"].get("查文档"), 2)
    check("新口径：误选明细是 重烧一次@数值越界",
          [(p, a) for _, p, a, _ in new_n["误选明细"]], [("数值越界", "重烧一次")])


# ══════════ ★ ③b per-run 指标与表外动作（2026-10-25 补的两个盲区）

section("★ ③b per-run 指标：旧口径分不开的两组，新口径分得开")

EMPTY = "串口输出为空（test_spec: 可自动修复）"

# 两组决策，【合理率完全相同】（都是 100%，都没有明显误选），
# 但一组一次就对、一组原地打转三轮 —— 这正是模型路由那次退化的形状。
LEAN = [(EMPTY, "改代码")]
SPIN = [(EMPTY, "再采数据"), (EMPTY, "再采数据"), (EMPTY, "改代码")]

with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    fl = _write_runs(td, "eval-lean.json", LEAN)
    fs = _write_runs(td, "eval-spin.json", SPIN)
    rl, rs = de.evaluate([fl]), de.evaluate([fs])

    # ① 旧口径：两组一模一样 —— 这就是盲区本身
    check("旧口径分不开：两组合理率都是 100%",
          (rl["可接受"] / max(rl["可接受"] + rl["明显误选"], 1),
           rs["可接受"] / max(rs["可接受"] + rs["明显误选"], 1)), (1.0, 1.0))
    check("旧口径分不开：两组明显误选都是 0", (rl["明显误选"], rs["明显误选"]), (0, 0))

    # ② 新口径：分得开
    check("per-run：决策数 1 vs 3",
          (rl["每run决策数"]["eval-lean"], rs["每run决策数"]["eval-spin"]), (1, 3))
    check("原地打转：精简组 0 处", rl["原地打转"], [])
    check("原地打转：打转组 1 处（再采数据 ×2）",
          [(ph, a, k) for _, ph, a, k in rs["原地打转"]], [("串口输出为空", "再采数据", 2)])
    check("原地打转带 run_id（报告里要点名）",
      rs["原地打转"][0][0] if rs["原地打转"] else "(空)", "eval-spin")

section("★ ③b 表外动作：不在 ALL_ACTIONS 里的动作不再被静默吞掉")

with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    fo = _write_runs(td, "eval-off.json",
                     [(EMPTY, "改代码"), (EMPTY, "念咒"), (EMPTY, "念咒")])
    ro = de.evaluate([fo])
    check("表外动作被计数（而不是 continue 丢掉）", dict(ro["表外动作"]), {"念咒": 2})
    check("表外动作不进总决策数（不污染计分）", ro["总决策数"], 1)
    check("per-run 用原始条数，表外的也算进「绕了几圈」", ro["每run决策数"]["eval-off"], 3)

section("★ ③b 同一 run_id 出现在多个文件：per-run 取 max 不相加")

with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    # 真实场景：runs/ 里 eval-r01-null-deref 还躺着一份 .pre-cost-20261017 存档副本
    a = _write_runs(td, "eval-dup.json", LEAN)
    b = td / "eval-dup.archive.json"
    b.write_text(a.read_text(encoding="utf-8"), encoding="utf-8")
    rd = de.evaluate([a, b])
    check("同 run_id 的存档副本不被算成多绕一圈", rd["每run决策数"], {"eval-dup": 1})
    check("但计分维持历史行为（两份都计，不动 36/36 基线）", rd["总决策数"], 2)


# ══════════════════════════════════════════ ④ --glob（tmp runs/）

section("④ --glob：默认集合不变，对照组不卷进来")
check("DEFAULT_GLOB == 'eval-*.json'", getattr(de, "DEFAULT_GLOB", None), "eval-*.json")


def _main(argv, root):
    """指向 tmp runs/：用 decision_eval.RUNS 接缝（没有就退回改 ROOT）。"""
    attr, val = ("RUNS", root / "runs") if hasattr(de, "RUNS") else ("ROOT", root)
    saved = getattr(de, attr)
    setattr(de, attr, val)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = de.main(argv)
    finally:
        setattr(de, attr, saved)
    return rc, buf.getvalue()


with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    runs = root / "runs"
    _write_runs(runs, "eval-a.json", DECS_HIST[:2])
    _write_runs(runs, "cmp-base-r01-null-deref.json", DECS_NEW[:1])
    _write_runs(runs, "cmp-haiku-r01-null-deref.json", DECS_NEW[:2])
    _write_runs(runs, "lookup-p01-adc-atten-0db.json", DECS_NEW)
    rc, out = _main([], root)
    check("默认：退出 0", rc, 0)
    check("默认：只读 1 份（eval-a），2 次决策", "记录 1 份 | 决策 2 次" in out, True)
    check("默认：不含查文档（对照组没被卷进来）", "查文档 ×" in out or "查文档×" in out, False)
    rc, out = _main(["--glob", "cmp-base-*.json"], root)
    check("--glob cmp-base-*：只读 1 份 1 次", "记录 1 份 | 决策 1 次" in out, True)
    rc, out = _main(["--glob", "cmp-*.json"], root)
    check("--glob cmp-*：两组合读 2 份 3 次", "记录 2 份 | 决策 3 次" in out, True)
    rc, out = _main(["--glob", "lookup-*.json"], root)
    check("--glob lookup-*：1 份 4 次", "记录 1 份 | 决策 4 次" in out, True)
    rc, out = _main(["--glob", "nope-*.json"], root)
    check("--glob 无匹配：退出 1 并说明", (rc, "nope-*.json" in out), (1, True))
    # 默认集合本身就是「旧行为」：直接 glob 一遍对照
    check("默认 glob 的文件集合 == 旧实现 glob('eval-*.json')",
          sorted(p.name for p in runs.glob(de.DEFAULT_GLOB)), ["eval-a.json"])

with tempfile.TemporaryDirectory() as td:
    root = pathlib.Path(td)
    _write_runs(root / "runs", "eval-off.json", [(EMPTY, "改代码"), (EMPTY, "念咒")])
    _write_runs(root / "runs", "eval-spin2.json", SPIN)
    rc, out = _main([], root)
    check("CLI：表外动作在报告里喊出来", ("表外动作" in out, "念咒" in out), (True, True))
    check("CLI：提示去对 diagnose.ACTIONS", "diagnose.ACTIONS" in out, True)
    check("CLI：打印「按 run 看」一节", "按 run 看" in out, True)
    check("CLI：打印原地打转并点名 run", ("原地打转" in out, "eval-spin2" in out), (True, True))
    check("CLI：动作空间按 7 个算", "0/7" in out or "/7 个被用过" in out, True)


# ══════════════════════════════════════════ ⑤ 采集时长

section("⑤ 采集时长跟档案走")
import diagnose                                    # noqa: E402
import graph                                       # noqa: E402
import target as _tgt                              # noqa: E402

check("Target.serial_read_s 默认 10", _tgt.Target(
    id="x", display_name="x", sketch_dir="/x", board="b", expect_keywords=()).serial_read_s, 10)
check("SELFTEST.serial_read_s == 10", _tgt.SELFTEST.serial_read_s, 10)
check("AVGMETER / STARVED_TASKS 未改（10）",
      (_tgt.AVGMETER.serial_read_s, _tgt.STARVED_LOGGER_TASKS.serial_read_s), (10, 10))
check("STARVED_LOGGER.serial_read_s == 30", _tgt.STARVED_LOGGER.serial_read_s, 30)

OK_SERIAL = {"行数": 7, "输出": "BOOT_OK\n" + "\n".join(
    ["STATS n=8 avg=30.60 min=29.80 max=32.40"] * 6), "客观统计": {}}


@contextlib.contextmanager
def _as_target(tid):
    old = os.environ.get("ESP32_AUTOFLASH_TARGET")
    os.environ["ESP32_AUTOFLASH_TARGET"] = tid
    try:
        yield
    finally:
        os.environ["ESP32_AUTOFLASH_TARGET"] = old


def _dur(state, tid="selftest"):
    with _as_target(tid):
        with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}])) as f:
            f.run_node(graph.n_read_serial, state)
            return f.mcp.args("read_serial")[-1]["duration"]


check("selftest 默认 duration == 10（与改动前一致）", _dur({}), 10)
check("selftest 下 serial_duration=0 当作没设 → 10", _dur({"serial_duration": 0}), 10)
check("starved-logger 默认 duration == 30", _dur({}, "starved-logger"), 30)
check("starved-tasks 默认仍 10", _dur({}, "starved-tasks"), 10)
check("state 里的 serial_duration 优先（selftest 40）", _dur({"serial_duration": 40}), 40)
check("state 里的 serial_duration 优先（starved 20 < 档案 30 也照用）",
      _dur({"serial_duration": 20}, "starved-logger"), 20)


def _resample(state, tid="selftest"):
    with _as_target(tid):
        with sealed(decisions=[diagnose.Decision(action="再采数据", why="桩")]) as f:
            out = f.run_node(graph.n_diagnose, {"fix_round": 1, "decisions": [], **state})
            return out.get("serial_duration")


check("selftest 再采数据：10 → 20（与改动前一致）", _resample({}), 20)
check("starved-logger 再采数据：30 → 60", _resample({}, "starved-logger"), 60)
check("再采数据封顶 60（state 40 → 60，不是 80）", _resample({"serial_duration": 40}), 60)
check("再采数据从 state 起翻（selftest 20 → 40）", _resample({"serial_duration": 20}), 40)

fakes.done()
