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
    # 2026-10-06 加了 ReAct 回边：查文档要吐出【检索质量】，
    # 否则 after_lookup 没有依据判断「要不要回诊断换个说法再查」。
    check("L3 键集", set(out), {"doc_answer", "rounds", "doc_lookups", "doc_tried"})
    check("L3 记了查了第几次", out["doc_lookups"], 1)
    check("L3 记了查过什么 query", out["doc_tried"][0]["query"], "RTC_CNTL 寄存器")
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

check("L-edge 查完文档去修复", graph.after_lookup({}), "修复")
# ★ 2026-09-21 改掉了：原先 infra_error 时也去修复，和 after_fix 不一致。
#   今天这条分支【不可达】—— docs_rag.lookup 把异常全吞成摘要、从不置
#   infra_error。留着是因为「不可达」靠的是另一个文件的实现细节，
#   哪天检索换成要鉴权的远端 embedder，鉴权一过期就会白烧一轮修复。
check("L-edge infra_error 时去问人（和 after_fix 一致）",
      graph.after_lookup({"infra_error": "x"}), "问人")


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
    # ★ 拒绝【不】算进 flash_fail。judge_flash 把「拒绝」和「连接类瞬态失败」
    #   分开是有代价才做成的（c04/r06 那次），这里一刀切加计数等于又抹平了。
    check("F4 被拒绝不吃掉重试额度", "flash_fail" in out, False)
    check("F4 记录里的 flash_fail 也不虚增", out["rounds"][0]["flash_fail"], 0)

# ★ 上一条的后果在【下一次】烧录才显形：flash_fail 非零会让 n_flash 调 nudge
#   物理复位板子。为「预算耗尽」去复位，既没用又会打断正在跑的应用。
with sealed(mcp=FakeMCP(flash=[BUDGET_FAIL, OK_FLASH])) as f:
    out = f.run_node(graph.n_flash, {"fix_round": 0})
    f.run_node(graph.n_flash, {"fix_round": 0, **{k: v for k, v in out.items()
                                                  if k == "flash_fail"}})
    check("F4 被拒绝后下一次烧录不戳板子", len(f.nudge_calls), 0)

# 对照：连接类失败后的下一次烧录【应该】戳
with sealed(mcp=FakeMCP(flash=[CONN_FAIL, OK_FLASH])) as f:
    out = f.run_node(graph.n_flash, {"fix_round": 0})
    f.run_node(graph.n_flash, {"fix_round": 0, "flash_fail": out["flash_fail"]})
    check("F4 对照组：连接类失败后下一次会戳板子", len(f.nudge_calls), 1)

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


# ══════════════════════════════════════════ n_status / n_compile

print("\nn_status")

with sealed(mcp=FakeMCP(status=[{"烧录预算": "0/5", "串口占用": "空闲",
                                 "检测到的板子": "x 239A:8113"}])) as f:
    out = f.run_node(graph.n_status, {})
    check("ST1 键集", set(out), {"status"})
    check("ST1 原样透传", out["status"]["烧录预算"], "0/5")

# ★ 钉死「MCP 掉线时异常向上抛」这个行为。
#   它不该被吞成某个 outcome —— 基础设施坏了和被测对象坏了必须分开。
with sealed(mcp=FakeMCP(status=[ConnectionError("server gone")])) as f:
    try:
        f.run_node(graph.n_status, {})
        check("ST3 MCP 掉线时异常向上抛", "没抛", "抛了")
    except ConnectionError:
        check("ST3 MCP 掉线时异常向上抛", "抛了", "抛了")


print("\nn_compile")

with sealed(mcp=FakeMCP(compile=[OK_COMPILE])) as f:
    out = f.run_node(graph.n_compile, {"fix_round": 0})
    check("C1 键集", set(out),
          {"compile_result", "verdict", "reason", "fix_hint", "human_todo"})
    check("C1 成功 → auto_fix", out["verdict"], "auto_fix")
    check("C1 路由去烧录", graph.after_compile({**out, "fix_round": 0}), "烧录")
    check("C4 构建产物原样透传（下游 n_probe / backtrace 要用）",
          out["compile_result"]["构建产物"], "/tmp/build-x")

