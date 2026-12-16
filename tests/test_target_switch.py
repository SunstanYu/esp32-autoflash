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
        "reading_notes": t.reading_notes,
        "sleeps": t.sleeps_by_design,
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
for key, label in (("reading_notes", "阅读提示"),
                   ("entry", "入口文件名"), ("expect", "期望关键字"),
                   ("numeric", "数值判据键名"), ("stats_re", "stats 正则"),
                   ("sketch_dir", "工程目录")):
    check(f"TD2 {label} 随档案变", A.get(key) != B.get(key), True)

check("TD3 selftest 的入口名", A.get("entry"), "sketch.ino")
check("TD3 starved-tasks 的入口名", B.get("entry"), "spdl_build.ino")
check("TD3 空串口的 fix_hint 里用的是档案的入口名",
      A.get("hint_entry", "").count("sketch.ino") == 1 and
      B.get("hint_entry", "").count("spdl_build.ino") == 1, True)

# ★ 阅读提示是「怎么读这个工程的输出」，必须跟着档案走。
# diagnose 的 PROMPT 里原来写死「STATS n 是滑动窗口已填充数」——
# 那是占位固件的语义，换个工程就是一条和它串口毫无关系的规则。
check("TD7 每个档案都写了阅读提示",
      all(f.get("reading_notes") for f in (A, B)), True)
check("TD7 提示里提到的是各自的输出格式",
      "STATS" in A.get("reading_notes", "") and
      "SUPERV" in B.get("reading_notes", ""), True)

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

def _src_available(tid: str) -> bool:
    """这个档案的被测源码在不在本机。

    starved-* 的 source_root 指向【另一个仓库】Starved_Power_Data_Logger，
    干净的 CI runner 上不存在。源码不在，sketch_dir 建不起来，
    「可达」这件事就无从谈起 —— 那是环境不具备，不是代码坏了。
    selftest 的源码在本仓库里，永远可用。
    """
    import os as _o
    sr = getattr(_t.TARGETS.get(tid), "source_root", "") or ""
    return (not sr) or _o.path.isdir(sr)

for tid, f in FACTS.items():
    if not _src_available(tid):
        fakes.skipped(f"{tid}: 诊断/修复节点读得到被测源码",
                      f"被测源码不在本机（source_root 指向另一个仓库）")
        continue
    check(f"{tid}: 诊断节点读得到被测源码", f.get("diagnose_reaches_src"), True)
    check(f"{tid}: 修复节点读得到被测源码", f.get("fixer_reaches_src"), True)

print("\nTD6.5 ★ 构建目录缺失能自愈，缺不了就大声失败")
# 2026-10-05：/tmp/spdl_build 被系统清掉，导致 TD6 红了两条。
# 根因不是路径写错，是 sync_pio_project() 【定义了但没有任何地方调用】——
# 构建目录是手工建起来的，一清就永久消失。
import os as _o, subprocess as _sp, sys as _s
import target as _tg

check("默认构建目录不在 /tmp（会被系统清掉）",
      _tg._DEFAULT_BUILD_DIR.startswith("/tmp"), False)
check("有 ensure_build_dir 这个入口", hasattr(_tg, "ensure_build_dir"), True)

# ★ 真正要守的：run.py 必须【调用】它。
# 本次事故的根因就是"定义了没人调"，所以这一条断言的是【连线】，不是存在。
_runpy = (pathlib.Path(__file__).resolve().parents[1] / "run.py").read_text("utf-8")
check("★ run.py 真的调用了 ensure_build_dir（不是定义了没人调）",
      "ensure_build_dir()" in _runpy, True)

# 源工程和构建目录都不在时，必须退出而不是静默降级
_probe = _sp.run(
    [_s.executable, "-c",
     "import sys;sys.path.insert(0,'.');import target;"
     "t=target.current();object.__setattr__(t,'source_root','/no/such/repo');"
     "target.ensure_build_dir(t)"],
    cwd=str(pathlib.Path(__file__).resolve().parents[1]),
    env={**_o.environ, "ESP32_AUTOFLASH_TARGET": "starved-tasks",
         "STARVED_BUILD_DIR": "/tmp/__nope__/__nope__"},
    capture_output=True, text=True)
