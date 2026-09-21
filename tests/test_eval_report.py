"""评测汇总的统计口径。

【为什么值得单独测一个「打印函数」】
这个函数打出来的数字，是这个项目对外说的全部结论。
B6 那条「5 个动作只用过 2 个」当初是**手算**出来的 ——
手算的结论不会在下一次评测时自动复查，而结论一旦写进简历就再没人回头验。

所以这里钉的不是措辞，是三条口径：
  · 动作分布要覆盖【全部】动作，包括一次都没被选过的（那恰恰是最重要的信号）
  · 「问人」要单独出现，且把问题原文打出来
  · 有 case 跑挂（没有 outcome）时，分母不能把它算进去
"""
import io
import pathlib
import sys
from contextlib import redirect_stdout

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(HERE.parent))

import fakes                                       # noqa: E402
from fakes import check                            # noqa: E402

import diagnose                                    # noqa: E402
import run_eval                                    # noqa: E402


def rec(**kw):
    d = {"expect": "PASS", "outcome": "PASS", "category": "compile",
         "fix_rounds": 1, "行为正确": True}
    d.update(kw)
    return d


def out_of(results):
    buf = io.StringIO()
    with redirect_stdout(buf):
        run_eval.report(results)
    return buf.getvalue()


print("动作分布")

TXT = out_of([
    rec(actions_taken=["改代码", "改代码", "查板子"]),
    rec(actions_taken=["改代码", "问人"],
        questions=["这块板的电池分压是 200k/100k 吗？"]),
])

# ★ 一次都没被选过的动作【必须】出现在表里（带计数 0）。
#   只列用过的，就永远看不见「动作空间有七个、模型只用两个」——
#   而那正是 B6 测出来的、也是唯一能推动改 prompt 的信号。
#
#   第一版我写的是 `a in TXT` —— 变异测试当场证明它没用：
#   把循环改成只遍历用过的动作，七个名字照样全在输出里，
#   因为下面那行「从没被选过：…」也会列出它们。
#   今晚同一个错误犯了两次（README 守卫也是），所以断言落到【表格行】上。
def _table_rows(txt):
    """取「动作分布」那一节里形如 `  动作名  次数  百分比` 的行。"""
    if "动作分布" not in txt:
        return {}
    blk = txt.split("动作分布", 1)[1].split("★", 1)[0].split("按类别", 1)[0]
    rows = {}
    for ln in blk.splitlines():
        parts = ln.split()
        if len(parts) >= 3 and parts[1].isdigit() and parts[2].endswith("%"):
            rows[parts[0]] = int(parts[1])
    return rows


ROWS = _table_rows(TXT)
for a in diagnose.ACTIONS:
    check(f"动作「{a}」在分布表里有一行", a in ROWS, True)
check("没被选过的动作计数是 0", ROWS.get("重烧一次"), 0)
check("计数正确（改代码 3 次）", ROWS.get("改代码"), 3)
check("计数正确（问人 1 次）", ROWS.get("问人"), 1)
check("没被选过的动作被点名", "从没被选过" in TXT, True)
check("点名里有「重烧一次」（这批确实没选过）", "重烧一次" in TXT.split("从没被选过")[1][:60], True)
check("用过的动作不进「从没被选过」",
      "改代码" in TXT.split("从没被选过")[1][:60], False)
check("决策总数正确（3+2）", "共 5 次决策" in TXT, True)

print("\n「问人」单独成节")

check("问人次数出现", "模型问人 1 次" in TXT, True)
# ★ 问题原文必须打出来。一个高频重复的问题多半说明某份 README 缺了一句话，
#   而那是可以一劳永逸补上的 —— 只报次数看不出这件事。
check("问题原文打出来了", "200k/100k" in TXT, True)

TXT2 = out_of([rec(actions_taken=["问人", "问人"], questions=["同一个问题", "同一个问题"])])
check("重复的问题被合并计数", "×2" in TXT2, True)

TXT3 = out_of([rec(actions_taken=["改代码"])])
check("没人问人时不出现这一节", "模型问人" in TXT3, False)

print("\n分母")

# 跑挂的 case（没有 outcome 键）不该进分母 —— 否则正确率被 INFRA 稀释
TXT4 = out_of([rec(), rec(), {"expect": "PASS", "category": "compile"}])
check("跑挂的 case 不进分母", "评测汇总（2 个 case）" in TXT4, True)

check("完全没有完成的 case 时不崩", out_of([{"expect": "PASS"}]), "")
check("空列表不崩", out_of([]), "")

# 没有 actions_taken（老的 run json）时不崩、也不打空表
TXT5 = out_of([rec()])
check("老记录没有 actions_taken 也不崩", "行为正确率" in TXT5, True)
check("没有决策记录时不打空的动作分布表", "动作分布" in TXT5, False)

fakes.done()
