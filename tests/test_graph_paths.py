"""整图的路径覆盖矩阵。

【和 test_graph_e2e.py 的分工】
  · e2e   —— 历史事故的剧本档案，一条用例对应一次真实故障。只增不改。
  · 本文件 —— 覆盖矩阵。目标是机械地做到「每个节点被整图走过至少一次、
              每条条件边的每个出口被取到至少一次」，不需要故事。

2026-09-20 审计发现 e2e 从没走过这四条：
  · 查文档动作 → n_lookup_docs + after_lookup
  · 查板子动作 → n_probe + after_probe，尤其是【取证→烧录→读串口】这条恢复链
  · 等人的恢复边 → human_resume 回读串口 / 回编译
  · 诊断侧的 infra_error 分支（只测过 fixer 侧的）
"""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import fakes                                      # noqa: E402
from fakes import check, sealed, FakeMCP          # noqa: E402

import diagnose                                   # noqa: E402
import graph                                      # noqa: E402

GOOD = "BOOT_OK\n" + "\n".join(["STATS n=8 avg=30.60 min=29.80 max=32.40"] * 6)
OK_COMPILE = {"编译结果": "成功", "构建产物": "/tmp/build-x"}
OK_FLASH = {"烧录结果": "成功", "端口": "/dev/cu.fake"}
OK_SERIAL = {"行数": 7, "输出": GOOD, "客观统计": {}}
BAD_SERIAL = {"行数": 2, "输出": "noise\nmore noise", "客观统计": {}}
FIX_OK = {"edits": [{"file": "x.ino", "old": "a", "new": "b"}],
          "说明": "（桩）", "基础设施失败": ""}


def D(action, **kw):
    return diagnose.Decision(action, "（桩）", **kw)


def nodes_of(state):
    """这一跑实际走过哪些节点 —— 从 rounds / 状态痕迹反推。"""
    return state


# ══════════════════════════════════════════ 路径 1：查文档

print("路径①  诊断 → 查文档 → 修复 → 编译 → …（整图从未走过）")

DOC = {"命中数": 2, "摘要": "RTC_CNTL_BROWN_OUT_REG bit0 是使能位"}
with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[BAD_SERIAL, OK_SERIAL]),
            decisions=[D("查文档")], fixes=[FIX_OK], docs=DOC,
            forensics={}) as f:
    st = f.run_graph()
    check("① 最终 PASS", st.get("outcome"), "PASS")
    check("① 查文档节点真的跑了", len(f.docs_calls), 1)
    # ★ 检索结果必须到达 fixer —— 否则查文档这个动作等于白花一轮
    hint = f.model.fix_kwargs[-1]["hint"]
    check("① 摘要传到了 fixer 的 hint 里", DOC["摘要"] in hint, True)
    check("① hint 里有「文档检索结果」小标题",
          "【文档检索结果，供参考】" in hint, True)
    check("① rounds 里落了查文档记录",
          any("查文档" in r for r in st["rounds"]), True)
    check("① 没碰真东西", f.escapes(), [])


# ══════════════════════════════════════════ 路径 2：取证恢复链

print("\n路径②  诊断 → 查板子（破坏性）→ 烧录 → 读串口（整图从未走过）")
print("        这条是「取证会停掉应用、必须重烧恢复」那个设计的唯一端到端验证")

with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[BAD_SERIAL, OK_SERIAL]),
            decisions=[D("查板子", forensics=["verify_image"])],
            fixes=[FIX_OK],
            forensics={"verify_image": {"结论": "板上跑的就是本地这份构建"}}) as f:
    st = f.run_graph()
    check("② 取证被执行", len(f.forensics.calls), 1)
    check("② 申请的项被带上",
          "verify_image" in f.forensics.calls[0]["names"], True)
    # ★ 破坏性取证把芯片留在下载模式 —— 必须再烧一次才能回到运行态。
    #   实测 --after hard-reset 救不回来，但烧录能（a8-tasks-4）。
    check("② 取证后又烧了一次（恢复运行态）",
          f.mcp.calls.count("flash"), 2)
    check("② 恢复后读串口拿到了好数据", st.get("outcome"), "PASS")
    check("② 取证结果留在 state 里", "verify_image" in st["forensics_result"], True)
    check("② 申请已清空", st.get("forensics_request"), [])