check("源码够不着时非零退出（不静默降级）", _probe.returncode != 0, True)
check("错误信息说清了为什么不能忽略",
      "分析一个和现象毫无关系" in _probe.stdout + _probe.stderr
      or "无法重建" in _probe.stdout + _probe.stderr, True)

print("\nTD5 fail_markers 各自独立生效")
check("starved-tasks 有 fail_markers", bool(B.get("fail_markers")), True)
check("加上标记后不再 PASS", B.get("verdict_with_marker") != "pass", True)
check("selftest 没有 fail_markers（不该被对面的判据影响）",
      A.get("fail_markers"), [])



# ═══════════════════════════════════════════ TS4 · 判定层不许有档案词汇

print("\nTS4 · 判定层不许出现任何档案词汇的字面量")
print("      （TS1 只扫写死的路径，抓不到 BOOT_OK —— 而那一处让复位环检测")
print("        对 starved-tasks 完全失效，一年都不会有人发现）")

import ast                                        # noqa: E402

# 词汇表 = 所有档案声明过的串
VOCAB = {v: f"{t.id}.{f}"
         for t in _t.TARGETS.values()
         for f in ("expect_keywords", "fail_markers",
                   "hardware_present", "expected_absent")
         for v in (getattr(t, f, ()) or ())}

# 判定层 + 把判据说明喂给模型的那几个
VERDICT_LAYER = ("judge.py", "diagnose.py", "fixer.py", "review.py")


def scan_source(src: str, vocab: dict, rev_ok=None) -> list:
    """找出源码里等于/包含任何档案词汇的【代码字面量】。

    四条实现要点，缺一条就会有假阳性或假阴性：
      ① 用 ast 不用正则 —— 注释里对历史 bug 的引用是合法的，
         而那些注释恰恰是这个仓库最有价值的部分
      ② 排除 docstring —— 这些文件的 docstring 大量引用 "BOOT_OK"
         "task stalled" 作为历史说明
      ③ 剪掉 `if __name__ == "__main__":` 整块 —— 演示夹具允许带
         档案味道，它永远不参与判定
      ④ 两个方向都要 ≥5 字符 —— 否则 "SD"（expected_absent）会打中
         "SDK 异常"，"free" 会打中 "[SUPERV] stack_free"

    rev_ok：反向匹配（代码字面量是词汇的【片段】）的额外过滤器。
      档案词汇大多本身就短，≥5 字符够用；但任务单词汇是整条标记
      （"[SUPERV] stack_free"、"[MEM] post-sample"），它的片段里
      混着一堆普通英文词 —— "sample" 是 yaml 键名、"value" 是内部字段名、
      "watch" 是判定分级名。第一版没这层过滤，27 条命中一条真的都没有。
      TS5 传的是「两侧都要像固件标记」。
    """
    tree = ast.parse(src)
    for node in ast.walk(tree):                    # ③
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        node.body = [st for st in body
                     if not (isinstance(st, ast.If)
                             and isinstance(st.test, ast.Compare)
                             and isinstance(st.test.left, ast.Name)
                             and st.test.left.id == "__name__")]
    docs = set()                                   # ②
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef,
                             ast.AsyncFunctionDef, ast.ClassDef)):
            if node.body and isinstance(node.body[0], ast.Expr) \
                    and isinstance(node.body[0].value, ast.Constant) \
                    and isinstance(node.body[0].value.value, str):
                docs.add(id(node.body[0].value))
    hits = []
    for node in ast.walk(tree):                    # ①
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in docs:
            continue
        for v, where in vocab.items():             # ④
            rev = (node.value in v and len(node.value) >= 5
                   and (rev_ok is None or rev_ok(node.value)))
            if v == node.value or (v in node.value and len(v) >= 5) or rev:
                hits.append((node.lineno, node.value[:50], v, where))
                break
    return hits


# ★ 扫描器自己必须被证明有效 —— 一个会说谎的测试脚手架比没有更危险
check("扫描器抓得住历史上那处（BOOT_OK）",
      bool(scan_source('n_boot = out.count("BOOT_OK")', VOCAB)), True)
check("扫描器不误伤无关字面量",
      scan_source('x = "构建产物"\ny = "SDK 异常"\nz = "读串口失败"', VOCAB), [])
