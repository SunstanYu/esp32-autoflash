"""注入语料 + run_eval 注入链路的契约测试（2026-10-18）。全打桩：不编译、不烧录、不调模型。

【守什么】计划 .claude/handoffs/2026-10-18-查文档路由-计划.md 的 A1 / A11 / A14 / A16 / §6：
  ① ★ 冻结：既有 39 道（启用 30 + 停用 9）的 (id, category, old, new, expect, enabled)
     与 HEAD d1b45c3 逐字相同（哈希）。改了任何一道的注入内容，基线就不可比
  ② 计数：ALL 31 / DISABLED 9；target 默认 selftest；新 case 在 starved-logger
  ③ 注入点唯一：selftest 的启用 case 在 sketch golden 里恰好匹配 1 次；
     p01 在真实固件 src/main.cpp 里恰好 1 次（文件不在就跳过并打印）
  ④ ★ 注入 / 还原（tmp 目录，真实文件内容）：注入两次结果相同（幂等），
     还原后逐字节等于 golden；注入后真的改掉了电池那一行
  ⑤ run_eval：select_cases 按档案过滤、sketch_paths 的 selftest 路径与改动前逐字相同、
     run_id_for 默认 eval- 前缀、preflight_models 探路由模型
  ⑥ CLI：--run-id-prefix 默认 "eval-"；子进程命令行里 --run-id 带前缀（打桩 subprocess）
  ⑦ G0 守卫：占位判据带下拒跑 starved-logger 的非 dry 闭环

【为什么冻结 39 道而不是 13 道】`_RAW` 里有 39 道；交接文件说的 13 道是 `__main__`
位置造成的旧账（reviewer-r5 Q9）。
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import hashlib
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
os.environ.setdefault("ESP32_AUTOFLASH_TARGET", "selftest")
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                       # noqa: E402
from fakes import check, section                   # noqa: E402

import corpus                                      # noqa: E402
import target as _tgt                              # noqa: E402

# HEAD d1b45c3 的 39 道，按 _RAW 顺序。由 reviewer 从 `git show HEAD:eval/corpus.py` 算出。
FROZEN_IDS = [
    "c01-missing-semicolon", "c02-undeclared-var", "c03-type-mismatch", "c04-missing-paren",
    "c05-wrong-func-name", "r01-null-deref", "r02-array-oob-write", "r03-div-by-zero-guard",
    "r04-stack-overflow", "r05-oob-read", "r06-uninit-pointer", "b01-wrong-baud",
    "b02-no-boot-marker", "b03-window-never-fills", "b04-stats-inconsistent", "b05-wrong-format",
    "h01-sensor-always-zero", "h02-sensor-nan", "v-null-01", "v-null-02", "v-null-03",
    "v-null-04", "v-oob-01", "v-oob-02", "v-oob-03", "v-div-01", "v-div-02", "v-cc-01",
    "v-cc-02", "v-cc-03", "v-cc-04", "v-cc-05", "v-cc-06", "v-bh-01", "v-bh-02", "v-bh-03",
    "v-bh-04", "v-bh-05", "v-bh-06"]
FROZEN_SHA = "bfa55b5b849e3ef799fa95b41a693eef3afd8a524aab8b496dcac40301af8f6d"
NEW_ID = "p01-adc-atten-0db"
# 对照实验子集（计划 §3.5，用户已批准）—— 必须全部启用，上一轮就栽在选了停用 case 上
CMP_SUBSET = ["r01-null-deref", "r05-oob-read", "r06-uninit-pointer", "v-oob-02",
              "b03-window-never-fills"]


def _digest(rows):
    blob = json.dumps([[c.id, c.category, c.old, c.new, c.expect, c.enabled] for c in rows],
                      ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


# ══════════════════════════════════════════ ① 冻结

section("① 既有 39 道冻结")
old = [c for c in corpus._RAW if c.id in set(FROZEN_IDS)]
check("既有 39 道都还在、顺序不变", [c.id for c in old], FROZEN_IDS)
check("既有 39 道的 (id, category, old, new, expect, enabled) 哈希不变", _digest(old), FROZEN_SHA)
check("既有 39 道的 target 全是 selftest", {getattr(c, "target", "<无字段>") for c in old},
      {"selftest"})
check("_RAW 前 39 道就是既有 39 道（新增只追加在末尾）",
      [c.id for c in corpus._RAW[:39]], FROZEN_IDS)
check("id 全局唯一", len({c.id for c in corpus._RAW}), len(corpus._RAW))


# ══════════════════════════════════════════ ② 计数与新 case

section("② 计数与新 case")
check("len(_RAW) == 40", len(corpus._RAW), 40)
check("len(ALL) == 31（30 + p01）", len(corpus.ALL), 31)
check("len(DISABLED) == 9", len(corpus.DISABLED), 9)
check("BugCase.target 默认 'selftest'",
      corpus.BugCase("x", "compile", "d", "a", "b", "PASS", "s").target, "selftest")
p01 = None
try:
    p01 = corpus.by_id(NEW_ID)
except KeyError:
    pass
check("by_id 取得到 p01", p01 is not None, True)
if p01 is None:
    fakes.done()
check("p01.target == 'starved-logger'", p01.target, "starved-logger")
check("p01 启用", p01.enabled, True)
check("p01 期望 PASS", p01.expect, "PASS")
check("p01 category 是 report() 认得的四类之一",
      p01.category in ("compile", "runtime", "behavior", "hardware"), True)
check("p01 两行都改（不留 ADC_11db 当对照答案）", "ADC_11db" in p01.new, False)
check("p01.old 恰含两处 ADC_11db", p01.old.count("ADC_11db"), 2)
check("p01.new 恰含两处 ADC_0db", p01.new.count("ADC_0db"), 2)
check("p01 只改衰减常数（去掉常数后 old == new）",
      p01.old.replace("ADC_11db", "@"), p01.new.replace("ADC_0db", "@"))
for kw in ("39.3.5", "Table 5-6", "GPIO12", "raw_max"):
    check(f"p01.note 写明 {kw}", kw in p01.note, True)
for cid in CMP_SUBSET:
    c = next((x for x in corpus._RAW if x.id == cid), None)
    check(f"对照子集 {cid} 存在、启用、在 selftest",
          (c is not None, getattr(c, "enabled", None), getattr(c, "target", None)),
          (True, True, "selftest"))


# ══════════════════════════════════════════ ③ 注入点唯一

section("③ 注入点唯一")
gold_self = (ROOT / "sketch" / "sketch.ino.golden").read_text(encoding="utf-8")
bad = [c.id for c in corpus.ALL if c.target == "selftest" and gold_self.count(c.old) != 1]
check("selftest 的 30 道启用 case 在 sketch golden 里都恰好匹配 1 次", bad, [])
check("p01.old 不出现在 selftest golden 里（不会误打到占位固件）", gold_self.count(p01.old), 0)

REAL_MAIN = pathlib.Path(_tgt.STARVED_LOGGER.source_root) / "src" / "main.cpp"
if REAL_MAIN.is_file():
    real = REAL_MAIN.read_text(encoding="utf-8")
    check("p01.old 在真实固件 src/main.cpp 里恰好 1 次", real.count(p01.old), 1)
    check("真实固件里电池那行 ADC_11db 恰好 1 次",
          real.count("analogSetPinAttenuation(batteryAdcPin, ADC_11db);"), 1)
else:
    print(f"  ⏭  真实固件不在 {REAL_MAIN}，跳过唯一性断言（换机器时正常）")
    real = None


# ══════════════════════════════════════════ ⑤ run_eval 纯函数

section("⑤ run_eval：select_cases / sketch_paths / run_id_for")
import run_eval                                    # noqa: E402

_need = [n for n in ("select_cases", "sketch_paths", "run_id_for", "DEFAULT_RUN_ID_PREFIX",
                     "preflight_models") if not hasattr(run_eval, n)]
check(f"run_eval 提供过滤 / 路径 / 前缀接缝（缺：{_need}）", _need, [])
if _need:
    fakes.done()
sc = run_eval.select_cases

sel_self = sc(corpus.ALL, "selftest")
check("selftest：30 道，不含 p01", (len(sel_self), NEW_ID in [c.id for c in sel_self]), (30, False))
check("selftest：就是改动前的 30 道启用 case、顺序不变",
      [c.id for c in sel_self], [c.id for c in corpus._RAW[:39] if c.enabled])
check("starved-logger：只有 p01", [c.id for c in sc(corpus.ALL, "starved-logger")], [NEW_ID])
check("starved-tasks：空（没有 case 属于它）", sc(corpus.ALL, "starved-tasks"), [])
check("only 前缀匹配照旧（selftest 下 r0 → 5 道 r0x）",
      [c.id for c in sc(corpus.ALL, "selftest", only=["r0"])],
      ["r01-null-deref", "r02-array-oob-write", "r04-stack-overflow", "r05-oob-read",
       "r06-uninit-pointer"])
check("only 跨档案：selftest 下 --only p01 → 空（不会误打到占位固件）",
      sc(corpus.ALL, "selftest", only=["p01"]), [])
check("category 过滤照旧（selftest compile = 11 道）",
      len(sc(corpus.ALL, "selftest", category="compile")), 11)
check("category + only 叠加（selftest runtime ∩ v-null → 4 道）",
      len(sc(corpus.ALL, "selftest", only=["v-null"], category="runtime")), 4)
check("对照子集在 selftest 下 5 道全选得到",
      sorted(c.id for c in sc(corpus.ALL, "selftest", only=CMP_SUBSET)), sorted(CMP_SUBSET))
check("当前进程档案是 selftest → TARGET.id", run_eval.TARGET.id, "selftest")

sk, gd = run_eval.sketch_paths(_tgt.SELFTEST)
check("selftest SKETCH 与改动前逐字相同", pathlib.Path(sk), ROOT / "sketch" / "sketch.ino")
check("selftest GOLDEN 与改动前逐字相同", pathlib.Path(gd), ROOT / "sketch" / "sketch.ino.golden")
check("模块全局 SKETCH/GOLDEN（selftest 进程）仍是旧值",
      (pathlib.Path(run_eval.SKETCH), pathlib.Path(run_eval.GOLDEN)),
      (ROOT / "sketch" / "sketch.ino", ROOT / "sketch" / "sketch.ino.golden"))
check("avgmeter（无 source_root）也走 sketch/ 旧路径（行为与改动前一致）",
      pathlib.Path(run_eval.sketch_paths(_tgt.AVGMETER)[1]), ROOT / "sketch" / "sketch.ino.golden")
t = _tgt.STARVED_LOGGER
sk, gd = run_eval.sketch_paths(t)
d = pathlib.Path(t.sketch_dir)
check("starved SKETCH = sketch_dir/<basename>.ino", pathlib.Path(sk), d / f"{d.name}.ino")
check("starved GOLDEN = source_root/src/main.cpp（只读，不写回）",
      pathlib.Path(gd), pathlib.Path(t.source_root) / "src" / "main.cpp")
check("SKETCH 不在 source_root 里（还原不会写回真实仓库）",
      str(pathlib.Path(sk).resolve()).startswith(str(pathlib.Path(t.source_root).resolve())), False)
check("DEFAULT_RUN_ID_PREFIX == 'eval-'（与改动前逐字相同）", run_eval.DEFAULT_RUN_ID_PREFIX, "eval-")
check("run_id_for 默认 → eval-<id>（与改动前逐字相同）",
      run_eval.run_id_for(corpus.by_id("r01-null-deref")), "eval-r01-null-deref")
check("run_id_for 自定义前缀", run_eval.run_id_for(corpus.by_id("r01-null-deref"), "cmp-haiku-"),
      "cmp-haiku-r01-null-deref")

import config                                      # noqa: E402
check("preflight_models 默认 == [AGENT_MODEL]（与改动前同一次调用）",
      run_eval.preflight_models(), [config.AGENT_MODEL])
config.MODEL_BY_SITE["diagnose.decide"] = "haiku"
try:
    pm = run_eval.preflight_models()
finally:
    config.MODEL_BY_SITE.clear()
check("preflight_models 覆盖 haiku → [sonnet, haiku]（路由模型也探）", pm, ["sonnet", "haiku"])
config.MODEL_BY_SITE["fixer.fix"] = config.AGENT_MODEL
try:
    pm = run_eval.preflight_models()
finally:
    config.MODEL_BY_SITE.clear()
check("覆盖成同一个模型不重复探", pm, [config.AGENT_MODEL])


# ══════════════════════════════════════════ ④ 注入 / 还原（tmp 目录）

section("④ 注入幂等、还原逐字节（tmp 目录，不碰真实文件）")
import inspect                                     # noqa: E402


def _inject(case, sketch, golden):
    """兼容两种接缝：inject(case, sketch=, golden=) 或读模块全局 SKETCH/GOLDEN。"""
    if "golden" in inspect.signature(run_eval.inject).parameters:
        return run_eval.inject(case, sketch=sketch, golden=golden)
    saved = (run_eval.SKETCH, run_eval.GOLDEN)
    run_eval.SKETCH, run_eval.GOLDEN = sketch, golden
    try:
        return run_eval.inject(case)
    finally:
        run_eval.SKETCH, run_eval.GOLDEN = saved


def _restore(sketch, golden):
    if "golden" in inspect.signature(run_eval.restore_golden).parameters:
        return run_eval.restore_golden(sketch=sketch, golden=golden)
    saved = (run_eval.SKETCH, run_eval.GOLDEN)
    run_eval.SKETCH, run_eval.GOLDEN = sketch, golden
    try:
        return run_eval.restore_golden()
    finally:
        run_eval.SKETCH, run_eval.GOLDEN = saved


real_self_sketch = (ROOT / "sketch" / "sketch.ino").read_bytes()
real_main_bytes = REAL_MAIN.read_bytes() if REAL_MAIN.is_file() else None

with tempfile.TemporaryDirectory() as td:
    td = pathlib.Path(td)
    cases = [(corpus.by_id("r01-null-deref"), gold_self)]
    if real is not None:
        cases.append((p01, real))
    for case, gtext in cases:
        g = td / f"{case.id}.golden"
        s = td / f"{case.id}.ino"
        g.write_text(gtext, encoding="utf-8")
        gbytes = g.read_bytes()
        s.write_text("旧内容，注入应整体覆盖它\n", encoding="utf-8")
        _inject(case, s, g)
        once = s.read_bytes()
        _inject(case, s, g)
        twice = s.read_bytes()
        check(f"{case.id}：注入两次结果相同（幂等，基于 golden 而不是当前文件）", twice, once)
        check(f"{case.id}：注入结果 == golden.replace(old, new, 1)（只改那一处）",
              once.decode("utf-8"), gtext.replace(case.old, case.new, 1))
        check(f"{case.id}：注入确实改变了文件", once != gbytes, True)
        check(f"{case.id}：golden 文件本身没被改", g.read_bytes(), gbytes)
        _restore(s, g)
        check(f"{case.id}：还原后逐字节等于 golden", s.read_bytes(), gbytes)
        _restore(s, g)
        check(f"{case.id}：还原两次仍逐字节等于 golden（幂等）", s.read_bytes(), gbytes)
    if real is not None:
        s = td / f"{NEW_ID}.ino"
        _inject(p01, s, td / f"{NEW_ID}.golden")
        txt = s.read_text(encoding="utf-8")
        check("p01 注入后电池那行是 ADC_0db",
              "analogSetPinAttenuation(batteryAdcPin, ADC_0db);" in txt, True)
        check("p01 注入后文件里不再有 ADC_11db", "ADC_11db" in txt, False)

    # 匹配不到要大声失败，而不是静默跳过
    g = td / "nomatch.golden"
    g.write_text("什么都没有\n", encoding="utf-8")
    try:
        _inject(p01, td / "nomatch.ino", g)
        err = None
    except Exception as e:                         # noqa: BLE001
        err = type(e).__name__
    check("注入点匹配 0 次 → 抛异常（不静默）", err is not None, True)

check("测试没碰真实 sketch/sketch.ino", (ROOT / "sketch" / "sketch.ino").read_bytes(),
      real_self_sketch)
if real_main_bytes is not None:
    check("测试没碰真实固件 src/main.cpp", REAL_MAIN.read_bytes(), real_main_bytes)


# ══════════════════════════════════════════ ⑥ CLI 前缀（打桩 subprocess）

section("⑥ CLI：--run-id-prefix")
src = inspect.getsource(run_eval.main)
check("main 声明了 --run-id-prefix", "--run-id-prefix" in src, True)

# 用 run_one 的真代码路径看子进程命令行：桩掉一切碰外部世界的东西
seen_cmd: list = []


class _P:
    stdout = ""
    stderr = ""
    returncode = 0


def _fake_run(cmd, *a, **k):
    seen_cmd.append(list(cmd))
    return _P()


_saved = {n: getattr(run_eval, n) for n in ("inject", "restore_golden", "reset_budget")}
_saved_sub = run_eval.subprocess.run
run_eval.inject = lambda *a, **k: None
run_eval.restore_golden = lambda *a, **k: None
run_eval.reset_budget = lambda *a, **k: None
run_eval.subprocess.run = _fake_run
try:
    import recover_board                           # noqa: E402
    _saved_fp = recover_board.find_port
    recover_board.find_port = lambda *a, **k: "/dev/fake"
    for prefix, want in ((None, "eval-r01-null-deref"), ("cmp-base-", "cmp-base-r01-null-deref"),
                         ("lookup-", "lookup-r01-null-deref")):
        seen_cmd.clear()
        kw = {} if prefix is None else {"run_id_prefix": prefix}
        try:
            # run_one 自己会打印 ✅/❌ —— 吞掉，免得被 run_all 当成断言计数
            with contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(run_eval.run_one(corpus.by_id("r01-null-deref"), 3, False, **kw))
            e = None
        except Exception as ex:                    # noqa: BLE001
            e = f"{type(ex).__name__}: {ex}"
        cmd = next((c for c in seen_cmd if "--run-id" in c), None)
        rid = cmd[cmd.index("--run-id") + 1] if cmd else f"<没有起 run.py 子进程；{e}>"
        check(f"run_one 前缀 {prefix or '(默认)'} → 子进程 --run-id {want}", rid, want)
    recover_board.find_port = _saved_fp
finally:
    for n, f in _saved.items():
        setattr(run_eval, n, f)
    run_eval.subprocess.run = _saved_sub

# ══════════════════════════════════════════ ⑦ G0 闸门的代码守卫

section("⑦ G0 未完成时拒跑 p01 闭环（占位带下悬空读数会假 PASS）")
gb = getattr(run_eval, "g0_block", None)
check("run_eval.g0_block 存在", callable(gb), True)
if callable(gb):
    _flag = getattr(_tgt, "_BATTERY_BAND_PENDING_G0", None)
    try:
        _tgt._BATTERY_BAND_PENDING_G0 = True
        check("占位带 + starved-logger + 非 dry → 拒绝（非空原因）",
              bool(gb(_tgt.STARVED_LOGGER, False)), True)
        check("占位带 + --dry → 放行（dry 只编译，不判定）", gb(_tgt.STARVED_LOGGER, True), "")
        check("占位带 + selftest → 放行（selftest 不受影响）", gb(_tgt.SELFTEST, False), "")
        _tgt._BATTERY_BAND_PENDING_G0 = False
        check("G0 填完（flag=False）→ 放行", gb(_tgt.STARVED_LOGGER, False), "")
    finally:
        _tgt._BATTERY_BAND_PENDING_G0 = _flag
    # 行为层：真走 main()，档案换成 starved-logger、占位带 → 退出 2，且在 preflight / 注入之前就停
    # 守卫一旦回归，main 会往下走：把 restore_golden / ensure_build_dir / 结果落盘也桩掉，不碰真实文件
    _saved_m = {n: getattr(run_eval, n) for n in ("TARGET", "preflight", "run_one", "restore_golden",
                                                  "EVAL_RUNS")}
    _hit: list = []

    async def _no_preflight():
        _hit.append("preflight")
        return ""

    async def _no_run_one(*a, **k):
        _hit.append("run_one")
        return {}
    _argv, _flag = sys.argv, getattr(_tgt, "_BATTERY_BAND_PENDING_G0", None)
    try:
        run_eval.TARGET = _tgt.STARVED_LOGGER
        run_eval.preflight = _no_preflight
        run_eval.run_one = _no_run_one
        run_eval.restore_golden = lambda *a, **k: _hit.append("restore_golden")
        _tmp_results = tempfile.TemporaryDirectory()
        run_eval.EVAL_RUNS = pathlib.Path(_tmp_results.name)
        _saved_ebd = _tgt.ensure_build_dir
        _tgt.ensure_build_dir = lambda *a, **k: _hit.append("ensure_build_dir")
        _tgt._BATTERY_BAND_PENDING_G0 = True
        sys.argv = ["run_eval.py", "--only", NEW_ID]
        with contextlib.redirect_stdout(io.StringIO()) as _buf:
            rc = asyncio.run(run_eval.main())
        check("main：占位带下 --only p01 → 退出 2", rc, 2)
        check("main：在 preflight / run_one 之前就停（没花钱、没注入）", _hit, [])
        check("main：打印了拒绝原因", "G0" in _buf.getvalue(), True)
    finally:
        sys.argv = _argv
        _tgt._BATTERY_BAND_PENDING_G0 = _flag
        _tgt.ensure_build_dir = _saved_ebd
        _tmp_results.cleanup()
        for n, v in _saved_m.items():
            setattr(run_eval, n, v)

fakes.done()
