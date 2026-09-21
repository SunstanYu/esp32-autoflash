"""逐个节点的情景表：给一个构造好的 state，断言它返回什么、图往哪跳。

【和 test_graph.py / test_graph_e2e.py 的分工】
  · test_graph.py      —— 纯路由与纯函数（条件边的分支表）
  · test_graph_e2e.py  —— 历史事故的剧本档案，一条用例对应一次真实故障
  · 本文件             —— 节点函数【本身】，正常路径 + 失败注入

【为什么单独做这一层】
2026-09-20 审计：11 个节点里只有 3 个被直接调用过，其余全靠「测下游条件边」
间接覆盖。而条件边只看 state 里的几个键，节点体内的逻辑
（比如 n_flash 烧录失败时补写 rounds、n_lookup_docs 整个节点）完全没验过。

【断言键集而不是逐键断值】
多数用例断言 `set(返回值.keys())` 恰好等于某个集合。这一条同时抓两件事：
多写了一个没声明的 channel（会被 langgraph 静默丢弃），和少写了下游要的键。
"""
import sys
import pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import fakes                                      # noqa: E402
from fakes import check, sealed, FakeMCP          # noqa: E402

import diagnose                                   # noqa: E402
import graph                                      # noqa: E402
import judge                                      # noqa: E402

OK_COMPILE = {"编译结果": "成功", "构建产物": "/tmp/build-x"}
BAD_COMPILE = {"编译结果": "失败", "错误输出": "error: 'foo' was not declared"}
OK_FLASH = {"烧录结果": "成功", "端口": "/dev/cu.fake"}
CONN_FAIL = {"烧录结果": "失败",
             "错误输出": "A fatal error occurred: Device not configured"}
BUDGET_FAIL = {"拒绝原因": "已达烧录预算上限", "该怎么办": "停下问用户"}


# ══════════════════════════════════════════ n_lookup_docs（原本零覆盖）

print("n_lookup_docs —— 整个节点此前一次都没被执行过")

DOC_HIT = {"命中数": 3, "摘要": "RTC_CNTL_BROWN_OUT_REG 的 bit0 是使能位"}

with sealed(docs=DOC_HIT) as f:
    out = f.run_node(graph.n_lookup_docs,
                     {"action_note": "RTC_CNTL 寄存器", "fix_hint": "H", "fix_round": 2})
    check("L1 query 用 action_note", f.docs_calls[-1]["q"], "RTC_CNTL 寄存器")
    check("L6 context 用 fix_hint", f.docs_calls[-1]["context"], "H")
    check("L3 键集", set(out), {"doc_answer", "rounds"})
    check("L3 摘要进 doc_answer", out["doc_answer"], DOC_HIT["摘要"])
    check("L3 记录带 round", out["rounds"][0]["round"], 2)
    check("L3 记录键集", set(out["rounds"][0]), {"round", "查文档"})

with sealed(docs=DOC_HIT) as f:
    f.run_node(graph.n_lookup_docs, {"reason": "期望关键字缺失"})
    check("L2 没有 action_note 时回落到 reason",
          f.docs_calls[-1]["q"], "期望关键字缺失")

# ★ 零命中和索引不可用都不该让闭环停下 —— 查不到东西是常态，不是故障
with sealed(docs={"命中数": 0, "摘要": "（没有命中相关内容）"}) as f:
    out = f.run_node(graph.n_lookup_docs, {"reason": "x"})
    check("L4 零命中仍返回 doc_answer", "doc_answer" in out, True)
    check("L4 不写 verdict（不升级问人）", "verdict" in out, False)

with sealed(docs={"命中数": 0, "摘要": "（文档索引不可用：缺 chunks.json）"}) as f:
    out = f.run_node(graph.n_lookup_docs, {"reason": "x"})
    check("L5 索引不可用也照常返回", "不可用" in out["doc_answer"], True)

