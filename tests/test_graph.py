"""状态机结构测试 —— 验证节点、边、路由，不碰硬件也不调模型。

重点是那句「失败有多条出路」不能退化回单一路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import diagnose
import graph
import judge
from judge import Verdict

fails: list[str] = []


def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got} want={want}"))
    if not ok:
        fails.append(name)


print("① 图能编译，节点齐全")
g = graph.build()
nodes = {n for n in g.get_graph().nodes if not n.startswith("__")}
check("九个节点", nodes,
      {"状态", "编译", "烧录", "读串口", "诊断", "查文档", "再采数据", "修复", "结束"})

print("② 诊断的五个出口都能正确派发（agent 自主性的落点）")
for action, node in [("改代码", "修复"), ("再采数据", "再采数据"), ("查文档", "查文档"),
                     ("重烧一次", "烧录"), ("升级给人", "问人")]:
    check(f"{action} → {node}", graph.after_diagnose({"action": action}), node)
check("未知动作兜底到修复", graph.after_diagnose({"action": "瞎编的"}), "修复")
check("动作菜单就是这五个", set(diagnose.ACTIONS),
      {"改代码", "再采数据", "查文档", "重烧一次", "升级给人"})

print("③ 终止条件由代码决定，不问模型")
check("PASS → 直接结束",
      graph.after_serial({"verdict": Verdict.PASS.value}), "结束")
check("ASK_HUMAN → 直接问人",
      graph.after_serial({"verdict": Verdict.ASK_HUMAN.value}), "问人")
check("★ 轮次到上限 → 问人（在进诊断【之前】拦住，模型绕不过）",
      graph.after_serial({"verdict": Verdict.AUTO_FIX.value,
                          "fix_round": judge.MAX_FIX_ROUNDS}), "问人")
check("未到上限的失败 → 交给诊断（不再直奔修复）",
      graph.after_serial({"verdict": Verdict.AUTO_FIX.value, "fix_round": 0}), "诊断")

print("④ 编译失败也走诊断")
check("编译失败 → 诊断",
      graph.after_compile({"verdict": Verdict.AUTO_FIX.value,
                           "compile_result": {"编译结果": "失败"}, "fix_round": 0}), "诊断")
check("编译成功 → 烧录",
      graph.after_compile({"verdict": Verdict.AUTO_FIX.value,
                           "compile_result": {"编译结果": "成功"}}), "烧录")

print("⑤ 决策解析健壮性")
d = diagnose._parse('{"action": "查文档", "why": "要查寄存器"}')
check("正常 JSON", d.action, "查文档")
d = diagnose._parse('好的。\n```json\n{"action":"再采数据","why":"信息不足"}\n```')
check("带围栏和解释文字", d.action, "再采数据")
d = diagnose._parse("我觉得应该升级给人处理")
check("非 JSON 时从文本推断", d.action, "升级给人")
d = diagnose._parse("完全无关的输出")
check("彻底无法解析时兜底到改代码", d.action, "改代码")

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)