with sealed(mcp=FakeMCP(compile=[BAD_COMPILE])) as f:
    out = f.run_node(graph.n_compile, {"fix_round": 0})
    check("C2 失败时 fix_hint 带编译器原文",
          "was not declared" in out["fix_hint"], True)
    check("C2 路由去诊断", graph.after_compile({**out, "fix_round": 0}), "诊断")
    check("C2 到轮次上限时改去问人",
          graph.after_compile({**out, "fix_round": judge.MAX_FIX_ROUNDS}), "问人")


# ══════════════════════════════════════════ n_read_serial

print("\nn_read_serial —— 判据分层 / review 边界 / 参数透传")

GOOD = "BOOT_OK\n" + "\n".join(["STATS n=8 avg=30.60 min=29.80 max=32.40"] * 6)
OK_SERIAL = {"行数": 7, "输出": GOOD, "客观统计": {}}

with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}])) as f:
    out = f.run_node(graph.n_read_serial, {"fix_round": 0})
    check("R1 PASS", out["verdict"], "pass")
    check("R1 键集", set(out),
          {"serial_result", "verdict", "reason", "fix_hint",
           "verdict_details", "rounds", "human_todo", "review"})
    r = out["rounds"][0]
    check("R1 记录键集", set(r),
          {"round", "compile", "flash", "serial_lines", "serial",
           "serial_truncated", "verdict", "reason", "checks", "review"})
    # ★ 原始串口必须留档 —— 判错了要能复查，而重跑一次要重新烧录
    check("R1 原始串口留档了", r["serial"], GOOD)
    check("R1 没被截断", r["serial_truncated"], False)

BIG = "x" * 250_000
with sealed(mcp=FakeMCP(serial=[{"行数": 1, "输出": BIG, "客观统计": {}}],
                        status=[{}])) as f:
    out = f.run_node(graph.n_read_serial, {})
    r = out["rounds"][0]
    check("R2 超长只留 200KB", len(r["serial"]), 200_000)
    check("R2 标注了截断", r["serial_truncated"], True)

# ★ 串口空时回头再查一次 status —— 开头那次是烧录【之前】的，
#   回答不了「应用跑起来没有」
with sealed(mcp=FakeMCP(serial=[{"行数": 0, "输出": "", "客观统计": {}}],
                        status=[{"检测到的板子": "/dev/x | Adafruit | 239A:8113"}])) as f:
    out = f.run_node(graph.n_read_serial, {})
    check("R3 串口空时回查 status", f.mcp.calls.count("status"), 1)
    check("R3 板子已换应用 VID → 当代码问题修", out["verdict"], "auto_fix")

with sealed(mcp=FakeMCP(serial=[{"行数": 0, "输出": "", "客观统计": {}}],
                        status=[{"检测到的板子":
                                 "/dev/x | Espressif | USB JTAG_serial | 303A:1001"}])) as f:
    out = f.run_node(graph.n_read_serial, {})
    check("R3 板子仍 ROM VID → 问人而不是改代码", out["verdict"], "ask_human")
    check("R3 待办是具体动作", "RESET" in out["human_todo"]["动作"], True)

with sealed(mcp=FakeMCP(serial=[{"行数": 0, "输出": "", "客观统计": {}}],
                        status=[RuntimeError("status 挂了")])) as f:
    out = f.run_node(graph.n_read_serial, {})
    check("R4 回查 status 失败不影响判定", out["verdict"], "auto_fix")

# ★ serial_duration 透传。这个键此前【全仓库没人写】，
#   「再采数据可以调长采集时间」从来没接通过
with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}])) as f:
    f.run_node(graph.n_read_serial, {"serial_duration": 30})
    check("R5 采集时长透传给 MCP", f.mcp.args("read_serial")[-1]["duration"], 30)
with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}])) as f:
    f.run_node(graph.n_read_serial, {})
    check("R5 没设时用默认 10s", f.mcp.args("read_serial")[-1]["duration"], 10)

with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}]),
            find_elf=lambda *a, **k: (_ for _ in ()).throw(OSError("no elf"))) as f:
    out = f.run_node(graph.n_read_serial, {"compile_result": OK_COMPILE})
    check("R6 elf 解析失败被吞掉，不影响判定", out["verdict"], "pass")

