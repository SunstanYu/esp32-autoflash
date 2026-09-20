"""基线差分的回归。

用例来自 2026-09-20：`⚠ sensor task stalled` 在串口里刷了一整屏，
四条判据一条都没碰到它，代码判 PASS、模型根本没被叫醒。
差分要能在【没有任何人预先声明该检查它】的前提下把它挑出来。
"""
import sys, pathlib, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import baseline

baseline.BASE_DIR = tempfile.mkdtemp()

ok = fail = 0


def chk(name, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  ✅ {name}")
    else:
        fail += 1; print(f"  ❌ {name}\n     得到 {got!r}\n     期望 {want!r}")


GOOD = ("[SUPERV] stack_free sensor=2584 storage=4992 net=6904 superv=1156  heap=182288\n"
        "Soil moisture raw value: 77\n"
        "[BAT] RAW=565 Vbat=1.366 V\n"
        "[TASK] storage not ready, record kept in RAM only")

print("基线差分：")
# ★ 「没有基线」和「没有差异」必须区分得开 ——
# 第一版两者都返回空、打印一样，人分不清是没话说还是没得比。
chk("没有基线 → status 说清楚", baseline.compare("t1", GOOD)["status"], "无基线")
chk("没有基线时会明确提示", "还没有基线" in baseline.describe(baseline.compare("t1", GOOD)), True)

baseline.save("t1", GOOD)

# ★ 归一化是这个功能的成败所在：固件日志里到处是变动的数值，
#   逐字比会把每一行都当成「新出现」，噪声淹没信号。
SAME_SHAPE = (GOOD.replace("2584", "1500").replace("182288", "183124")
                  .replace("77", "83").replace("1.366", "1.402"))
d = baseline.compare("t1", SAME_SHAPE)
chk("只是读数变了 → status 一致", d["status"], "一致")
chk("只是读数变了 → 不报新增", d["新出现"], [])
chk("只是读数变了 → 不报缺失", d["不见了"], [])
chk("只是读数变了 → 渲染出来是空的", baseline.describe(d), "")

# ★ 核心用例：多了一行谁也没预先声明要检查的
NEW = SAME_SHAPE + "\n[SUPERV] ⚠ sensor task stalled (75s silent, tolerance 70s)"
d2 = baseline.compare("t1", NEW)
chk("新出现的行被挑出来", len(d2["新出现"]), 1)
chk("挑出来的正是那一行", "task stalled" in d2["新出现"][0], True)
chk("渲染里带 + 号", "+ " in baseline.describe(d2), True)

# 反方向：少了一行以前每次都有的，同样是故障信号
GONE = "\n".join(SAME_SHAPE.splitlines()[:-1])
d3 = baseline.compare("t1", GONE)
chk("消失的行也被挑出来", len(d3["不见了"]), 1)
chk("消失的正是那一行", "storage not ready" in d3["不见了"][0], True)

# 归一化本身
chk("十六进制地址被抹平", baseline.canon("Backtrace: 0x4200abcd:0x3fc9"),
    "Backtrace: 0xX:0xX")
chk("十六进制先于数字处理（否则 0x42 会被啃掉一半）",
    baseline.canon("addr 0x42 n=42"), "addr 0xX n=#")
chk("空白被压平", baseline.canon("a    b\tc"), "a b c")
chk("空串口 → status 说清楚是没输出", baseline.compare("t1", "")["status"], "无输出")

# ★ 最重要的一条：变化【不会】被默默吸收进基线。
# 2026-09-20 那次 task stalled 满屏而四条判据全过 —— 如果差分那时存在，
# 那份被污染的输出会成为基线，从此它就是「正常」，永远比不出来。
print("\n基线的来源：")
chk("差分非空时 update 不写基线",
    "保持不动" in baseline.update("t1", NEW), True)
chk("所以下一轮仍然报得出来",
    len(baseline.compare("t1", NEW)["新出现"]), 1)
chk("显式认领之后才成为基线",
    (baseline.promote("t1", NEW), baseline.compare("t1", NEW)["status"])[1], "一致")
chk("形状一致时 update 会刷新",
    "刷新" in baseline.update("t1", NEW), True)


class _Tgt:
    id = "t2"
    hardware_present = ()
    expected_absent = ("DHT11",)


class _Tgt2(_Tgt):
    expected_absent = ()          # 同一份固件，但这块板接了 DHT11


baseline.save("t2", GOOD, _Tgt)
chk("环境不同 → 拒绝比较，而不是报一堆假阳性",
    baseline.compare("t2", GOOD, _Tgt2)["status"], "环境不同")
chk("环境相同 → 正常比",
    baseline.compare("t2", GOOD, _Tgt)["status"], "一致")

print(f"\n  {ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)