check("L-edge after_lookup 恒去修复", graph.after_lookup({}), "修复")
# 钉死当前行为：查完文档一定去修复，即使中途有 infra_error。
# 这条是否正确值得讨论，但先让它显式化 —— 免得改了没人发现。
check("L-edge 有 infra_error 时也去修复（当前行为）",
      graph.after_lookup({"infra_error": "x"}), "修复")


# ══════════════════════════════════════════ n_flash（129-140 行原本零断言）

print("\nn_flash —— 烧录失败补写 rounds 这段此前无任何断言")

with sealed(mcp=FakeMCP(flash=[OK_FLASH])) as f:
    out = f.run_node(graph.n_flash, {"fix_round": 0})
    check("F1 成功时键集", set(out),
          {"flash_result", "verdict", "reason", "fix_hint", "human_todo"})
    check("F1 成功时不写 rounds", "rounds" in out, False)
    check("F1 成功时不写 flash_fail", "flash_fail" in out, False)
    check("F1 首次烧录不戳板子", len(f.nudge_calls), 0)

with sealed(mcp=FakeMCP(flash=[CONN_FAIL])) as f:
    out = f.run_node(graph.n_flash,
                     {"fix_round": 1, "compile_result": OK_COMPILE})
    check("F2 失败时 flash_fail=1", out["flash_fail"], 1)
    check("F2 失败时补写了 rounds", len(out["rounds"]), 1)
    r = out["rounds"][0]
    check("F2 记录键集", set(r),
          {"round", "compile", "flash", "flash_fail", "verdict", "reason", "checks"})
    # ★ 这条是 c04/r06 事故的根因：原来烧录一失败就跳过读串口，
    #   这一轮在评测数据里直接消失，rounds 里全是 None
    check("F2 记录里的 compile 来自 state，不是 None", r["compile"], "成功")
    check("F2 记录的 round 是当前轮", r["round"], 1)
    check("F2 路由去诊断", graph.after_flash({**out}), "诊断")

# ★ 重试时才该戳板子。这条契约只有数调用次数才验得了
with sealed(mcp=FakeMCP(flash=[OK_FLASH])) as f:
    f.run_node(graph.n_flash, {"fix_round": 0, "flash_fail": 1})
    check("F3 重试时 nudge 恰好调一次", len(f.nudge_calls), 1)
    check("F3 nudge 带 quiet=False（要打日志给人看）",
          f.nudge_calls[0]["kwargs"].get("quiet"), False)

with sealed(mcp=FakeMCP(flash=[BUDGET_FAIL])) as f:
    out = f.run_node(graph.n_flash, {"fix_round": 0})
    check("F4 被拒绝 → ask_human", out["verdict"], "ask_human")
    check("F4 被拒绝也落一条记录", len(out.get("rounds", [])), 1)
    check("F4 路由去问人", graph.after_flash({**out}), "问人")

with sealed(mcp=FakeMCP(flash=[OK_FLASH])) as f:
    out = f.run_node(graph.n_flash, {"fix_round": 2})
    # ★ reason 的 minLength=10 是 embedded-mcp 的 schema 契约
    reason = f.mcp.args("flash")[-1]["reason"]
    check("F5 reason 满足 schema 的 minLength=10", len(reason) >= 10, True)
    check("F5 reason 带轮次", "第 3 轮" in reason, True)

with sealed(mcp=FakeMCP(flash=[CONN_FAIL])) as f:
    out = f.run_node(graph.n_flash, {})          # 没有 compile_result
    check("F6 无 compile_result 不抛，记 None",
          out["rounds"][0]["compile"], None)


# ══════════════════════════════════════════ n_probe

print("\nn_probe —— 默认兜底 / 端口优先级 / bin 解析，此前零覆盖")

with sealed(forensics={"board_identity": {"结论": "在跑"}}) as f:
    out = f.run_node(graph.n_probe, {})
    check("P3 空申请默认查 board_identity",
          f.forensics.calls[-1]["names"], ["board_identity"])
    check("P3 只查免费项不标记离线", out["board_offline"], False)
    check("P3 路由回诊断", graph.after_probe(out), "诊断")