print("\n        只查免费项时【不】该多烧一次")
with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[BAD_SERIAL, OK_SERIAL]),
            decisions=[D("查板子", forensics=["board_identity"]), D("改代码")],
            fixes=[FIX_OK],
            forensics={"board_identity": {"结论": "应用在跑"}}) as f:
    st = f.run_graph()
    check("② 免费取证不触发重烧", f.mcp.calls.count("flash"), 2)  # 首烧 + 改完重烧
    check("② 免费取证后回诊断继续判断", len(st["decisions"]) >= 2, True)


# ══════════════════════════════════════════ 路径 3：等人的恢复边

print("\n路径③  等人 → 人做完 → 回读串口（不重烧）")

with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[{"拒绝原因": "检测不到开发板"}, OK_SERIAL]),
            decisions=[D("改代码")], fixes=[FIX_OK], forensics={},
            interactive=True, ask_human=lambda todo: True) as f:
    st = f.run_graph()
    check("③ 人做完之后闭环继续", st.get("outcome"), "PASS")
    # ★ 恢复入口是读串口不是编译：这类待办不改代码也不改 flash 内容，
    #   重烧一次纯属浪费，还白吃一次烧录预算
    check("③ 只烧了一次（没因为人工介入重烧）", f.mcp.calls.count("flash"), 1)
    check("③ 没重新编译", f.mcp.calls.count("compile"), 1)
    check("③ 待办是具体动作不是「需要人工介入」",
          "RESET" in f.ask_seen[-1]["动作"], True)

print("\n        人放弃 → 收摊")
with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[{"拒绝原因": "检测不到开发板"}]),
            decisions=[D("改代码")], fixes=[FIX_OK], forensics={},
            interactive=True, ask_human=lambda todo: False) as f:
    st = f.run_graph()
    check("③ 放弃后 outcome = ASK_HUMAN", st.get("outcome"), "ASK_HUMAN")
    check("③ 报告里带着待办", "RESET" in st["final_message"], True)


# ══════════════════════════════════════════ 路径 4：诊断侧 infra

print("\n路径④  诊断节点的 infra_error 分支（此前只测过 fixer 侧）")

with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[BAD_SERIAL]),
            decisions=[D("升级给人", infra_error="OAuth token expired")],
            fixes=[FIX_OK], forensics={}) as f:
    st = f.run_graph()
    check("④ outcome = INFRA_ERROR", st.get("outcome"), "INFRA_ERROR")
    check("④ 一行代码都没改", st.get("fix_round", 0), 0)
    check("④ 没有白烧板子", f.mcp.calls.count("flash"), 1)


# ══════════════════════════════════════════ 契约：details 真的到了模型手里

print("\n★ 整图层复核：verdict_details 穿过 langgraph 到了诊断节点")
print("  （这是那个 bug 的第二次独立钉死 —— 静态扫描是第一次）")

with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5"}],
                        compile=[OK_COMPILE], flash=[OK_FLASH],
                        serial=[BAD_SERIAL]),
            decisions=[D("升级给人")], fixes=[FIX_OK], forensics={}) as f:
    f.run_graph()
    details = f.model.decide_kwargs[-1]["details"]
    check("details 非空（修复前恒为 {}）", bool(details), True)
    check("details 里有逐条判据", "①非空" in details, True)
    check("details 指出了是哪一条挂的", details.get("③期望关键字"), False)
    check("details 里有缺了什么", "缺少" in details, True)
    # 顺带把记忆也验了 —— 它和 details 是模型仅有的两份上下文
    check("rounds 传给了 decide", f.model.decide_kwargs[-1]["rounds"] is not None, True)
    check("forensics_seen 传了", "forensics_seen" in f.model.decide_kwargs[-1], True)


# ══════════════════════════════════════════ 元断言：条件边的出口都在 path_map 里

print("\n★ 元断言：每条条件边的返回值必须在图声明的 path_map 里")
print("  （path_map 从编译后的图里取，不在测试里复抄 —— 复抄的话改错了两边一起错）")

