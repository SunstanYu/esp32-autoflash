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


# ★ 基线从哪来 —— 这是这个功能最脆弱的地方，值得写清楚
#
# 第一版是「每次判 PASS 就覆盖基线」。看起来自然，实际有毒：
#
# 2026-09-20 那次，串口里刷满 `⚠ sensor task stalled`，而四条判据全过。
# 如果差分那时就存在，【那份被污染的输出会成为基线】，
# 从此 task stalled 就是「正常」，永远比不出来。
# 也就是说：基线会继承它本该弥补的那种盲点。
#
# 所以改成两条规则：
#
#   ① 第一次没有基线 → 采纳，但【明确告诉人这是第一次，没得比】。
#      现在最容易被误读的就是这里：没基线和没差异都返回空，打印出来一样。
#
#   ② 之后的 PASS，只有【差分为空】时才刷新基线。
#      差分非空 = 输出变了但没人说过这是对的 → 基线【不动】，
#      继续每一轮都报，直到人显式认领（promote）。
#      这样渐变型缺陷也逃不掉 —— 温水煮青蛙靠的正是「每一步都被默默接受」。
#
# 另外基线要带着【它是在什么条件下抓的】：
# 同一份固件，接了传感器和没接传感器，输出天然不同。
# 拿台面板的基线去比接了 DHT11 的板子，两边都是噪声。
# 条件对不上就拒绝比较，而不是报一堆假阳性。

_SCHEMA = 2


def path_for(target_id: str) -> str:
    return os.path.join(BASE_DIR, f"{target_id}.json")


def _load(target_id: str) -> dict | None:
    import json
    p = path_for(target_id)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        return d if d.get("schema") == _SCHEMA else None
    except Exception:
        return None


def _env_of(tgt) -> dict:
    """基线的适用条件。条件不同的两次跑，输出本来就不该一样。"""
    return {"target": getattr(tgt, "id", "?"),
            "hardware_present": sorted(getattr(tgt, "hardware_present", ()) or ()),
            "expected_absent": sorted(getattr(tgt, "expected_absent", ()) or ())}


def save(target_id: str, serial: str, tgt=None, meta: dict | None = None) -> None:
    """写基线。调用方负责决定【该不该写】（见 update 的规则）。"""
    import json
    import time as _t
    if not serial.strip():
        return
    os.makedirs(BASE_DIR, exist_ok=True)
    rec = {"schema": _SCHEMA, "saved_at": _t.strftime("%Y-%m-%d %H:%M:%S"),
           "env": _env_of(tgt) if tgt is not None else {"target": target_id},
           "serial": serial, **(meta or {})}
    with open(path_for(target_id), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)


def compare(target_id: str, serial: str, tgt=None) -> dict:
    """返回带 status 的差分结果。

    status 取值 —— 调用方必须能区分它们，不能都当成「没问题」：
        无基线     第一次跑这个 target，没得比
        环境不同   基线是在别的硬件条件下抓的，比了也是噪声
        一致       比过了，没有形状上的差异
        有差异     比过了，有差异（明细在「新出现」/「不见了」里）
    """
    if not serial.strip():
        return {"status": "无输出"}
    base = _load(target_id)
    if base is None:
        return {"status": "无基线"}
    if tgt is not None and base.get("env", {}) != _env_of(tgt):
        return {"status": "环境不同", "基线环境": base.get("env"),
                "当前环境": _env_of(tgt)}

    old, new = _shapes(base["serial"]), _shapes(serial)
    add, gone = sorted(new - old), sorted(old - new)
    return {"status": "有差异" if (add or gone) else "一致",
            "新出现": add, "不见了": gone,
            "基线时间": base.get("saved_at"), "基线来自": base.get("run_id")}