with sealed(forensics={}) as f:
    f.run_node(graph.n_probe,
               {"forensics_request": ["otadata"],
                "serial_result": {"端口": "/dev/serial"},
                "flash_result": {"端口": "/dev/flash"}})
    check("P4 端口优先取 serial_result", f.forensics.calls[-1]["port"], "/dev/serial")

with sealed(forensics={}) as f:
    f.run_node(graph.n_probe,
               {"forensics_request": ["otadata"],
                "flash_result": {"端口": "/dev/flash"}})
    check("P4 没有 serial_result 时回落 flash_result",
          f.forensics.calls[-1]["port"], "/dev/flash")

import tempfile, os                               # noqa: E402
_bd = tempfile.mkdtemp()
open(os.path.join(_bd, "x.ino.bin"), "w").close()
with sealed(forensics={}) as f:
    f.run_node(graph.n_probe,
               {"forensics_request": ["otadata"], "compile_result": {"构建产物": _bd}})
    check("P5 从构建产物目录里找到 .ino.bin",
          os.path.basename(f.forensics.calls[-1]["build_bin"] or ""), "x.ino.bin")
with sealed(forensics={}) as f:
    f.run_node(graph.n_probe,
               {"forensics_request": ["otadata"],
                "compile_result": {"构建产物": tempfile.mkdtemp()}})
    check("P5 目录里没有 bin → None", f.forensics.calls[-1]["build_bin"], None)
with sealed(forensics={}) as f:
    f.run_node(graph.n_probe, {"forensics_request": ["otadata"]})
    check("P5 没有构建产物 → None", f.forensics.calls[-1]["build_bin"], None)

with sealed(forensics={"otadata": {"结论": "新"}}) as f:
    out = f.run_node(graph.n_probe,
                     {"forensics_request": ["otadata"],
                      "forensics_result": {"旧的": {"结论": "old"}}})
    check("P6 旧证据不丢", "旧的" in out["forensics_result"], True)
    check("P6 新证据并入", out["forensics_result"]["otadata"]["结论"], "新")
    check("P6 破坏性项标记离线", out["board_offline"], True)
    check("P6 路由先去重烧恢复", graph.after_probe(out), "烧录")
    # ★ 申请消费后必须清空，否则「等人」节点会再执行一遍
    check("P6 申请已清空", out["forensics_request"], [])


# ══════════════════════════════════════════ n_wait_human

print("\nn_wait_human —— 取证只做一次 / 破坏性文案 / 交互三态")

TODO = {"动作": "按一下 RESET", "为什么": "停在下载模式", "做完之后": "读串口"}

with sealed(forensics={"board_identity": {"结论": "x"}}) as f:
    out = f.run_node(graph.n_wait_human,
                     {"human_todo": TODO, "human_retry": 0,
                      "forensics_result": {"已经查过": {}}})
    # ★ graph.py 的 `and not s.get("forensics_result")` 此前零覆盖
    check("W4 已有取证结果时不再重复取证", len(f.forensics.calls), 0)

with sealed(forensics={"otadata": {"结论": "x"}}) as f:
    out = f.run_node(graph.n_wait_human,
                     {"human_todo": dict(TODO), "human_retry": 0,
                      "forensics_request": ["otadata"]})
    check("W5 board_identity 被强制置顶",
          f.forensics.calls[-1]["names"], ["board_identity", "otadata"])
    # ★ 破坏性取证做完板子已不在运行态，待办必须说这件事，
    #   否则人按了 RESET 还纳闷「刚才不是好好的吗」

