"""档案可切换性：换了被测工程，行为要跟着换。

【为什么单独一个文件】
B8 把被测工程做成可切换的档案（target.py），但 2026-09-20 发现
每一个「顺手写死占位固件名字」的地方都没跟着改，一共五处：

  1. judge 空串口的 fix_hint：「检查 sketch.ino 的 Serial.begin」
  2. 数值判定整段写死 avg/min/max（占位固件的 schema）→ 换档案直接 KeyError
  3. run_eval.reset_budget() 写死 ROOT/"sketch" → 重置的是另一个工程的预算
  4. diagnose 的 PROMPT：「可以直接读 sketch/sketch.ino」
  5. fixer 的 PROMPT：「读 sketch/sketch.ino」「只能改 sketch/ 下的」

第 1 处直接导致 agent 被引去查一个不存在的 waitForHost()。
第 2 处意味着给新档案写的两条数值判据【从来没被执行过】——
只是真实运行都停在更早阶段，一直没炸出来。

**五处同因，而且每一处都要等到真跑一次才暴露。静态看代码它们全都长得很合理。**

【为什么要子进程】
judge.py:30 和 config.py:48 在 import 时就绑定了档案（_T = _target.current()），
同一个进程里改环境变量再 import 是不干净的。所以档案矩阵靠子进程 + 环境变量。
"""
import io
import os
import pathlib
import re
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402


# ═══════════════════════════════════════════ 子进程：档案相关的断言

def _child(tid: str) -> int:
    import target
    import judge
    import config
    import diagnose

    t = target.current()
    print(f"\n  [{tid}] sketch_dir={t.sketch_dir}")

    facts = {
        "target_id": t.id,
        "entry": diagnose._entry_name(),
        "expect": tuple(judge.EXPECT_KEYWORDS),
        "numeric": tuple(sorted(judge.NUMERIC)),
        "stats_re": judge.STATS_RE.pattern if judge.STATS_RE else None,
        "sketch_dir": config.SKETCH_DIR,
        "allow_root": config.ALLOW_ROOT,
        "fail_markers": tuple(t.fail_markers),
    }

    # 空串口的 fix_hint 里的文件名必须来自档案
    j = judge.judge_serial({"输出": "", "客观统计": {"输出为空": True}, "行数": 0}, 0)
    facts["hint_entry"] = j.fix_hint

    # 两个档案各自的「好输出」样本
    SAMPLES = {
        "selftest": "BOOT_OK\n" + "\n".join(
            ["STATS n=8 avg=30.60 min=29.80 max=32.40"] * 6),
        "starved-tasks": (
            "[TASK] 4 tasks running (sensor/storage/net/supervisor)\n"
            "[SUPERV] stack_free sensor=1500 storage=4996 net=6892 superv=1224"
            "  heap=183124 min=179264"),
    }
    for name, txt in SAMPLES.items():
        v = judge.judge_serial(
            {"输出": txt, "客观统计": {}, "行数": txt.count("\n") + 1}, 0)
        facts[f"verdict_on_{name}"] = v.verdict.value

    # fail_markers 是否真的短路
    if t.fail_markers:
        bad = SAMPLES.get(tid, SAMPLES["selftest"]) + f"\n{t.fail_markers[0]}"
        facts["verdict_with_marker"] = judge.judge_serial(
            {"输出": bad, "客观统计": {}, "行数": 3}, 0).verdict.value

    # ★ 被测源码必须在模型可达范围内。
    # 2026-09-20 发现：cwd 是 PROJECT_ROOT、add_dirs 是空，
    # 换了档案后诊断/修复节点【根本读不到要诊断的那份源码】——
    # 诊断会去分析 autoflash 自带的占位固件，修复则表现为「0 处改动」，
    # 而后者极容易被误读成「模型判断这不是代码问题」。
    import fixer
    import os as _os

    def _reach(opts):
        dirs = [config.PROJECT_ROOT] + list(opts.add_dirs or [])
        return any(_os.path.abspath(t.sketch_dir).startswith(_os.path.abspath(d))
                   for d in dirs)

    facts["diagnose_reaches_src"] = _reach(diagnose._options())
    facts["fixer_reaches_src"] = _reach(fixer._options())

    import json
    print("__FACTS__" + json.dumps(facts, ensure_ascii=False))
    return 0


if len(sys.argv) > 2 and sys.argv[1] == "--child":
    sys.exit(_child(sys.argv[2]))


# ═══════════════════════════════════════════ TS1 · 写死路径扫描

print("TS1 · 全仓扫描写死的占位固件名（一条抓住五处同类缺陷）")

PAT = re.compile(r'["\']sketch(?:\.ino|/[^"\']*)?["\']')
# 豁免表：只有档案定义自己可以提到 sketch。每加一条要写理由。
EXEMPT_FILES = {
    "target.py":
        "SELFTEST 档案的定义本身，sketch_dir 指向自带占位固件",
    "recover_board.py":
        "GOLDEN / SKETCH / upload 都是【占位固件专用的评测夹具】——"
        "只有它有 golden 可还原。recover() 已加 _guard_selftest 守卫，"
        "换了档案再调会直接抛，不会把错误的固件烧到别人的板子上。"
        "注意 nudge() 不受限：它只用 esptool 复位、不碰源码，"
        "所以对任何档案都安全，闭环中途用的正是它。",
    "eval/run_eval.py":
        "bug 注入语料是针对占位固件写的（每条 case 都是对 sketch.ino 的具体改动），"
        "换档案跑这套语料没有意义",
    "eval/run_hw_eval.py": "同上",
}
hits: list = []
for py in sorted(ROOT.glob("*.py")) + sorted((ROOT / "eval").glob("*.py")):
    rel = str(py.relative_to(ROOT))
    if rel in EXEMPT_FILES:
        continue
    for i, line in enumerate(io.open(py, encoding="utf-8"), 1):
        if line.lstrip().startswith("#"):
            continue                      # 注释里提到历史缺陷是允许的
        for m in PAT.finditer(line):
            hits.append(f"{rel}:{i} {m.group(0)}")