# review 的四条边界
with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}]), review_enabled=False) as f:
    out = f.run_node(graph.n_read_serial, {})
    check("R8 review 关闭时不调", out["review"], {})
    check("R8 记录里 review 为 None", out["rounds"][0]["review"], None)

with sealed(mcp=FakeMCP(serial=[OK_SERIAL], status=[{}]),
            review_enabled=True, review={"同意": False, "问题": ["有个告警很可疑"]}) as f:
    out = f.run_node(graph.n_read_serial, {})
    # ★ 复审【不改判定】—— 评测那 30 条用例的修复率必须可复现
    check("R10 复审不同意也不改 verdict", out["verdict"], "pass")
    check("R10 异议进 state", out["review"]["同意"], False)
    check("R10 异议进记录", out["rounds"][0]["review"]["问题"], ["有个告警很可疑"])

BAD = {"行数": 2, "输出": "noise\nnoise", "客观统计": {}}
with sealed(mcp=FakeMCP(serial=[BAD], status=[{}]),
            review_enabled=True, review={"同意": True}) as f:
    out = f.run_node(graph.n_read_serial, {})
    check("R11 非 PASS 时不做复审（省一次模型调用）", out["review"], {})

with sealed(mcp=FakeMCP(serial=[{"拒绝原因": "端口被占用"}], status=[{}])) as f:
    out = f.run_node(graph.n_read_serial, {})
    check("R13 读串口被拒 → 问人", out["verdict"], "ask_human")
    check("R13 待办指向占用串口的程序",
          "占着串口" in out["human_todo"]["动作"], True)

# ★ R14：reenumerates_after_flash 此前【三个档案都没有这个属性】，
#   getattr(..., True) 永远返回默认值，那道保险根本没接上
import target as _tgt                              # noqa: E402
check("R14 档案上真的有 reenumerates_after_flash",
      all(hasattr(t, "reenumerates_after_flash") for t in _tgt.TARGETS.values()),
      True)


# ══════════════════════════════════════════ n_diagnose

print("\nn_diagnose")

with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("改代码", "因为 X")]) as f:
    out = f.run_node(graph.n_diagnose, {"fix_round": 1, "decisions": []})
    check("D1 键集", set(out), {"action", "action_why", "action_note", "decisions"})
    check("D1 决策记录键集", set(out["decisions"][0]),
          {"round", "action", "why", "reason_seen", "question", "forensics"})

with sealed(mcp=FakeMCP(),
            decisions=[diagnose.Decision("查板子", "x",
                                         forensics=["otadata", "otadata", "verify_image"])]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    check("D2 取证申请去重且保序",
          out["forensics_request"], ["otadata", "verify_image"])

with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("改代码", "x")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    # ★ 不申请时不能写这个键 —— 写了会把上一轮没消费完的申请清空
    check("D3 不申请时不写 forensics_request", "forensics_request" in out, False)

with sealed(mcp=FakeMCP(),
            decisions=[diagnose.Decision("升级给人", "x", infra_error="OAuth 过期")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    check("D4 infra → ask_human", out["verdict"], "ask_human")
    check("D4 reason 点明是基础设施", out["reason"].startswith("基础设施失败"), True)

# ★ D5：details 是否真的传到了模型手里（verdict_details 那个 bug 的单节点定位器）
with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("改代码", "x")]) as f:
    f.run_node(graph.n_diagnose,
               {"decisions": [], "verdict_details": {"①非空": True}})
    check("D5 details 传给了 decide",
          f.model.decide_kwargs[-1]["details"], {"①非空": True})

with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("改代码", "x")],
            max_rounds=7) as f:
    f.run_node(graph.n_diagnose, {"decisions": []})
    check("D7 上限来自 judge 而不是硬编码",
          f.model.decide_kwargs[-1]["max_rounds"], 7)

# ★ 「再采数据」要真的把采集时长调长 —— 模型选它的理由通常正是「输出可能被截断」
with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("再采数据", "输出可能被截断")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    check("D9 选再采数据时把时长翻倍", out["serial_duration"], 20)
with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("再采数据", "x")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": [], "serial_duration": 40})
    check("D9 翻倍有上限 60s", out["serial_duration"], 60)
with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("改代码", "x")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    check("D9 其它动作不动时长", "serial_duration" in out, False)