check("扫描器忽略 docstring 里的历史引用",
      scan_source('def f():\n    """历史上这里写死过 BOOT_OK。"""\n    return 1', VOCAB), [])
check("扫描器忽略 __main__ 演示块",
      scan_source('if __name__ == "__main__":\n    print("BOOT_OK")', VOCAB), [])

ts4 = []
for _f in VERDICT_LAYER:
    _p = ROOT / _f
    if not _p.exists():
        continue
    for ln, lit, v, where in scan_source(io.open(_p, encoding="utf-8").read(), VOCAB):
        ts4.append(f"{_f}:{ln} {lit!r} ← {v!r}（{where}）")
for h in ts4:
    print(f"       ⚠ {h}")
check("判定层没有档案词汇的字面量", ts4, [])


# ═══════════════════════════════════════════ TS6 · docs 必须真的到模型眼前

print("\nTS6 · 档案的 docs 字段不能只做一半")
print("      （sync 把 README 复制过去了，但没人告诉模型它在 ——")
print("        「写进 notes 就生效了」的同一形态，那个坑已经踩过一次）")

import diagnose as _dgn                            # noqa: E402
import fixer as _fx                                # noqa: E402

_SAVE_T = os.environ.get("ESP32_AUTOFLASH_TARGET")


def _block_for(tid: str) -> str:
    os.environ["ESP32_AUTOFLASH_TARGET"] = tid
    return _t.docs_block()          # current() 每次读环境变量，不缓存


_BLK = _block_for("starved-tasks")
check("TS6 有 docs 的档案给得出非空的块", bool(_BLK.strip()), True)
check("TS6 块里带上具体文件名", "README.md" in _BLK, True)

# ★ 权威那两句不是客套。模型手里有两份互相冲突的「应该」时，
#   不说清楚它会自己选一个，而且【不会告诉你它选了哪个】。
check("TS6 说清了冲突时谁说了算", "以判据为准" in _BLK, True)
check("TS6 要求把冲突本身报出来", "冲突" in _BLK and "说出来" in _BLK, True)
check("TS6 挡住「为了迁就文档去改判据」", "改判据" in _BLK, True)

# 没声明 docs 的档案不该凭空多出一段（那会让模型去找不存在的文件）
check("TS6 没声明 docs 的档案给出空块", _block_for("selftest"), "")

if _SAVE_T:
    os.environ["ESP32_AUTOFLASH_TARGET"] = _SAVE_T
else:
    os.environ.pop("ESP32_AUTOFLASH_TARGET", None)

# ★★ 最关键的一条：渲染【之后】的 prompt 里真的有它。
#    只断言 "{docs_block}" 在模板里，和 verdict_details 那个 bug 是同一形态 ——
#    槽位在、值恒空，六条 checks 从没到过模型眼前，308 条断言一条没抓到。
_rendered_fix = _fx.FIXER_PROMPT.format(
    entry="x.ino", sketch_dir="/tmp/x", memory_block="", fix_hint="h",
    docs_block=_BLK)
check("TS6 fixer 渲染后的 prompt 里有 docs 块", "README.md" in _rendered_fix, True)

_rendered_dg = _dgn.PROMPT.format(
    fix_round=0, max_rounds=3, reason="r", details="{}", history_block="",
    fix_hint="h", window=10, actions="a", entry="x.ino",
    forensics="f", reading_notes="n", board_now="b", forensics_seen="s",
    docs_block=_BLK)
check("TS6 diagnose 渲染后的 prompt 里有 docs 块", "README.md" in _rendered_dg, True)

# 两个 prompt 的槽位名必须真的存在 —— 少一个，format 会 KeyError 而不是静默
check("TS6 两个 prompt 都有槽位",
      ["{docs_block}" in _fx.FIXER_PROMPT, "{docs_block}" in _dgn.PROMPT],
      [True, True])

# ★★★ 上面那两条【还是不够】—— 变异测试证明的：
#     把调用点改成 docs_block=""（槽位原样保留），上面全绿。
#     因为我自己传了 _BLK 去渲染，验的是【模板】，不是【调用点】。
#     这正是 verdict_details 那个 bug 的形态：槽位在、值恒空。
#     所以必须走真实调用路径，把模型实际收到的那段文本抓出来。