EDGE_INPUTS = {
    graph.after_compile: [
        {"verdict": "auto_fix", "compile_result": {"编译结果": "成功"}},
        {"verdict": "auto_fix", "compile_result": {"编译结果": "失败"}},
        {"verdict": "auto_fix", "compile_result": {"编译结果": "失败"}, "fix_round": 99},
    ],
    graph.after_flash: [
        {"flash_result": {"烧录结果": "成功"}},
        {"flash_result": {"烧录结果": "失败"}, "verdict": "ask_human"},
        {"flash_result": {"烧录结果": "失败"}, "flash_fail": 0},
        {"flash_result": {"烧录结果": "失败"}, "flash_fail": 99},
    ],
    graph.after_serial: [
        {"verdict": "pass"}, {"verdict": "ask_human"},
        {"verdict": "auto_fix"}, {"verdict": "auto_fix", "fix_round": 99},
    ],
    graph.after_diagnose: [
        {"action": a, "decisions": []} for a in
        ("改代码", "再采数据", "查文档", "重烧一次", "查板子", "升级给人", "不存在的动作")
    ] + [{"action": "改代码", "decisions": [{}] * 99}],
    graph.after_fix: [{}, {"infra_error": "x"}],
    # 2026-10-06 ReAct 回边：检索分数低 → 回诊断换个说法再查。
    # 三个出口：修复（查到了）/ 诊断（没查到且还有次数）/ 问人（infra）。
    # 注意第三个用例必须【次数没到顶】，到顶就去修复了 —— 这正是
    # 「模型可以决定再查一次，但不能决定一直查下去」那条护栏。
    graph.after_lookup: [
        {},                                                        # 查到了 → 修复
        {"infra_error": "x"},                                      # → 问人
        {"doc_tried": [{"疑似没有": True}], "doc_lookups": 1},      # → 诊断
        {"doc_tried": [{"疑似没有": True}],
         "doc_lookups": graph.MAX_DOC_LOOKUPS},                     # 到顶 → 修复
    ],
    graph.after_probe: [{"board_offline": True}, {"board_offline": False}],
    graph.after_wait_human: [{}, {"human_resume": "读串口"}, {"human_resume": "编译"}],
}

# 从【编译后的图】里取每个节点的合法分支名。
# langgraph 的优化：分支名与目标节点名相同时 e.data 是 None，
# 所以真正的分支名是 `e.data or e.target`。
_g = graph.build().get_graph()
PATH_MAP: dict = {}
for _e in _g.edges:
    if getattr(_e, "conditional", False):
        PATH_MAP.setdefault(_e.source, set()).add(_e.data or _e.target)

# 条件边函数 → 它挂在哪个节点上
EDGE_SOURCE = {
    graph.after_compile: "编译", graph.after_flash: "烧录",
    graph.after_serial: "读串口", graph.after_diagnose: "诊断",
    graph.after_fix: "修复", graph.after_lookup: "查文档",
    graph.after_probe: "取证", graph.after_wait_human: "等人",
}

bad = []
for fn, inputs in EDGE_INPUTS.items():
    src = EDGE_SOURCE[fn]
    allowed = PATH_MAP[src]
    for o in {fn(i) for i in inputs}:
        if o not in allowed:
            bad.append((fn.__name__, o, sorted(allowed)))
check("所有条件边的返回值都在图声明的 path_map 里", bad, [])

# 「再采数据」复用 after_serial，它的 path_map 应当和「读串口」一致
check("再采数据与读串口共用同一套出口",
      PATH_MAP["再采数据"], PATH_MAP["读串口"])

print("\n★ 出口覆盖率：每条边声明的出口，用例是否都取到了")
miss = []
for fn, inputs in EDGE_INPUTS.items():
    src = EDGE_SOURCE[fn]
    got = {fn(i) for i in inputs}
    gap = PATH_MAP[src] - got
    flag = "✅" if not gap else "❌"
    print(f"       {flag} {fn.__name__:20s} {len(got)}/{len(PATH_MAP[src])} "
          f"{sorted(got)}" + (f"  漏：{sorted(gap)}" if gap else ""))
    if gap:
        miss.append((fn.__name__, sorted(gap)))
check("每条条件边声明的出口都被用例取到过", miss, [])

fakes.done()
