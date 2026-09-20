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

print(f"\n  {ok} 过 / {fail} 挂")
sys.exit(1 if fail else 0)
