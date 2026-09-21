"""窗口形状差分。

【它抓什么】
periodic 判据抓的是「你说过它必须在」；形状差分抓的是「它以前在，现在没了」
和「它以前没有，现在冒出来了」—— 不需要任何人预先声明。
长时测试里最值钱的信号往往属于后者。
"""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import soak_judge as sj                           # noqa: E402
import soak_shape as sh                           # noqa: E402
import soak_spec                                  # noqa: E402

SPEC = soak_spec.load(str(ROOT / "soak_specs" / "starved-tasks.yaml"))


def W(idx, body, phase="steady"):
    return sj.observe({"输出": body, "行数": body.count("\n") + 1,
                       "客观统计": {"复位标记出现次数": 0}},
                      idx=idx, phase=phase, requested_s=60, wall_s=60)


print("归一化 —— 成败在这里")
check("数字抹成占位符", sh.canon("heap=182088 min=179252"), "heap=# min=#")
check("十六进制抹成 0xX", sh.canon("Backtrace: 0x4200abcd:0x3fc9"), "Backtrace: 0xX:0xX")
# ★ 必须单遍交替匹配。分两遍的话第二遍会吃掉第一遍的产物：
#   0x4200abcd →(hex)→ 0xX →(num)→ #xX，因为占位符里那个 0 也是数字
check("hex 先于数字（否则 0xX 会被啃成 #xX）", sh.canon("addr 0x42 n=42"), "addr 0xX n=#")
check("空白压平", sh.canon("a    b\tc"), "a b c")
check("同一行不同读数 → 同一个形状",
      sh.canon("heap=182088") == sh.canon("heap=159600"), True)

print("\n差分")
BASE = "[SUPERV] stack_free sensor=2576 heap=182088\nSoil moisture raw value: 75"
LATER = "[SUPERV] stack_free sensor=2500 heap=159600\nSoil moisture raw value: 81"

# 只是读数变了 → 不该报。这是整个功能成不成立的分界
_same = sh.summary([W(i, BASE) for i in range(4)] + [W(i, LATER) for i in range(4, 8)], SPEC)
check("只是读数变了 → 形状一致", _same["status"], "一致")
check("一致时的说法里带对比范围", "vs" in sh.describe(_same), True)

# 后半段冒出一条新行
NEW = LATER + "\n[NET] client 3 timeout after 5000ms"
_add = sh.summary([W(i, BASE) for i in range(4)] + [W(i, NEW) for i in range(4, 8)], SPEC)
check("新出现的行被挑出来", len(_add["新出现"]), 1)
check("带首见窗口号", _add["新出现"][0]["首见窗口"], 4)
check("渲染里有 + 号", "+ " in sh.describe(_add), True)

# 后半段少了一条 —— 反方向同样是故障信号，而且更容易被忽略
_gone = sh.summary([W(i, BASE) for i in range(4)] +
                   [W(i, "Soil moisture raw value: 81") for i in range(4, 8)], SPEC)
check("消失的行也被挑出来", len(_gone["不见了"]), 1)
check("消失的正是 supervisor 那条", "SUPERV" in _gone["不见了"][0], True)

print("\n★ 用【并集】而不是「窗口 1 vs 窗口 N」")
print("  低频行不会每个窗口都有，逐窗口比的话它在大部分窗口里都是「不见了」")
# 传感器块 30s 一次，60s 窗口里有时 1 次有时 2 次 —— 相位差不该报成差异
_phase = [W(0, BASE), W(1, "[SUPERV] stack_free sensor=2576 heap=182000"),
          W(2, BASE), W(3, "[SUPERV] stack_free sensor=2576 heap=181000"),
          W(4, BASE), W(5, "[SUPERV] stack_free sensor=2570 heap=180000"),
          W(6, BASE), W(7, "[SUPERV] stack_free sensor=2560 heap=179000")]
check("相位差不报成差异", sh.summary(_phase, SPEC)["status"], "一致")

# ★ 更狠的一个：低频行只在偶数窗出现。
# 如果首段只取 1 个窗口（恰好是奇数窗、没有这条），它就会显示成「新出现」；
# 取一段窗口的并集才吸收得掉这种相位差。
_LOW = "Soil moisture raw value: 75"
_alt = [W(i, "[SUPERV] stack_free heap=182000" + ("\n" + _LOW if i % 2 else ""))
        for i in range(12)]
_r = sh.summary(_alt, SPEC)
check("低频行的相位差不报成差异（并集吸收）", _r["status"], "一致")

print("\n边界")
# ★「没有可比对象」和「没有差异」必须说得不一样 ——
#   第一版两者都返回空，人分不清是没话说还是没得比
_few = sh.summary([W(0, BASE), W(1, BASE)], SPEC)
check("窗口不足 → 单独一种状态", _few["status"], "窗口不足")
check("窗口不足的说法和「一致」不同",
      sh.describe(_few) != sh.describe(_same), True)
check("窗口不足时明说没做差分", "没做形状差分" in sh.describe(_few), True)

# 热身窗口不参与 —— 启动日志是一次性的，否则整屏「不见了」
_warm = [W(0, "ESP-ROM:esp32s3\nrst:0x1 (POWERON)\n[SD] init", phase="settle")] + \
        [W(i, BASE) for i in range(1, 9)]
check("热身窗口不进基线", sh.summary(_warm, SPEC)["status"], "一致")

# 台面预期日志不进差分
_benign = sh.summary(
    [W(i, BASE) for i in range(4)] +
    [W(i, BASE + "\n[DHT11] Failed to read from DHT11") for i in range(4, 8)], SPEC)
check("benign_lines 被扣掉", _benign["status"], "一致")

# ★ 截断窗口不进基线 —— tail 按字符切，残行会制造出从没有过的假形状。
# 用例要让残行落在【后半段】，这样它进基线的话就会显示成「新出现」。
_trunc = [sj.observe({"输出": "…（已省略前 99 字符）\nrupted fragment line\n" + BASE,
                      "行数": 3, "客观统计": {"复位标记出现次数": 0}},
                     idx=i, phase="steady", requested_s=60, wall_s=60)
          for i in (6, 7)]
_mix = sh.summary([W(i, BASE) for i in range(6)] + _trunc, SPEC)
check("截断窗口不进基线（残行不该变成「新出现」）", _mix["status"], "一致")

# ★ 截断窗口不进基线，守的【不是残行】—— 残行在 soak_judge.observe 里
# 就已经丢掉了（那边有独立用例）。这里守的是「截断窗口的视野不完整」：
# 它看不到窗口头部的行，一旦落在尾段，那些行就会被报成「不见了」。
#
# 造法：截断窗口的正文里【只剩】SOIL，SUPERV 那行在被丢掉的头部里。
# 不过滤的话，SUPERV 会显示成「不见了」。
_partial = [sj.observe(
    {"输出": "…（已省略前 999 字符）\nfragment\nSoil moisture raw value: 81",
     "行数": 20, "客观统计": {"复位标记出现次数": 0}},
    idx=i, phase="steady", requested_s=60, wall_s=60) for i in (10, 11)]
_mix2 = sh.summary([W(i, BASE) for i in range(10)] + _partial, SPEC)
check("尾段是截断窗口时不报「不见了」（它的视野本来就不全）",
      _mix2["status"], "一致")
check("SUPERV 没被误报成消失",
      any("SUPERV" in g for g in (_mix2.get("不见了") or [])), False)

fakes.done()