# ★ 上一版这条我写成了 `... or True` —— 永真，等于没验。
#   追加发生在 n_wait_human 的局部 todo 上，不进返回值，
#   唯一能观察到它的地方是传给 _ask_human 的那个 dict。
with sealed(forensics={"otadata": {"结论": "x"}},
            interactive=True, ask_human=lambda todo: False) as f:
    f.run_node(graph.n_wait_human,
               {"human_todo": dict(TODO), "human_retry": 0,
                "forensics_request": ["otadata"]})
    check("W6 破坏性取证后，待办里追加了 RESET 提示",
          "必须按 RESET" in f.ask_seen[-1]["动作"], True)

with sealed(forensics={"board_identity": {"结论": "x"}},
            interactive=True, ask_human=lambda todo: False) as f:
    f.run_node(graph.n_wait_human,
               {"human_todo": dict(TODO), "human_retry": 0,
                "forensics_request": ["board_identity"]})
    check("W6 只查免费项时【不】追加（免费项不破坏运行态）",
          "必须按 RESET" in f.ask_seen[-1]["动作"], False)

with sealed(forensics={}, interactive=True, ask_human=lambda todo: True) as f:
    out = f.run_node(graph.n_wait_human, {"human_todo": TODO, "human_retry": 1})
    check("W7 人做完 → 重试计数 +1", out["human_retry"], 2)
    # ★ 恢复入口是【读串口】不是【编译】：这类待办不改代码也不改 flash 内容，
    #   重烧一次纯属浪费，还白吃一次烧录预算
    check("W7 恢复入口是读串口", out["human_resume"], "读串口")
    check("W7 路由回读串口", graph.after_wait_human(out), "读串口")

with sealed(forensics={}, interactive=True, ask_human=lambda todo: False) as f:
    out = f.run_node(graph.n_wait_human, {"human_todo": TODO, "human_retry": 0})
    check("W8 人放弃 → 不给恢复路径", "human_resume" in out, False)
    check("W8 但取证结果仍返回", "forensics_result" in out, True)

with sealed(forensics={}, max_human_retry=2) as f:
    out = f.run_node(graph.n_wait_human, {"human_todo": TODO, "human_retry": 2})
    check("W2 重试到上限不再等", "human_resume" in out, False)

with sealed(forensics={}) as f:
    out = f.run_node(graph.n_wait_human,
                     {"human_todo": {"动作": "换块板子", "做完之后": ""},
                      "human_retry": 0})
    check("W3 待办无恢复路径 → 直接收摊", "human_resume" in out, False)


# ══════════════════════════════════════════ n_done

print("\nn_done —— infra 分支 / 取证只有错误字段 / 分支优先级")

with sealed() as f:
    out = f.run_node(graph.n_done, {"verdict": "pass", "reason": "四条判据全过"})
    check("N1 PASS", out["outcome"], "PASS")

with sealed() as f:
    out = f.run_node(graph.n_done,
                     {"verdict": "ask_human", "reason": "x",
                      "infra_error": "OAuth 过期"})
    check("N3 infra → INFRA_ERROR", out["outcome"], "INFRA_ERROR")
    check("N3 消息点明不是 agent 的问题",
          "非 agent 问题" in out["final_message"], True)

with sealed() as f:
    out = f.run_node(graph.n_done,
                     {"verdict": "ask_human", "reason": "x",
                      "forensics_result": {"verify_image": {"错误": "找不到 esptool"}}})
    # ★ graph.py 的 `or (v or {}).get("错误")` 此前零覆盖
    check("N6 取证只有错误字段也要进报告",
          "找不到 esptool" in out["final_message"], True)

with sealed() as f:
    out = f.run_node(graph.n_done, {})
    check("N7 verdict 缺失不抛，走问人分支", out["outcome"], "ASK_HUMAN")

with sealed() as f:
    out = f.run_node(graph.n_done,
                     {"verdict": "ask_human", "infra_error": "x",
                      "human_todo": {"动作": "按 RESET"}})
    check("N8 infra 优先于 ask_human（分支顺序）", out["outcome"], "INFRA_ERROR")


fakes.done()