def _capture_prompt(mod, run):
    """替掉 ClaudeSDKClient，抓住这个模块真正 query 出去的那段文本。"""
    seen = []

    class _Cli:
        def __init__(self, options=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, text):
            seen.append(text)

        async def receive_response(self):
            return
            yield                                  # 空异步生成器

    old = mod.ClaudeSDKClient
    mod.ClaudeSDKClient = _Cli
    try:
        import asyncio
        asyncio.run(run())
    except Exception:
        pass                                       # 抓到 prompt 就够了
    finally:
        mod.ClaudeSDKClient = old
    return seen[0] if seen else ""


os.environ["ESP32_AUTOFLASH_TARGET"] = "starved-tasks"

_real_fix = _capture_prompt(_fx, lambda: _fx.fix("H", memory_block="", log=lambda *a: None))
check("TS6 fixer 真正发出去的 prompt 里有 README.md",
      "README.md" in _real_fix, True)
check("TS6 而且带着「以判据为准」", "以判据为准" in _real_fix, True)

_real_dg = _capture_prompt(
    _dgn, lambda: _dgn.decide(fix_round=0, max_rounds=3, reason="r",
                              details={}, fix_hint="h", history=[],
                              log=lambda *a: None))
check("TS6 diagnose 真正发出去的 prompt 里有 README.md",
      "README.md" in _real_dg, True)

if _SAVE_T:
    os.environ["ESP32_AUTOFLASH_TARGET"] = _SAVE_T
else:
    os.environ.pop("ESP32_AUTOFLASH_TARGET", None)


# ═══════════════════════════════════════════ TS5 · soak 层不许有任务单词汇

print("\nTS5 · soak 层不许出现任何任务单词汇的字面量")
print("      （和 TS4 同一族。soak 层读的是 soak_specs/*.yaml，")
print("        写死一条任务单里的串 = 换任务单时那条判据静默失效）")

import soak_spec                                   # noqa: E402

# 词汇表 = 所有任务单声明过的串。
# ★ 只取【带非字母字符的】标记（"[SUPERV] stack_free"、"heap=(?P<heap>…)"）。
#   纯英文单词会打中一堆内部名：任务单里的 "[SOIL] … -> VWC" 含 "VWC"，
#   "Stack canary watchpoint triggered" 含 "watch"（判定分级名），
#   "below sanity floor" 含 "floor"（yaml 键名）—— 全是噪声。
#   第一版扫描就是这么翻车的：27 条命中，一条真的都没有。
def _markerish(v: str) -> bool:
    return len(v) >= 6 and any(c in v for c in "[]=<>:\\")


SPEC_VOCAB = {}
for _sf in sorted((ROOT / "soak_specs").glob("*.yaml")):
    _sp = soak_spec.load(str(_sf))
    for _v in ({p.pattern for p in _sp.periodic}
               | {t.pattern for t in _sp.trend if t.source == "body"}
               | set(_sp.fail_markers) | set(_sp.benign_lines)):
        if _markerish(_v):
            SPEC_VOCAB[_v] = _sf.name

SOAK_LAYER = ("soak.py", "soak_judge.py", "soak_report.py",
              "soak_shape.py", "soak_spec.py")

# 扫描器对这份词汇表也必须被证明有效
check("TS5 扫描器抓得住写死的任务单标记（整条）",
      bool(scan_source('hit = "[SUPERV] stack_free" in body',
                       SPEC_VOCAB, _markerish)), True)
# ★ 反向那半也要证明有效：代码只写了标记的【前半截】也算写死
check("TS5 扫描器抓得住写死的标记片段",
      bool(scan_source('hit = "[SUPERV]" in body', SPEC_VOCAB, _markerish)), True)
check("TS5 扫描器不误伤内部分级名 / yaml 键名",
      scan_source('LEVEL = "watch"\nK = "floor"\nS = "sample"\nV = "value"',
                  SPEC_VOCAB, _markerish), [])

ts5 = []
for _f in SOAK_LAYER:
    for ln, lit, v, where in scan_source(
            io.open(ROOT / _f, encoding="utf-8").read(), SPEC_VOCAB, _markerish):
        ts5.append(f"{_f}:{ln} {lit!r} ← {v!r}（{where}）")
for h in ts5:
    print(f"       ⚠ {h}")
check("soak 层没有任务单词汇的字面量", ts5, [])

fakes.done()
