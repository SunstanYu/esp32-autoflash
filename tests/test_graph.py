"""状态机结构测试 —— 验证节点、边、路由，不碰硬件也不调模型。

重点是那句「失败有多条出路」不能退化回单一路径。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import diagnose
import graph
import docs_rag as _dr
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
check("十一个节点（含「等人」「取证」）", nodes,
      {"状态", "编译", "烧录", "读串口", "诊断", "查文档", "再采数据", "修复",
       "结束", "等人", "取证"})

print("② 诊断的七个出口都能正确派发（agent 自主性的落点；值是边映射的键）")
for action, node in [("改代码", "修复"), ("再采数据", "再采数据"), ("查文档", "查文档"),
                     ("重烧一次", "烧录"), ("查板子", "取证"),
                     ("问人", "问人"), ("升级给人", "问人")]:
    # ★ 2026-10-18：期望值是【边映射的键】（标签），不是节点名。原来这里写的是
    # ("问人", "等人") —— 把 5c8227b 的 bug 当成契约钉住了：路由函数返回 "等人"，
    # 而诊断的边映射里只有 "问人"，模型在预算内选问人时 LangGraph 抛 KeyError。
    # 标签 → 节点的那一跳由 test_route_contract.py 对着 build() 的边映射验。
    check(f"{action} → {node}", graph.after_diagnose({"action": action}), node)
check("未知动作兜底到修复", graph.after_diagnose({"action": "瞎编的"}), "修复")

# ★ 「档案换了这里没跟着换」是这个项目最常犯的一类错（已记到第 8 例）。
#   加「查板子」时 README 的动作表就没跟着改，一直写着「五个动作」，
#   直到今天加「问人」才发现。文档对不上代码，模型行为变了而人还按旧图理解 ——
#   所以给动作空间加一道最便宜的守卫：每个动作名必须在 README 里出现。
#   第一版我写的是「动作名出现在 README 里」—— 变异测试当场证明它太松：
#   把动作表那行改掉，断言照样绿，因为「问人」同时是个【节点名】，
#   在流程图里也出现。子串命中的是无关的那一处。
#   所以只认动作表的首列。
_readme = (Path(__file__).resolve().parent.parent / "README.md").read_text("utf-8")
_documented = {row.split("|")[1].strip().strip("*")
               for row in _readme.splitlines()
               if row.startswith("|") and row.count("|") >= 3}
check("每个动作在 README 的动作表里都有一行",
      sorted(a for a in diagnose.ACTIONS if a not in _documented), [])

# ★ 同一族：加了测试文件忘了写进 README。
#   README 的清单已经过期过一次（说「共 170 项」，实际 820 条、漏了 6 个文件）。
#   只钉【文件清单】不钉条数 —— 条数每次提交都变，钉它只会制造噪声，
#   而且会让人养成「随手改数字」的习惯，那比不钉更糟。
_tests_dir = Path(__file__).resolve().parent
_actual = sorted(f.name for f in _tests_dir.glob("test_*.py"))
_listed = [n for n in _actual if f"tests/{n}" in _readme]
check("README 的测试清单没漏文件",
      [n for n in _actual if n not in _listed], [])
check("动作菜单就是这七个", set(diagnose.ACTIONS),
      {"改代码", "再采数据", "查文档", "重烧一次", "查板子", "问人", "升级给人"})
# ★ 「问人」和「升级给人」必须是两个动作、且落在两个不同节点。
#   合并成一个 = 模型没法区分「我判完了」和「我判不了」，
#   后者只能伪装成前者 —— 实测见过它把「不知道」包装成「硬件问题」。
#
# ★ 2026-10-18 改写。原断言是「after_diagnose 的返回值不同」，而它之所以成立，
#   恰恰是因为「问人」返回了不在边映射里的 "等人"（5c8227b 的 KeyError bug）。
#   核对 build() 的边映射：两个动作【从来都】落到同一个「等人」节点
#   （"问人" 标签 → 等人）。真正把两者分开的不是节点，是 n_diagnose 写进 State 的待办：
#   问人 → 模型写的问题 + 是提问 + 做完之后=读串口（人答了能回来继续）；
#   升级给人 → 不写提问待办（判完了，收摊）。所以这里验的是那份待办。
_ends = graph.build().builder.branches["诊断"]["after_diagnose"].ends
check("问人 / 升级给人 都落到「等人」节点（事实：同一个节点）",
      (_ends[graph.after_diagnose({"action": "问人"})],
       _ends[graph.after_diagnose({"action": "升级给人"})]), ("等人", "等人"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import sealed as _sealed, FakeMCP as _FakeMCP   # noqa: E402
_td = {}
for _a in ("问人", "升级给人"):
    with _sealed(mcp=_FakeMCP(), decisions=[diagnose.Decision(_a, "桩", question="Q?")]) as _f:
        _td[_a] = (_f.run_node(graph.n_diagnose, {"decisions": []}).get("human_todo") or {})
check("问人 ≠ 升级给人：问人写提问待办（是提问 + 回读串口）",
      (_td["问人"].get("是提问"), _td["问人"].get("做完之后")), (True, "读串口"))
check("问人 ≠ 升级给人：升级给人不写提问待办", _td["升级给人"].get("是提问"), None)
# sealed().run_node 用 asyncio.run，会把当前线程的事件循环关掉并置空；
# 本文件后面用 get_event_loop().run_until_complete，要给它补一个新循环
import asyncio as _aio_fix                          # noqa: E402
_aio_fix.set_event_loop(_aio_fix.new_event_loop())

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

print("⑥ 烧录失败的三岔路（第三轮评测改出来的）")
# 背景：原来 after_flash 只有两岔，烧录一失败就「问人」。结果 c04/r06
# 两个【代码已经改对了】的 case，被重烧那一下的连接失败判成需要人工介入。
OK = {"flash_result": {"烧录结果": "成功"}}
check("烧成功 → 读串口", graph.after_flash(OK), "读串口")

REJECT = {"flash_result": {"拒绝原因": "已达烧录预算上限"},
          "verdict": Verdict.ASK_HUMAN.value}
check("被拒绝（预算/锁）→ 问人，重试没意义", graph.after_flash(REJECT), "问人")

TRANSIENT = {"flash_result": {"烧录结果": "失败", "错误输出": "Device not configured"},
             "verdict": Verdict.AUTO_FIX.value, "flash_fail": 1}
check("连接类失败 → 进诊断，不是直接问人",
      graph.after_flash(TRANSIENT), "诊断")

check("失败次数超过重试上限 → 问人（上限由代码强制，模型绕不过）",
      graph.after_flash({**TRANSIENT, "flash_fail": judge.MAX_FLASH_RETRY + 1}), "问人")

check("「重烧一次」派发回烧录节点",
      graph.after_diagnose({"action": "重烧一次"}), "烧录")

print("⑦ judge_flash 要分得清「被拒绝」和「连上了但失败」")
check("拒绝 → ASK_HUMAN",
      judge.judge_flash({"拒绝原因": "已达烧录预算上限"}).verdict, Verdict.ASK_HUMAN)
jt = judge.judge_flash({"烧录结果": "失败", "错误输出": "A fatal error occurred"})
check("连接类失败 → AUTO_FIX（可重试）", jt.verdict, Verdict.AUTO_FIX)
check("并且给出线索让诊断层能判断", bool(jt.fix_hint), True)
check("线索里点明不一定是代码问题", "不一定是代码问题" in jt.fix_hint, True)
check("烧成功 → AUTO_FIX",
      judge.judge_flash({"烧录结果": "成功"}).verdict, Verdict.AUTO_FIX)

print("⑧ 诊断节点的能力边界：只读，不含任何会改变世界的工具")

# ★ 2026-09-21 重写。原来这几条查的是 `"Edit" in _dg.DIAGNOSE_TOOLS` ——
#   一个【常量列表】。常量一直是对的，而真正决定能力的是 _options()
#   构造出来的那个对象，它当时【根本没设 tools=】，
#   只设了 allowed_tools（自动批准清单，不删工具）+ acceptEdits。
#   合起来 = 诊断节点拿到全套默认工具、且编辑自动获批。
#
#   实测撞上了：跑 avgmeter 靶子时诊断节点自己把源码改了，
#   决策理由里写着「…已改为除以 SCALE」（过去时）。
#   而这 5 条断言全程是绿的。
#
#   所以断言下沉到 options 本身。

import diagnose as _dg                           # noqa: E402
import fixer as _fx                               # noqa: E402
import review as _rv                              # noqa: E402

_MUTATING = ("Edit", "Write", "NotebookEdit", "Bash", "KillShell", "SlashCommand")


def _tools_of(mod):
    """节点【实际】拿得到的工具。None = 没设 tools= = 全套默认工具。"""
    return getattr(mod._options(), "tools", None)


# ① 三个调模型的节点都必须【显式】声明 tools= —— 不声明就是全给
for _n, _m in (("诊断", _dg), ("修复", _fx), ("复审", _rv)):
    check(f"{_n}节点显式声明了能力清单（tools= 不是 None）",
          _tools_of(_m) is not None, True)

# ② 只有修复节点可以有会改变世界的工具
check("诊断节点没有任何会改变世界的工具",
      [t for t in (_tools_of(_dg) or []) if t in _MUTATING], [])
check("复审节点一个工具都没有", _tools_of(_rv), [])
check("修复节点有 Edit（它的职责就是改代码）",
      "Edit" in (_tools_of(_fx) or []), True)
check("修复节点仍然没有 Bash",
      [t for t in (_tools_of(_fx) or []) if t in ("Bash", "KillShell")], [])

# ③ allowed_tools 不能被当成能力边界用 —— 它只是自动批准清单。
#    这条是为了把「两者的区别」钉在测试里，免得下次又有人混用。
check("诊断的 tools 与 allowed_tools 是两个概念但内容一致（无声扩权会红）",
      sorted(_tools_of(_dg) or []),
      sorted(_dg._options().allowed_tools or []))

# ④ 常量本身也顺带守着（它是 tools= 的来源）
check("给了 Read", "Read" in _dg.DIAGNOSE_TOOLS, True)
check("给了 Grep", "Grep" in _dg.DIAGNOSE_TOOLS, True)
check("没给会改变世界的工具",
      [t for t in _dg.DIAGNOSE_TOOLS if t in _MUTATING], [])
check("没给任何 MCP 工具",
      any("mcp" in t.lower() for t in _dg.DIAGNOSE_TOOLS), False)

d = diagnose._parse("Failed to authenticate: OAuth session expired")
check("诊断层不把鉴权错误当决策", d.action, "升级给人")
check("并标记为基础设施失败", bool(d.infra_error), True)
d2 = diagnose._parse("完全无关的输出")
check("普通不可解析仍兜底到改代码（不误伤）", d2.action, "改代码")
check("普通不可解析不标记基础设施失败", d2.infra_error, "")

check("有 infra_error 时修复完不再回编译",
      graph.after_fix({"infra_error": "OAuth..."}), "问人")
check("正常修复完回编译", graph.after_fix({}), "编译")

print("⑩ 基础设施失败的结构化判据（黑名单漏网时的兜底之上）")
# 2026-09-18 实测：model 名写错时 SDK 回的文本是
#   "There's an issue with the selected model (claude-does-not-exist-9)..."
# 这句话【一个特征串都不匹配】——纯黑名单会整个漏过去。
# 而 ResultMessage 给了确定性信号：terminal_reason='api_error', api_error_status=404。
from dataclasses import dataclass as _dc
@_dc
class _FakeRM:
    subtype: str = "success"
    is_error: bool = False
    api_error_status: int | None = None
    terminal_reason: str | None = "completed"
    result: str | None = ""
    errors: list | None = None

check("正常结果不误判",
      _fx.infra_error_from_result(_FakeRM()), "")
check("None（没收到 ResultMessage）不误判",
      _fx.infra_error_from_result(None), "")
check("api_error 被识别",
      bool(_fx.infra_error_from_result(
          _FakeRM(is_error=True, api_error_status=404, terminal_reason="api_error",
                  result="There's an issue with the selected model"))), True)
check("鉴权 401 被识别",
      bool(_fx.infra_error_from_result(
          _FakeRM(is_error=True, api_error_status=401, terminal_reason="api_error"))), True)
check("限流 429 被识别",
      bool(_fx.infra_error_from_result(
          _FakeRM(is_error=True, api_error_status=429, terminal_reason="api_error"))), True)
check("is_error 但无 api 状态也算（弱信号）",
      bool(_fx.infra_error_from_result(_FakeRM(is_error=True, errors=["boom"]))), True)
# ★ 黑名单只能兜住【见过的】措辞。下面两条是同一类故障的不同说法，
# 都没进过 INFRA_ERROR_MARKERS —— 纯黑名单必漏，这是它的性质不是它的 bug。
# 所以真正的判据必须是 infra_error_from_result 读的结构化字段。
UNSEEN = [
    "抱歉，服务暂时不可用，请稍后再试。",                      # 中文
    "The upstream provider returned an unexpected response.",  # 没见过的英文措辞
]
for t in UNSEEN:
    check(f"黑名单漏掉 {t[:22]!r}（预期行为）", _fx.detect_infra_error(t), "")
check("★ 但结构化判据能抓住同一次故障",
      bool(_fx.infra_error_from_result(
          _FakeRM(is_error=True, api_error_status=503,
                  terminal_reason="api_error", result=UNSEEN[0]))), True)

print("⑪ ★ 特征串的【误报】才是致命的 —— 这几条必须永远不命中")
# 第③道只在 edits==[] 时才看，而「一个字都没改」恰恰是两种【合法】情况：
# 诊断层选「重烧一次」、修复层判断这不是代码问题。
# 误报 → 合法 case 被当成噪声从分母里剔掉 = 静默销毁有效样本。
# 下面每一条都是修复节点【正常干活时真的会说的话】（含 esptool 原话转述）。
DOMAIN_LEGIT = [
    "The flash step failed: esptool was unable to connect to the board "
    "(Device not configured). Transient USB enumeration issue, not a code problem.",
    "Failed uploading: uploading error: exit status 1",
    "A serial exception error occurred: Could not configure port: (6, 'Device not configured')",
    "could not open port /dev/cu.usbmodem101: No such file or directory",
    "The host handshake timed out after 3000 ms, so BOOT_OK was never flushed.",
    "Max retries exceeded for the flash step; escalating to human.",
    "The USB connection resets every time the firmware panics.",
    "读数恒 0 但 readSample() 调用正常，疑似接线故障，未改动代码。",
]
for t in DOMAIN_LEGIT:
    check(f"不误判 {t[:34]!r}", _fx.detect_infra_error(t), "")

print("⑫ 扩充后的特征串仍能兜住常见措辞")
for t in ["Request timed out", "Overloaded", "connection reset by peer",
          "HTTPSConnectionPool: Max retries exceeded with url: /v1/messages",
          "usage limit reached", "ECONNREFUSED", "503 Service Unavailable"]:
    check(f"兜住 {t!r}", bool(_fx.detect_infra_error(t)), True)
check("模型的正常回复仍不误判",
      _fx.detect_infra_error("我把第 47 行的空指针改掉了，改动 1 处"), "")

print("⑬ 四道识别的决策表（infra_before_probe，纯函数）")
# 抽成纯函数就是为了这一段能离线测：这张表决定一个 case 进不进评测的分母。
OKRM = _FakeRM()
ERRRM = _FakeRM(is_error=True, api_error_status=404, terminal_reason="api_error",
                result="There's an issue with the selected model")

check("改了东西 → 不是基础设施失败",
      _fx.infra_before_probe(OKRM, "改好了", 1), ("", False))
infra, probe = _fx.infra_before_probe(ERRRM, "", 2)
check("★ 改了东西 + 结构化报错 → 仍不算（模型在干活）",
      (bool(infra), probe), (False, False))
infra, probe = _fx.infra_before_probe(ERRRM, "", 0)
check("0 改动 + 结构化报错 → 确定是，不用探针", (bool(infra), probe), (True, False))
infra, probe = _fx.infra_before_probe(OKRM, "Failed to authenticate: token gone", 0)
check("0 改动 + 特征串命中 → 确定是，不用探针", (bool(infra), probe), (True, False))
infra, probe = _fx.infra_before_probe(
    OKRM, "readSample() 调用正常，疑似接线故障，未改动代码。", 0)
check("★ 0 改动 + 前三道都没报 → 需要打探针", (bool(infra), probe), (False, True))
infra, probe = _fx.infra_before_probe(None, "", 0)
check("连 ResultMessage 都没收到 + 0 改动 → 也要打探针",
      (bool(infra), probe), (False, True))
check("探针只在这一种情况下才打（省调用）",
      sum(1 for rm, t, n in [(OKRM, "改好了", 1), (ERRRM, "", 0),
                             (OKRM, "Failed to authenticate", 0),
                             (OKRM, "正常说明", 0)]
          if _fx.infra_before_probe(rm, t, n)[1]), 1)

print()

print("⑭ 「等人」节点：人机交互的终止与恢复")
import asyncio as _aio
import os as _os

_TODO = {"动作": "按一下 RESET", "为什么": "停在下载模式", "做完之后": "读串口"}

# ★ 桩掉取证。board_identity 虽然无副作用，但它会去查真实 USB ——
# 一个「插了板子才过」的单测是坏测试：它在 CI 上必挂，
# 而且挂的原因和被测逻辑毫无关系。
import forensics as _fx_mod
_fx_mod.board_identity = lambda: {"设备": [], "结论": "(桩)"}


def _wait(state):
    return _aio.get_event_loop().run_until_complete(graph.n_wait_human(state))


_os.environ["ESP32_AUTOFLASH_INTERACTIVE"] = "0"
# ★ 评测批跑必须跳过等待 —— 否则 30 条用例会被第一个卡住的堵死
_r = _wait({"human_todo": _TODO, "human_retry": 0})
check("非交互模式不等待（不返回恢复路径）", "human_resume" in _r, False)
check("非交互 → 收摊", graph.after_wait_human({"human_todo": _TODO}), "结束")

# 重试次数用完
_r2 = _wait({"human_todo": _TODO, "human_retry": graph.MAX_HUMAN_RETRY})
check("请人介入超过上限后不再等", "human_resume" in _r2, False)

# 没有可恢复路径（比如「换块板子」）——做完也没法原地续跑
_r3 = _wait({"human_todo": {"动作": "换块板子", "为什么": "芯片烧了", "做完之后": ""},
             "human_retry": 0})
check("无恢复路径 → 直接收摊", "human_resume" in _r3, False)

# ★ 恢复入口必须是【读串口】而不是【编译】：
#   这类待办不改代码也不改 flash 内容，重烧一次纯属浪费还白吃烧录预算
check("人做完之后回到读串口",
      graph.after_wait_human({"human_resume": "读串口"}), "读串口")
check("超时/放弃 → 结束", graph.after_wait_human({}), "结束")


print("⑮ PASS 复审：给模型信息，但不让它改判定")
import review as _review

_os.environ["ESP32_AUTOFLASH_INTERACTIVE"] = "0"
_os.environ.pop("ESP32_AUTOFLASH_REVIEW", None)
# ★ 评测批跑必须关掉：判定要纯代码可复现，30 条用例也不该各多一次模型调用
check("非交互（评测）默认不复审", _review.enabled(), False)
_os.environ["ESP32_AUTOFLASH_REVIEW"] = "1"
check("显式打开则复审", _review.enabled(), True)
_os.environ["ESP32_AUTOFLASH_REVIEW"] = "0"
check("显式关闭优先于交互态", _review.enabled(), False)
_os.environ.pop("ESP32_AUTOFLASH_REVIEW", None)

_r = _review._parse("同意: 否\n问题:\n- stalled 每轮都出现但采样正常\n- 堆在下降\n说明: 告警逻辑可能有问题")
check("解析出不同意", _r["同意"], False)
check("解析出两条问题", len(_r["问题"]), 2)
check("「无」不算问题", _review._parse("同意: 是\n问题:\n- 无\n说明: ok")["问题"], [])

# ★ 复审有异议时，outcome 仍是 PASS —— 评测的修复率必须可复现
_done = _aio.get_event_loop().run_until_complete(graph.n_done({
    "verdict": "pass", "reason": "四条判据全部满足",
    "review": {"同意": False, "问题": ["sensor task stalled 每轮都出现"], "说明": ""}}))
check("复审有异议不改 outcome", _done["outcome"], "PASS")
check("但异议要出现在结论里", "复审有异议" in _done["final_message"], True)
check("异议内容也要显示", "task stalled" in _done["final_message"], True)

print("⑯ 板子取证：模型提议，图在终止路径上执行")
import forensics as _fx
import diagnose as _dg

check("免费那档不含破坏性", _fx.destructive(["board_identity"]), [])
check("其余三项都是破坏性",
      sorted(_fx.destructive(list(_fx.CATALOG))),
      ["otadata", "partition_table", "verify_image"])

# ★ 模型的申请只是【记下来】，不在当轮执行 ——
# 破坏性取证会停掉运行中的应用，实测一次 8KB 读取就能干掉它且复位救不回来。
_d = _dg._parse('{"action": "升级给人", "why": "说不清哪一环断了", '
                '"forensics": ["verify_image", "otadata"]}')
check("解析出取证申请", _d.forensics, ["verify_image", "otadata"])
check("没写 forensics 时是空列表",
      _dg._parse('{"action": "改代码", "why": "x"}').forensics, [])
check("forensics 不是列表时也不炸",
      _dg._parse('{"action": "改代码", "why": "x", "forensics": "verify"}').forensics, [])

# 取证结论要出现在给人的报告里
_msg = _aio.get_event_loop().run_until_complete(graph.n_done({
    "verdict": "ask_human", "reason": "串口为空",
    "human_todo": {"动作": "按一下 RESET"},
    "forensics_result": {"verify_image": {"结论": "板上跑的就是本地这份构建"}}}))
check("取证结论进报告", "板上跑的就是本地这份构建" in _msg["final_message"], True)
check("待办也还在", "按一下 RESET" in _msg["final_message"], True)

# 「入口文件名来自档案」这条原来写的是 `_entry_name().endswith(".ino")` ——
# 实现是 basename + ".ino"，返回值【永远】以 .ino 结尾，
# 哪怕有人改回硬编码 return "sketch.ino" 也照样通过。纯重言式，删。
# 真正验得了这件事的在 tests/test_target_switch.py：
# 两个档案下 _entry_name() 必须【不相等】，且各自等于 basename(sketch_dir)+".ino"。

print("⑰ 「查板子」：模型可反复调用的硬件观察")
check("查板子在动作空间里", "查板子" in _dg.ACTIONS, True)

# ★ 只查免费项 → 板子没被动过，直接回诊断继续判断
check("免费取证后回诊断", graph.after_probe({"board_offline": False}), "诊断")
# ★ 查了破坏性的 → 应用被停了，必须先重烧恢复。
#   实测 --after hard-reset 救不回来，但【烧录能】：
#   a8-tasks-4 就是板子停在下载模式时烧录成功、烧完回到运行态。
check("破坏性取证后先重烧", graph.after_probe({"board_offline": True}), "烧录")

_p = _aio.get_event_loop().run_until_complete(
    graph.n_probe({"forensics_request": ["board_identity"]}))
check("只查免费项不标记离线", _p["board_offline"], False)
check("申请消费后清空（否则下一轮会重复执行）", _p["forensics_request"], [])
check("结果跨轮累计", "board_identity" in _p["forensics_result"], True)

_p2 = _aio.get_event_loop().run_until_complete(
    graph.n_probe({"forensics_request": ["board_identity", "otadata"],
                   "forensics_result": {"旧的": 1}}))
check("含破坏性项则标记离线", _p2["board_offline"], True)
check("旧证据不丢", "旧的" in _p2["forensics_result"], True)

# ★ 环路安全：诊断 → 取证 → 诊断 每圈消耗一次决策，由 MAX_DECISIONS 封顶
check("决策预算用尽时不再派发动作",
      graph.after_diagnose({"action": "查板子",
                            "decisions": [{}] * judge.MAX_DECISIONS}), "问人")

# ⑱ 工作记忆的断言已移到 tests/test_memory.py（两个节点共用同一份记忆）

print("\n⑲ ReAct 式查文档回边（2026-10-06）")
# 原来「查文档 → 修复」是条直路，模型没机会说「这次没查到，换个词再试」。
# 加回边之后形状才是 ReAct；但终止必须【仍在代码手里】。
check("查到了 → 去修复", graph.after_lookup({}), "修复")
check("基础设施失败 → 问人", graph.after_lookup({"infra_error": "x"}), "问人")
check("★ 没查到且还有次数 → 回诊断（换个说法再查）",
      graph.after_lookup({"doc_tried": [{"疑似没有": True}], "doc_lookups": 1}), "诊断")
check("★ 查到顶了 → 去修复，不许一直查",
      graph.after_lookup({"doc_tried": [{"疑似没有": True}],
                          "doc_lookups": graph.MAX_DOC_LOOKUPS}), "修复")
check("查到了就不回诊断（即使次数没用完）",
      graph.after_lookup({"doc_tried": [{"疑似没有": False}], "doc_lookups": 0}), "修复")
check("没有 doc_tried 记录时不回诊断（防空列表误判）",
      graph.after_lookup({"doc_lookups": 0}), "修复")
check("查文档上限是代码常量，不是模型决定",
      isinstance(graph.MAX_DOC_LOOKUPS, int) and graph.MAX_DOC_LOOKUPS >= 1, True)

print("⑳ 低分阈值的依据（见第九节实测）")
# 故障现象题 top1 最高 0.393；可答题 top1 最低 0.456。阈值必须落在中间，
# 否则要么挡不住「手册不写这类」，要么把能答的题判成没有。
check("阈值落在 0.393 与 0.456 之间", 0.393 < _dr.LOW_SCORE < 0.456, True)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)