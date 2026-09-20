"""和「上一次通过的那一跑」做差分，把没人预想到的变化挑出来。

【为什么需要它】
判据分两种漏判：

  ① 想到了，但没写成可执行的     → fail_markers 解决
  ② 【压根没想到】                → 加多少字段都没用

第二种才是真正危险的。2026-09-20 那次：`⚠ sensor task stalled` 在串口里
刷了一整屏，四条判据一条都没碰到它，代码判 PASS、闭环成功结束、
模型根本没被叫醒 —— 不是模型没发现，是没有人问过它。
而我事后能想到该检查它，只是因为【我恰好读了那段输出】。

你不可能预先列举「所有不该出现的东西」。但你可以问一个更弱、
也更容易回答的问题：**这次和上次通过时，有什么不一样？**

【难点在归一化】
固件日志里到处是变动的数值：

    [SUPERV] stack_free sensor=2584 storage=4992 ... heap=182288
    [SUPERV] stack_free sensor=1500 storage=4996 ... heap=183124

逐字比会把每一行都当成「新出现」，噪声淹没信号。所以先把数字抹成占位符
再比 —— 比的是【行的形状】，不是具体读数。具体读数有 numeric_checks 管。

【它不改判定】
差分只产出警告，不动 verdict。判定必须保持确定、可复现，
否则评测那 30 条用例的修复率就成了噪声。
差分的作用是【把值得固化成判据的东西送到人眼前】，
人看过之后决定要不要写进 fail_markers —— 模型和差分负责发现，代码负责执行。
"""
from __future__ import annotations

import os
import re

_HERE = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.join(_HERE, "runs", "baselines")

# 归一化：数字和十六进制地址抹成占位符。
#
# ★ 必须是【单遍交替匹配】，不能分两遍先抹 hex 再抹数字。
# 分两遍时第二遍会吃掉第一遍的产物：
#     0x4200abcd --(hex)--> 0xX --(num)--> #xX
# 占位符 "0xX" 里那个 0 本身就是数字。正则替换里这是个经典坑 ——
# 替换出来的文本会参与后续匹配。
#
# 交替里 hex 写在前面，所以 "0x42" 整体命中 hex 而不是被拆成 "0" + "x42"。
_TOKEN = re.compile(r"0x[0-9a-fA-F]+|\d+(?:\.\d+)?")
_WS = re.compile(r"\s+")


def canon(line: str) -> str:
    line = _TOKEN.sub(lambda m: "0xX" if m.group(0)[:2].lower() == "0x" else "#", line)
    return _WS.sub(" ", line).strip()


def _shapes(text: str) -> set[str]:
    return {c for c in (canon(l) for l in text.splitlines()) if c}


def path_for(target_id: str) -> str:
    return os.path.join(BASE_DIR, f"{target_id}.txt")


def save(target_id: str, serial: str) -> None:
    """只在判定 PASS 时调用 —— 基线必须是「已知好」的那一跑。"""
    if not serial.strip():
        return
    os.makedirs(BASE_DIR, exist_ok=True)
    with open(path_for(target_id), "w", encoding="utf-8") as f:
        f.write(serial)


def compare(target_id: str, serial: str) -> dict:
    """返回 {"新出现": [...], "不见了": [...]}。没有基线就返回空 dict。

    两个方向都要看：
      · 新出现 —— 多了一行以前没有的（本次的 task stalled 就是这种）
      · 不见了 —— 少了一行以前每次都有的（比如某个任务不再打日志了）
    后者同样是故障信号，而且更容易被忽略，因为「少了东西」不会引起注意。
    """
    p = path_for(target_id)
    if not os.path.exists(p) or not serial.strip():
        return {}
    with open(p, encoding="utf-8") as f:
        old = _shapes(f.read())
    new = _shapes(serial)
    return {"新出现": sorted(new - old), "不见了": sorted(old - new)}


def describe(diff: dict, limit: int = 6) -> str:
    """把差分渲染成给人看的一段话。没差异返回空串。"""
    if not diff:
        return ""
    add, gone = diff.get("新出现") or [], diff.get("不见了") or []
    if not add and not gone:
        return ""
    bits = []
    if add:
        bits.append("和上次通过相比【新出现】的行：")
        bits += [f"    + {x[:110]}" for x in add[:limit]]
        if len(add) > limit:
            bits.append(f"    …还有 {len(add) - limit} 行")
    if gone:
        bits.append("和上次通过相比【不见了】的行：")
        bits += [f"    - {x[:110]}" for x in gone[:limit]]
        if len(gone) > limit:
            bits.append(f"    …还有 {len(gone) - limit} 行")
    return "\n".join(bits)


if __name__ == "__main__":
    GOOD = """[PWR] switch1=HIGH switch2=HIGH switch3=HIGH
[SUPERV] stack_free sensor=2584 storage=4992 net=6904 superv=1156  heap=182288 min=179260
Soil moisture raw value: 77
[BAT] RAW=565 Vbat=1.366 V
[DHT11] Failed to read from DHT11
[TASK] storage not ready, record kept in RAM only"""
    # 同一形状、不同读数 —— 不该报
    SAME = GOOD.replace("2584", "1500").replace("182288", "183124").replace("77", "83")
    # 多了一行谁也没预先想到要检查的
    NEW = SAME + "\n[SUPERV] ⚠ sensor task stalled (75s silent, tolerance 70s)"

    import tempfile
    BASE_DIR = tempfile.mkdtemp()
    save("demo", GOOD)
    print("① 只是读数变了：", compare("demo", SAME) or "（无差异）")
    print("   →", describe(compare("demo", SAME)) or "不报警 ✅")
    print("\n② 多了一行没人想到要查的：")
    print(describe(compare("demo", NEW)))
    print("\n③ 少了一行以前每次都有的：")
    print(describe(compare("demo", "\n".join(SAME.splitlines()[:-1]))))