# ══════════════════════════════════════════ 「问人」这条闭环（2026-09-21）

print("\n「问人」—— 模型自己提问 → 人回答 → 答案回到模型手里")

# 这一节验的是【整条回路通不通】，不是某个字段在不在。
# 「问人」最容易写成一个死胡同：问出去了，人答了，下一轮模型看不见答案，
# 于是再问一遍 —— 表面上每个字段都对，功能是坏的。

Q = "这块板的电池分压是 200k/100k 吗？我要拿它换算 ADC 读数"

with sealed(mcp=FakeMCP(),
            decisions=[diagnose.Decision("问人", "缺一个只有人知道的硬件参数",
                                         question=Q)]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    # ★ 2026-10-18：after_diagnose 返回边映射的键 "问人"，build() 再把它映射到「等人」节点。
    # 原断言期望 "等人"（节点名），把 KeyError 那个 bug 钉成了契约。
    check("Q1 路由标签是「问人」（边映射的键）", graph.after_diagnose(out), "问人")
    check("Q1 该标签在诊断的边映射里落到「等人」节点",
          graph.build().builder.branches["诊断"]["after_diagnose"].ends.get(
              graph.after_diagnose(out)), "等人")
    check("Q1 判定是 ask_human", out["verdict"], "ask_human")
    # ★ 关键：待办里的「动作」必须是【模型写的问题】原文。
    #   六处 human_todo 全是判定层写的，模型选了动作却说不出自己要问什么 ——
    #   这条就是那个缺口补上没有的判据。
    check("Q1 待办动作 = 模型的问题原文", out["human_todo"]["动作"], Q)
    check("Q1 标成提问形态", out["human_todo"]["是提问"], True)
    check("Q1 问题进了决策记录（评测要量它）", out["decisions"][0]["question"], Q)

# 模型选了「问人」却没写问题 —— 不能崩，也不能假装有问题
with sealed(mcp=FakeMCP(),
            decisions=[diagnose.Decision("问人", "说不清", question="")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    check("Q2 没写问题时退回到 why", out["human_todo"]["动作"], "说不清")
with sealed(mcp=FakeMCP(),
            decisions=[diagnose.Decision("问人", "", question="")]) as f:
    out = f.run_node(graph.n_diagnose, {"decisions": []})
    check("Q2 连 why 都没有也不崩", "没写具体问题" in out["human_todo"]["动作"], True)

TODO_Q = {"动作": Q, "为什么": "缺硬件参数", "做完之后": "读串口", "是提问": True}

# 人回答了 → 答案必须【累积】进状态
with sealed(forensics={}, interactive=True,
            ask_question=lambda todo: "是 200k/100k") as f:
    out = f.run_node(graph.n_wait_human, {"human_todo": dict(TODO_Q), "human_retry": 0})
    check("Q3 走的是提问分支（拿到的是内容不是 bool）",
          out["human_answers"], [{"问": Q, "答": "是 200k/100k"}])
    check("Q3 给了恢复路径", out["human_resume"], "读串口")
    check("Q3 提问也算一次人工介入", out["human_retry"], 1)

# 人也不知道 → 不能把空串当成一个答案喂回去（那是编造事实）
with sealed(forensics={}, interactive=True, ask_question=lambda todo: "") as f:
    out = f.run_node(graph.n_wait_human, {"human_todo": dict(TODO_Q), "human_retry": 0})
    check("Q4 人答不上来 → 不写答案", "human_answers" in out, False)
    check("Q4 也不给恢复路径", "human_resume" in out, False)

# 非交互（评测批跑）：不等待，但也不能悄悄编一个答案
with sealed(forensics={}, interactive=False) as f:
    out = f.run_node(graph.n_wait_human, {"human_todo": dict(TODO_Q), "human_retry": 0})
    check("Q5 非交互不等待", "human_resume" in out, False)
    check("Q5 非交互不产生答案", "human_answers" in out, False)

# ★ Q6：回路的另一半 —— 答案必须真的走到模型眼前。
#   上面几条全绿而这条红，就正是「死胡同」那个形态。
with sealed(mcp=FakeMCP(), decisions=[diagnose.Decision("改代码", "有参数了")]) as f:
    f.run_node(graph.n_diagnose,
               {"decisions": [], "human_answers": [{"问": Q, "答": "是 200k/100k"}]})
    check("Q6 回答传给了 decide",
          f.model.decide_kwargs[-1]["answers"], [{"问": Q, "答": "是 200k/100k"}])

# ★ Q7：上面那条只验到【接缝】—— 节点把 answers 交给了 decide。
#   变异测试当场证明它不够：把 decide 里渲染那一行删掉，Q6 照样绿。
#   真正要保证的是【答案出现在模型看到的文本里】，所以断言下沉到拼装本身。
_hb = diagnose.history_block([], [], [{"问": Q, "答": "是 200k/100k"}])
check("Q7 回答出现在喂给模型的文本里", "是 200k/100k" in _hb, True)
check("Q7 问题也带上（不然答案没有上下文）", Q in _hb, True)
check("Q7 没有回答时不凭空加块", diagnose.history_block([], [], []), "")
# 人没答上来时写的是空答案 —— 不能渲染成「人说：（空）」当事实喂回去
check("Q7 空答案不进文本", diagnose.history_block([], [], [{"问": Q, "答": ""}]), "")

with sealed(mcp=FakeMCP(),
            fixes=[{"edits": [], "说明": "（桩）", "基础设施失败": ""}]) as f:
    f.run_node(graph.n_fix,
               {"fix_hint": "x", "fix_round": 0,
                "human_answers": [{"问": Q, "答": "是 200k/100k"}]})
    check("Q6 回答也进了修复节点的记忆",
          "是 200k/100k" in f.model.fix_kwargs[-1]["memory_block"], True)


# ══════════════════════════════════════════ n_fix

print("\nn_fix")

FIX_OK = {"edits": [{"file": "x.ino", "old": "a", "new": "b"}],
          "说明": "（桩）", "基础设施失败": ""}

with sealed(mcp=FakeMCP(), fixes=[FIX_OK]) as f:
    out = f.run_node(graph.n_fix, {"fix_round": 1, "fix_hint": "H"})
    check("X1 键集", set(out), {"fix_round", "rounds"})
    check("X1 轮次 +1", out["fix_round"], 2)
    check("X1 记录的 round 是【改之前】的轮号", out["rounds"][0]["round"], 1)

with sealed(mcp=FakeMCP(), fixes=[FIX_OK]) as f:
    f.run_node(graph.n_fix, {"fix_hint": "H", "doc_answer": "摘要正文",
                             "action_note": "补充说明"})
    hint = f.model.fix_kwargs[-1]["hint"]
    check("X2 doc_answer 拼进 hint", "摘要正文" in hint, True)
    check("X3 action_note 拼进 hint", "补充说明" in hint, True)

# ★ fixer 原先只收到一个 hint 字符串，是整个闭环里记忆最少的节点，
#   而它偏偏是唯一会改源码的那个
with sealed(mcp=FakeMCP(), fixes=[FIX_OK]) as f:
    f.run_node(graph.n_fix, {
        "fix_round": 1, "fix_hint": "H",
        "rounds": [{"round": 0, "fix": {"edits": [
            {"file": "/x/a.ino", "old": "old_code", "new": "new_code"}]}}],
        "decisions": [{"round": 0, "action": "改代码", "why": "试试"}]})
    mb = f.model.fix_kwargs[-1]["memory_block"]
    check("X4 工作记忆非空", bool(mb), True)
    check("X4 记忆里有上轮实际改动", "new_code" in mb, True)

with sealed(mcp=FakeMCP(), fixes=[{"edits": [], "说明": "", "基础设施失败": ""}]) as f:
    out = f.run_node(graph.n_fix, {"fix_round": 0})
    check("X5 0 处改动也记一条", out["rounds"][0]["fix"]["edits"], [])
    check("X5 轮次照样 +1", out["fix_round"], 1)

with sealed(mcp=FakeMCP(),
            fixes=[{"edits": [], "说明": "", "基础设施失败": "配额耗尽"}]) as f:
    out = f.run_node(graph.n_fix, {"fix_round": 0})
    check("X6 infra → ask_human", out["verdict"], "ask_human")
    check("X6 路由去问人", graph.after_fix(out), "问人")


fakes.done()
