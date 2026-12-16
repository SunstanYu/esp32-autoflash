#!/usr/bin/env python3
"""跑全套测试。

    .venv/bin/python tests/run_all.py            # 默认层：无硬件、无网络、无模型
    .venv/bin/python tests/run_all.py --live     # 只跑 live_*（要板子/鉴权）
    .venv/bin/python tests/run_all.py --all      # 两层都跑

【为什么要有这个文件】
在它之前，「跑全量」靠每次临时手写一个 shell 循环。2026-09-20 其中一次写成了

    for t in tests/*.py; do
      out=$(python "$t"); [ $? -eq 0 ] || fail=1      # ← fail=1 在【子 shell】里
    done
    [ $fail -eq 0 ] && echo 全绿

`$( )` 开子 shell，里面的赋值传不出来 —— **明明有失败却打印了「全绿」**。
一个会说谎的测试脚手架比没有更危险。

还有一个同类坑：数断言条数时用 `grep -c "[✅❌]"`。grep 按【字节】匹配，
多字节 UTF-8 会重复计数，当时报 138 条而实际是 170 条。所以这里用 Python 正则。

【隔离】
每个测试起独立子进程 —— 现有脚本会改模块全局（judge 的预算常量、
monkeypatch），同进程连跑会互相污染。
环境变量在这里【显式设死】，不从终端继承：test_graph.py 曾经在文件中途
才设 INTERACTIVE=0，之前的用例继承的是终端环境，
这正是「在终端手跑会卡 10 分钟」的根。
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
PY = sys.executable

MARK = re.compile(r"[✅❌]")

# 测试用这个退出码说「环境不具备」—— 见 fakes.skip_file 的注释。
# 跳过不是失败，但也【不是通过】：下面会单独列出来、在汇总行里报数量。
# 这是为了让 CI 能绿而不说谎 —— 有几个测试依赖本机资产
# （docs_cache 嵌入缓存、xtensa 工具链、隔壁仓库的固件源码），
# 干净 runner 上不可能有，但本机必须跑。
SKIP_EXIT = 77
SKIP_RE = re.compile(r"^⏭ 跳过：(.*)$", re.M)

# 显式设死，不继承终端 —— 见文件头
HERMETIC = {
    "ESP32_AUTOFLASH_INTERACTIVE": "0",   # 不等人，不会卡在 select.select
    "ESP32_AUTOFLASH_REVIEW": "0",        # 不起真模型会话
    "ESP32_AUTOFLASH_TARGET": "selftest",
}


def run_one(path: pathlib.Path, env: dict) -> tuple[bool, int, float, str]:
    t0 = time.time()
    r = subprocess.run([PY, str(path)], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    out = r.stdout + r.stderr
    # 返回原始退出码而不是 bool —— 要区分 0/失败/SKIP_EXIT 三种
    return r.returncode, len(MARK.findall(out)), time.time() - t0, out


def _purge_pycache() -> int:
    """跑之前清掉 __pycache__。

    ★ 2026-09-20 踩的坑：做变异测试时用 `cp` 还原源码，
    mtime 和文件大小恰好没让 Python 判定字节码失效，于是后续测试跑的
    还是【变异后的 .pyc】—— 两条本该变红的变异显示「没红」，
    差点让我以为断言覆盖到了而其实没有。

    一个会说谎的测试脚手架比没有更危险，所以这件事不能靠人记得。
    """
    import shutil
    n = 0
    for d in ROOT.rglob("__pycache__"):
        if ".venv" in d.parts:
            continue
        shutil.rmtree(d, ignore_errors=True)
        n += 1
    return n


def main() -> int:
    args = sys.argv[1:]
    _purged = _purge_pycache()
    want_live = "--live" in args or "--all" in args
    want_unit = "--live" not in args or "--all" in args

    env = {**os.environ, **HERMETIC}
    env.pop("ESP32_AUTOFLASH_MODEL_MAP", None)   # per-site 覆盖不继承终端：默认等价那组才测得准
    if want_live:
        env["ESP32_AUTOFLASH_LIVE"] = "1"

    todo: list = []
    if want_unit:
        todo += sorted(HERE.glob("test_*.py"))
    if want_live:
        todo += sorted(HERE.glob("live_*.py"))
    if not todo:
        print("没有要跑的测试")
        return 1

    if _purged:
        print(f"（清掉 {_purged} 个 __pycache__，防止陈旧字节码让测试说谎）")
    bad: list = []
    skipped: list = []
    total = 0
    t0 = time.time()
    for p in todo:
        rc, n, dt, out = run_one(p, env)
        total += n
        if rc == SKIP_EXIT:
            m = SKIP_RE.search(out)
            why = m.group(1) if m else "（测试没说原因）"
            skipped.append(p.name)
            print(f"⏭ {p.name:26s}  ——  跳过：{why}")
            continue
        flag = "✅" if rc == 0 else "❌"
        print(f"{flag} {p.name:26s} {n:4d} 条  {dt:5.1f}s")
        # 【通过的文件也要回显它内部的跳过】单条跳过（fakes.skipped）出现在
        # 子进程 stdout 里，而下面只在【失败】时才回显 —— 不补这几行，
        # 「这个文件里有两条没跑」在日志上完全看不见，只能靠对比断言数发现。
        # 实测：test_target_switch 本地 53 条、CI 51 条，差的就是这两条。
        for line in out.splitlines():
            if "⏭" in line:
                print(f"     {line.strip()}")
        if rc != 0:
            bad.append(p.name)
            for line in out.splitlines():
                if "❌" in line or "Error" in line or "Traceback" in line:
                    print(f"       {line}")

    ran = len(todo) - len(skipped)
    tail = f"（{len(skipped)} 个跳过）" if skipped else ""
    print(f"\n{ran} 个文件{tail} · {total} 条断言 · {time.time()-t0:.1f}s")
    if skipped:
        # 【常驻可见】绿色不等于「全跑了」，所以跳过永远列出来，不折叠。
        print(f"⏭ 跳过：{', '.join(skipped)}")
    if bad:
        print(f"❌ 失败：{', '.join(bad)}")
        return 1                       # ← 退出码，不是打印「全绿」就完事
    print("✅ 全绿")
    return 0


if __name__ == "__main__":
    sys.exit(main())