def update(target_id: str, serial: str, tgt=None, meta: dict | None = None) -> str:
    """PASS 之后调用。返回做了什么，给日志用。

    只有【第一次】和【差分为空】才写。差分非空时故意不写 ——
    否则「输出变了但四条判据没管」这件事会被默默吸收进基线，
    下一轮就比不出来了。要认领得显式 promote()。
    """
    d = compare(target_id, serial, tgt)
    st = d.get("status")
    if st == "无基线":
        save(target_id, serial, tgt, meta)
        return "已建立首个基线（第一次跑，没有可比对象）"
    if st == "一致":
        save(target_id, serial, tgt, meta)
        return "基线已刷新（与上次形状一致）"
    if st == "环境不同":
        return "环境与基线不符，未刷新"
    return ("输出与基线不一致，【基线保持不动】——"
            "确认这些变化是预期的，就跑 `python baseline.py promote` 认领")


def promote(target_id: str, serial: str, tgt=None, meta: dict | None = None) -> None:
    """人显式认领：这一跑是对的，拿它当新基线。"""
    save(target_id, serial, tgt, meta)


def describe(diff: dict, limit: int = 6) -> str:
    """渲染成给人看的一段话。

    ★ 「没有基线」和「没有差异」必须说得不一样 ——
    第一版两者都返回空串，打印出来一模一样，
    人分不清它是【没话说】还是【没得比】。而第一次跑恰恰是
    你知道得最少、最需要被提醒「这次没有参照」的时候。
    """
    if not diff:
        return ""
    st = diff.get("status")
    if st == "无基线":
        return "（这个 target 还没有基线，本次无可比对象；通过后会用它建立基线）"
    if st == "环境不同":
        return (f"（基线是在别的硬件条件下抓的，不比：基线 {diff.get('基线环境')} "
                f"≠ 当前 {diff.get('当前环境')}）")
    if st in ("一致", "无输出"):
        return ""
    add, gone = diff.get("新出现") or [], diff.get("不见了") or []
    if not add and not gone:
        return ""
    bits = [f"（基线抓于 {diff.get('基线时间')}）"]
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
    import sys
    import tempfile

    if len(sys.argv) > 1 and sys.argv[1] == "promote":
        # 人显式认领最近一次运行的输出当基线
        import json
        import target as _t
        run = sys.argv[2] if len(sys.argv) > 2 else None
        runs = os.path.join(_HERE, "runs")
        if not run:
            cands = sorted((f for f in os.listdir(runs) if f.endswith(".json")),
                           key=lambda f: os.path.getmtime(os.path.join(runs, f)))
            run = cands[-1][:-5] if cands else None
        if not run:
            raise SystemExit("runs/ 下没有运行记录")
        d = json.load(open(os.path.join(runs, run + ".json"), encoding="utf-8"))
        ser = (d.get("rounds") or [{}])[-1].get("serial", "")
        if not ser.strip():
            raise SystemExit(f"{run} 里没有留档串口（旧格式的运行记录不含原始输出）")
        tgt = _t.current()
        promote(tgt.id, ser, tgt, {"run_id": run})
        print(f"已把 {run} 的输出认领为 {tgt.id} 的基线")
        raise SystemExit(0)

    GOOD = """[PWR] switch1=HIGH switch2=HIGH switch3=HIGH
[SUPERV] stack_free sensor=2584 storage=4992 net=6904 superv=1156  heap=182288
Soil moisture raw value: 77
[BAT] RAW=565 Vbat=1.366 V
[TASK] storage not ready, record kept in RAM only"""
    SAME = GOOD.replace("2584", "1500").replace("182288", "183124").replace("77", "83")
    NEW = SAME + "\n[SUPERV] \u26a0 sensor task stalled (75s silent)"

    BASE_DIR = tempfile.mkdtemp()
    print("① 第一次跑，没有基线：")
    print("   ", describe(compare("demo", GOOD)))
    print("   update →", update("demo", GOOD))

    print("\n② 只是读数变了：")
    print("   ", describe(compare("demo", SAME)) or "不报警 ✅")
    print("   update →", update("demo", SAME))

    print("\n③ 多了一行没人想到要查的：")
    print(describe(compare("demo", NEW)))
    print("   update →", update("demo", NEW))
    print("   再跑一次，基线没被污染，仍然报：",
          bool(compare("demo", NEW).get("新出现")))