for h in hits:
    print(f"       ⚠ {h}")
check("没有写死的占位固件路径", hits, [])


# ═══════════════════════════════════════════ TS2 · 数值判据键名对得上组名

print("\nTS2 · numeric_checks 的键名必须对应 stats_re 里的捕获组")
print("      （上一版写 stack_min，而组名是 sensor/storage/net/superv —— 声明了等于没声明）")

import target as _t                                # noqa: E402

GENERIC = {"avg_range", "window_target", "spread_max"}
mismatch: list = []
for tg in _t.TARGETS.values():
    groups = set(tg.stats_re.groupindex) if tg.stats_re else set()
    for k in tg.numeric_checks:
        if k in GENERIC:
            continue
        base = re.sub(r"_(min|max|range)$", "", k)
        if base not in groups:
            mismatch.append(f"{tg.id}: {k} → 组名 {base!r} 不在 {sorted(groups)}")
for m in mismatch:
    print(f"       ⚠ {m}")
check("数值判据的键名都能对上捕获组", mismatch, [])


# ═══════════════════════════════════════════ TS3 · notes 里不许藏判据

print("\nTS3 · 档案的 notes 是自由文本，没有任何代码读它")
print("      （「串口出现 task stalled 即判失败」曾经就写在这里 —— 等于没写）")

VERDICT_WORDS = ("即判失败", "必须出现", "不许出现", "判失败", "算失败")
prose: list = []
for tg in _t.TARGETS.values():
    for w in VERDICT_WORDS:
        if w in (tg.notes or ""):
            prose.append(f"{tg.id}: notes 里有判据性措辞 {w!r}")
for p in prose:
    print(f"       ⚠ {p}")
check("notes 里没有承载判据（判据要写进 fail_markers 等可执行字段）", prose, [])


# ═══════════════════════════════════════════ 子进程矩阵

print("\n档案矩阵：selftest vs starved-tasks（各起一个子进程）")

import json                                        # noqa: E402

FACTS: dict = {}
for tid in ("selftest", "starved-tasks"):
    env = {**os.environ, "ESP32_AUTOFLASH_TARGET": tid,
           "ESP32_AUTOFLASH_INTERACTIVE": "0", "ESP32_AUTOFLASH_REVIEW": "0"}
    r = subprocess.run([sys.executable, str(HERE), "--child", tid],
                       env=env, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout[-800:], r.stderr[-800:])
        check(f"子进程 {tid} 跑通", r.returncode, 0)
        continue
    line = [l for l in r.stdout.splitlines() if l.startswith("__FACTS__")][0]
    FACTS[tid] = json.loads(line[len("__FACTS__"):])
    print(r.stdout.split("__FACTS__")[0].rstrip())

A, B = FACTS.get("selftest", {}), FACTS.get("starved-tasks", {})

print("\n档案相关：两边必须【不同】（相同就说明写死了）")
for key, label in (("entry", "入口文件名"), ("expect", "期望关键字"),
                   ("numeric", "数值判据键名"), ("stats_re", "stats 正则"),
                   ("sketch_dir", "工程目录")):
    check(f"TD2 {label} 随档案变", A.get(key) != B.get(key), True)

check("TD3 selftest 的入口名", A.get("entry"), "sketch.ino")
check("TD3 starved-tasks 的入口名", B.get("entry"), "spdl_build.ino")
check("TD3 空串口的 fix_hint 里用的是档案的入口名",
      A.get("hint_entry", "").count("sketch.ino") == 1 and
      B.get("hint_entry", "").count("spdl_build.ino") == 1, True)

check("TD4 allow_root 包住 sketch_dir",
      all(f.get("sketch_dir", "").startswith(f.get("allow_root", "/nope"))
          for f in (A, B)), True)

# ★ 最硬的一条：交叉样本。
#   它直接排除「换了 env 但常量没跟着换」—— 比任何字段断言都强。
print("\nTD1 ★ 交叉样本：各自的好输出，拿到对面必须判不过")
check("selftest 的样本在 selftest 下通过", A.get("verdict_on_selftest"), "pass")
check("selftest 的样本在 starved-tasks 下【不】通过",
      B.get("verdict_on_selftest") != "pass", True)
check("starved-tasks 的样本在 starved-tasks 下通过",
      B.get("verdict_on_starved-tasks"), "pass")
check("starved-tasks 的样本在 selftest 下【不】通过",
      A.get("verdict_on_starved-tasks") != "pass", True)

print("\nTD6 ★ 被测源码在模型可达范围内（换了档案也要够得着）")
for tid, f in FACTS.items():
    check(f"{tid}: 诊断节点读得到被测源码", f.get("diagnose_reaches_src"), True)
    check(f"{tid}: 修复节点读得到被测源码", f.get("fixer_reaches_src"), True)

print("\nTD5 fail_markers 各自独立生效")
check("starved-tasks 有 fail_markers", bool(B.get("fail_markers")), True)
check("加上标记后不再 PASS", B.get("verdict_with_marker") != "pass", True)
check("selftest 没有 fail_markers（不该被对面的判据影响）",
      A.get("fail_markers"), [])

fakes.done()
