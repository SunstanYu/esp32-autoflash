"""starved-logger 档案新判据的契约测试（2026-10-18）。只读 judge.py（冻结），不碰板子。

【守什么】计划 §3.1 / §6「判据（target_criteria 风格）」与 reviewer Q1：
  ① stats_re 匹配固件【真实打印】的那一行（main.cpp getBatteryMv 的格式串），
     不再是从没出现过的 `battery_mv=`
  ② ★ 判别式 raw_max：注入版（raw=4095）必红；缩放类假修复（raw 仍 4095、电压被压进带内）必红；
     金固件（raw 在量程内）PASS
  ③ 判据看得见：[BAT] 行出现在【最后】时 judge 取最后一行；缺 [BAT] → 缺期望关键字
  ④ 失败文案被 decision_eval 归到「数值越界」（真 judge 文案 → 真 classify，端到端）
  ⑤ 金固件格式串与 stats_re 对得上（读真实固件源码，文件不在就跳过）

judge 在 import 时冻结判据 → 本文件开头就把档案设成 starved-logger（样板 eval/run_eval.py:28）。
"""
from __future__ import annotations

import os
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "eval"))

os.environ.pop("ESP32_AUTOFLASH_MODEL_MAP", None)
os.environ["ESP32_AUTOFLASH_TARGET"] = "starved-logger"   # ★ 先设再 import judge
os.environ.setdefault("ESP32_AUTOFLASH_INTERACTIVE", "0")
os.environ.setdefault("ESP32_AUTOFLASH_REVIEW", "0")

import fakes                                       # noqa: E402
from fakes import check, section                   # noqa: E402

import target as _tgt                              # noqa: E402
import judge                                       # noqa: E402
import decision_eval as de                         # noqa: E402

T = _tgt.STARVED_LOGGER
check("judge 冻结的是 starved-logger 的判据", judge.STATS_RE.pattern, T.stats_re.pattern)

# ══════════════════════════════════════════ ① stats_re

section("① stats_re 匹配真实打印行")
m = T.stats_re.search("[BAT] RAW=563 Vbat=1.361 V")
check("历史实录行（a5-real-judge）能解析", m and m.groupdict(), {"raw": "563", "battery": "1.361"})
m = T.stats_re.search("[BAT] RAW=4095 Vbat=9.900 V")
check("饱和行能解析", m and m.groupdict(), {"raw": "4095", "battery": "9.900"})
check("不会误匹配 [BAT] T13=HIGH", T.stats_re.search("[BAT] T13=HIGH"), None)
check("不会误匹配 1361 mV below sanity floor 那行",
      T.stats_re.search("[BAT] 1361 mV below sanity floor 3000 -> NO BATTERY"), None)
nc = T.numeric_checks
check("numeric_checks 有 raw_max == 4000", nc.get("raw_max"), 4000)
check("battery 带存在、单位是伏（< 20）",
      (0 < nc.get("battery_min", -1) < nc.get("battery_max", -1) < 20), True)
check("饱和读数 9.9 V 不在带内（否则只剩 raw_max 一条在挡）", nc["battery_max"] < 9.9, True)
check("键名都对得上 stats_re 的组（<组名>_min/_max）",
      sorted({k.rpartition("_")[0] for k in nc}) <= sorted(T.stats_re.groupindex), True)
check("不再有旧的 battery_mv 字样", "battery_mv" in T.stats_re.pattern, False)
check("expect_keywords 不变", T.expect_keywords, ("[MODE]", "[BAT]"))
check("没有 avg_range（走通用分支）", "avg_range" in nc, False)

# ══════════════════════════════════════════ ② judge 判别

section("② judge：金固件 PASS、注入版与缩放类假修复红")
lo, hi = nc["battery_min"], nc["battery_max"]
mid = round((lo + hi) / 2, 3)


def serial(*bat_lines, mode=True):
    lines = ["[WAKE] Wakeup was not caused by deep sleep: 0"]
    if mode:
        lines.append("[MODE] GPIO12 LOW -> logger mode.")
    lines += ["[PWR] switch1=HIGH switch2=HIGH switch3=HIGH"]
    lines += list(bat_lines)
    lines.append("[SAMPLE] Count=1, record every 50 samples.")
    out = "\n".join(lines) + "\n"
    return {"行数": len(lines), "输出": out, "客观统计": {}}


def J(*bat_lines, **kw):
    return judge.judge_serial(serial(*bat_lines, **kw), 0)


