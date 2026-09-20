"""被测工程档案的单元测试 —— 守「这套工具能不能用在别的项目上」。

B8 要回答的问题是：**autoflash 只是对自家玩具固件有效，还是真的通用？**
判据与判定逻辑分离是这个问题的前提；这一层守的就是分离没有退化。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import target

fails = []
def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


print("① 档案表")
check("至少两个 target（否则谈不上通用）", len(target.TARGETS) >= 2, True)
check("自带固件在册", "selftest" in target.TARGETS, True)
check("农业传感器在册", "starved-logger" in target.TARGETS, True)

print("② 默认行为不变 —— 重构不能破坏原有闭环")
os.environ.pop("ESP32_AUTOFLASH_TARGET", None)
t = target.current()
check("默认是 selftest", t.id, "selftest")
check("默认期望关键字未变", t.expect_keywords, ("BOOT_OK", "STATS"))
check("默认 sketch 指向本仓库", t.sketch_dir.endswith("esp32-autoflash/sketch"), True)

print("③ 切换生效")
os.environ["ESP32_AUTOFLASH_TARGET"] = "starved-logger"
t2 = target.current()
check("切到了另一个工程", t2.id, "starved-logger")
check("期望关键字随之变化", t2.expect_keywords != t.expect_keywords, True)
check("数值判据也不同", t2.numeric_checks != t.numeric_checks, True)
os.environ.pop("ESP32_AUTOFLASH_TARGET", None)

print("④ 未知 target 要明确报错，不能静默回退")
os.environ["ESP32_AUTOFLASH_TARGET"] = "does-not-exist"
try:
    target.current()
    check("未知 target 抛错", False, True)
except SystemExit as e:
    check("未知 target 抛 SystemExit", True, True)
    check("错误信息列出可选项", "starved-logger" in str(e), True)
os.environ.pop("ESP32_AUTOFLASH_TARGET", None)

print("⑤ allow_root 是显式授予，不是默认放开")
check("自带固件不声明 allow_root（用仓库根）", target.SELFTEST.allow_root, "")
check("外部工程必须显式声明", bool(target.STARVED_LOGGER.allow_root), True)
# 第一次切过去时 embedded-mcp 直接拒绝了，说明这道护栏真的在挡
check("授予范围是构建目录的父目录，不是 /tmp",
      target.STARVED_LOGGER.allow_root.rstrip("/") not in ("/tmp", "/private/tmp"), True)

print("⑥ 判定层确实在读档案，而不是留着硬编码常量")
import importlib
import judge
importlib.reload(judge)
check("judge 的关键字来自档案", judge.EXPECT_KEYWORDS, target.current().expect_keywords)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)
