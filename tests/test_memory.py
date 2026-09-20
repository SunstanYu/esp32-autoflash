"""工作记忆的回归。

每次 diagnose / fixer 都是【全新的 SDK 会话】，模型能记住的只有
我们显式序列化进 prompt 的东西。这个文件钉的就是「必须带什么」。
"""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import memory

ok = fail = 0


def chk(name, got, want):
    global ok, fail
    if got == want:
        ok += 1; print(f"  ✅ {name}")
    else:
        fail += 1; print(f"  ❌ {name}\n     得到 {got!r}\n     期望 {want!r}")


ROUNDS = [
    {"round": 0, "compile": "成功", "flash": "成功", "serial_lines": 0,
     "reason": "串口输出为空"},
    {"round": 0, "fix": {"edits": [{"file": "/x/spdl_build.ino",
                                    "old": "Serial.begin(9600);",
                                    "new": "Serial.begin(115200);"}]}},
    {"round": 1, "fix": {"edits": []}},
]
DECIS = [{"round": 0, "action": "改代码", "why": "波特率可能不对"},
         {"round": 1, "action": "改代码", "why": "再看看 setup"},
         {"round": 2, "action": "查板子", "why": "说不清", "forensics": ["verify_image"]}]

print("时间线 —— 一个新会话最少需要知道的四件事：")
tl = memory.timeline(DECIS, ROUNDS)
chk("① 判定说什么", "串口输出为空" in tl, True)
chk("② 上一步选了什么", "改代码" in tl, True)
# ★ 这两条是第一版缺的
chk("③ 实际做了什么（不是「说要做什么」）", "Serial.begin(115200)" in tl, True)
chk("④ 结果如何", "串口 0 行" in tl, True)

# ★「选了什么」和「实际做了什么」必须分开记：模型说要改代码却一个字没动，
#   是重要信号，不说破的话下一轮它会以为改过了。
chk("0 处改动要说破", "【0 处】" in tl, True)
chk("带上取证申请", "verify_image" in tl, True)
chk("只保留最近三轮", tl.count("第 "), 3)
chk("空输入返回空串", memory.timeline([], []), "")

print("\n整块记忆：")
wm = memory.working_memory({
    "decisions": DECIS, "rounds": ROUNDS,
    "forensics_result": {"verify_image": {"结论": "板上跑的就是本地这份构建"}}})
chk("含时间线", "第 0 轮" in wm, True)
chk("含已查到的板子信息", "板上跑的就是本地这份构建" in wm, True)
chk("提醒别重复查", "别重复查" in wm, True)
chk("什么都没有时返回空串", memory.working_memory({}), "")

print("\n两个调模型的节点共用同一份：")
import diagnose, fixer
chk("diagnose 用 memory.timeline", "_memory.timeline" in
    open(pathlib.Path(__file__).resolve().parents[1] / "diagnose.py",
         encoding="utf-8").read(), True)
chk("fixer.fix 接收 memory_block",
    "memory_block" in fixer.fix.__code__.co_varnames, True)
# ★ fixer 曾经是整个闭环里记忆最少的节点 —— 而它是唯一会改源码的那个
chk("FIXER_PROMPT 里有记忆位", "{memory_block}" in fixer.FIXER_PROMPT, True)
chk("FIXER_PROMPT 不再写死 sketch/sketch.ino",
    "sketch/sketch.ino" in fixer.FIXER_PROMPT, False)


print("\n★ 同一 fix_round 内的多次决策（自审时发现的 bug）：")
# fix_round 只在【修复节点】+1，所以一轮里可以走很多步：
#     诊断 → 再采数据 → 诊断 → 取证 → 诊断 → 改代码   ← 全程同一个 round
# 第一版按 round 用 .update() 合并，同轮决策互相覆盖，只剩最后一次。
MULTI = [{"round": 0, "action": "再采数据", "why": "输出可能被截断"},
         {"round": 0, "action": "查板子", "why": "说不清哪一环断了",
          "forensics": ["verify_image"]},
         {"round": 0, "action": "改代码", "why": "镜像一致，那就是代码问题"}]
MR = [{"round": 0, "compile": "成功", "serial_lines": 12, "reason": "期望关键字缺失"},
      {"round": 0, "fix": {"edits": [{"file": "/x/a.ino", "old": "A", "new": "B"}]}}]
mt = memory.timeline(MULTI, MR)
chk("第一步不被覆盖", "再采数据" in mt, True)
chk("第二步不被覆盖", "查板子" in mt, True)
chk("第三步在", "改代码" in mt, True)
# ★ 取证申请一起丢的话，下一轮会重复申请，白烧一次烧录预算
chk("取证申请不丢（否则会重复申请白烧预算）", "verify_image" in mt, True)
chk("三次决策都在", mt.count("→ 选了："), 3)
chk("顺序不乱", mt.index("再采数据") < mt.index("查板子") < mt.index("改代码"), True)

print("\n其它边界：")
chk("只有 decisions 没有 rounds 也能渲染",
    "查板子" in memory.timeline([{"round": 5, "action": "查板子", "why": "x"}], []), True)
chk("只有 rounds 没有 decisions 也能渲染",
    "串口 3 行" in memory.timeline([], [{"round": 0, "serial_lines": 3}]), True)
chk("serial_lines=0 不被当成缺失",
    "串口 0 行" in memory.timeline([], [{"round": 0, "serial_lines": 0}]), True)
chk("缺 round 字段默认归 0 不炸",
    "选了：改代码" in memory.timeline([{"action": "改代码", "why": "x"}], []), True)
chk("keep 按轮数截断",
    memory.timeline([{"round": i, "action": "改代码", "why": "x"} for i in range(6)],
                    [], keep=2).count("第 "), 2)
chk("edits 缺 new 字段不炸",
    "a.ino" in memory.timeline(
        [{"round": 0, "action": "改代码", "why": "x"}],
        [{"round": 0, "fix": {"edits": [{"file": "/x/a.ino", "old": "A"}]}}]), True)

print(f"\n  {ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)