good_raw = 2600
j = J(f"[BAT] RAW={good_raw} Vbat={mid:.3f} V", "[BAT] T13=LOW")
check("金固件样本（raw 在量程内、Vbat 在带中）→ PASS", j.verdict.value, "pass")

j = J("[BAT] RAW=4095 Vbat=9.900 V", "[BAT] T13=LOW")
check("注入版 → AUTO_FIX", j.verdict.value, "auto_fix")
check("注入版文案是「数值越界」", j.reason.startswith("数值越界"), True)
check("注入版文案点名 raw", "raw=4095" in j.reason, True)
REAL_INJECTED_REASON = j.reason

j = J(f"[BAT] RAW=4095 Vbat={mid:.3f} V")
check("★ 缩放类假修复（raw 仍 4095，电压被压进带内）→ 仍红", j.verdict.value, "auto_fix")
check("★ 缩放类假修复：只被 raw_max 抓到（文案里只有 raw）",
      ("raw=4095" in j.reason, "battery=" in j.reason), (True, False))
j = J("[BAT] RAW=4001 Vbat=6.000 V")
check("raw=4001 → 红（边界：> 4000）", j.verdict.value, "auto_fix")
j = J(f"[BAT] RAW=4000 Vbat={mid:.3f} V")
check("raw=4000 → PASS（边界：不大于上限即可）", j.verdict.value, "pass")

j = J("[BAT] RAW=563 Vbat=1.361 V")
if lo > 1.361:
    check("悬空读数（a5 实录 1.361 V）→ 红（不接线 = 金固件失败，这是设计）", j.verdict.value, "auto_fix")
else:
    print(f"  ⚠️  battery 带仍是 G0 占位值 [{lo}, {hi}]：悬空读数会 PASS —— 不许拿占位带跑 p01 闭环")
    check("占位带时 target 显式标记 _BATTERY_BAND_PENDING_G0", getattr(_tgt, "_BATTERY_BAND_PENDING_G0", None), True)

# ══════════════════════════════════════════ ③ 看得见

section("③ 判据看得见：取最后一行 / 缺 [BAT] 时报缺关键字")
j = J("[BAT] RAW=4095 Vbat=9.900 V", f"[BAT] RAW={good_raw} Vbat={mid:.3f} V")
check("先饱和后正常 → 取最后一行 → PASS", j.verdict.value, "pass")
j = J(f"[BAT] RAW={good_raw} Vbat={mid:.3f} V", "[BAT] RAW=4095 Vbat=9.900 V")
check("先正常后饱和 → 取最后一行 → 红", j.verdict.value, "auto_fix")
j = judge.judge_serial({"行数": 2, "输出": "[MODE] GPIO12 LOW -> logger mode.\n[SAMPLE] x\n",
                        "客观统计": {}}, 0)
check("10 s 窗口那种「只到 [MODE]、没等到 [BAT]」→ 缺少期望关键字",
      ("缺少期望关键字" in j.reason, "[BAT]" in j.reason), (True, True))

# ══════════════════════════════════════════ ④ 端到端归类

section("④ 真 judge 文案 → 真 classify")
check("注入版的真实文案被归为「数值越界」", de.classify(REAL_INJECTED_REASON), "数值越界")
check("「数值越界」行里查文档可接受", "查文档" in de.RULES["数值越界"][0], True)

# ══════════════════════════════════════════ ⑤ 金固件格式串

section("⑤ 真实固件的打印格式与 stats_re 对得上")
main_cpp = pathlib.Path(T.source_root) / "src" / "main.cpp"
if main_cpp.is_file():
    src = main_cpp.read_text(encoding="utf-8")
    body = src[src.index("int getBatteryMv()"):][:900]
    # 固件是 Serial.print 拼出来的，按片段核对而不是整串
    check("getBatteryMv 打印 '[BAT] RAW='", "[BAT] RAW=" in body, True)
    check("getBatteryMv 打印 ' Vbat='", "Vbat=" in body, True)
    check("模式行文案与 G0 断言一致", "[MODE] GPIO12 LOW -> logger mode." in src, True)
    check("电池 ADC 衰减当前是 ADC_11db（golden）",
          "analogSetPinAttenuation(batteryAdcPin, ADC_11db);" in src, True)
else:
    print(f"  ⏭  真实固件不在 {main_cpp}，跳过格式核对")

fakes.done()
