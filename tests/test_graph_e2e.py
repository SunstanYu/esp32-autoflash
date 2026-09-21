"""端到端跑真实的 LangGraph —— 用假的 MCP 和假的模型。

【为什么需要这一层】
原来的测试分两极：单元测试只测单个分支函数（`after_flash(...) == "诊断"`），
真机评测测全链路但要板子、要模型、要十几分钟。中间是空的。

空在这里出过事：`after_flash` 一刀切「烧录失败→问人」这个坑，
分支函数的单测【全过】（因为那时候的实现就是这么写的，测试也照着写），
真机评测才发现，而且花了十几分钟 + 读原始记录才归因到。

更要命的是 2026-09-15 下午 OAuth 过期 —— 真机评测直接跑不了，
**中间层缺失就等于没有任何东西能验证路由逻辑**。

这一层补上：真的 `graph.build()`、真的条件边、真的状态累积，
只把【出口】换掉（MCP 换成脚本化的假硬件，模型换成脚本化的假决策）。
不要板子、不要鉴权，秒级。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import diagnose
import fixer
import graph
import judge
import fakes          # 共享桩层（默认拒绝）

fails = []
def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


GOOD_SERIAL = "BOOT_OK\n" + "\n".join(
    ["STATS n=8 avg=30.60 min=29.80 max=32.40"] * 6)


class FakeMCP:
    """脚本化的假硬件。每个动作按预设序列返回，用完就重复最后一个。"""

    def __init__(self, compile_seq, flash_seq, serial_seq):
        self.compile_seq, self.flash_seq, self.serial_seq = \
            list(compile_seq), list(flash_seq), list(serial_seq)
        self.calls: list[str] = []

    @staticmethod
    def _next(seq):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    async def status(self):
        self.calls.append("status")
        return {"烧录预算": "0/5", "串口占用": "空闲", "需要人工进下载模式": False}

    async def compile(self):
        self.calls.append("compile")
        return self._next(self.compile_seq)

    async def flash(self, reason):
        self.calls.append("flash")
        return self._next(self.flash_seq)

    async def read_serial(self, duration=10):
        self.calls.append("read_serial")
        return self._next(self.serial_seq)


OK_COMPILE = {"编译结果": "成功", "构建产物": "/tmp/nonexistent"}
BAD_COMPILE = {"编译结果": "失败", "错误输出": "sketch.ino:40:3: error: expected ';'"}
OK_FLASH = {"烧录结果": "成功", "已用预算": "1/5"}
CONN_FAIL = {"烧录结果": "失败", "错误输出": "A fatal error occurred: Device not configured"}
BUDGET_FAIL = {"拒绝原因": "已达烧录预算上限", "该怎么办": "停下问用户"}
OK_SERIAL = {"行数": 7, "输出": GOOD_SERIAL, "客观统计": {}}
EMPTY_SERIAL = {"行数": 0, "输出": "", "客观统计": {}}


def run(mcp, *, decisions=None, fix_result=None, max_rounds=3,
        forensics=None, ret_sealed=False):
    """把所有出口焊死，只开这个用例要的那几个，真的跑一遍图。

    ★ 2026-09-20 改造。在此之前这里是手工打 6 个桩，漏了三个，
    而且【漏了也不会有人知道】：

      · review 没打桩且默认开启 → 四个 PASS 用例各起一次真模型会话
      · forensics 没打桩 → 走「问人」的五个用例真枚举 USB，
        每跑一次泄漏 6 个临时目录（机器上已累积 119 个）
      · ESP32_AUTOFLASH_INTERACTIVE 没设 → 终端手跑会真卡 10 分钟
      · judge.MAX_FIX_ROUNDS 改了从不还原

    这些都和文件开头宣称的「不要板子、不要鉴权、秒级」直接矛盾。
    换成 fakes.sealed() 之后，未注入的出口一调用就抛 NotStubbed ——
    「忘了打桩」从静默跑真东西变成当场红。
    """
    seq = list(decisions or ["改代码"])
    fix = fix_result if fix_result is not None else \
        {"edits": [{"file": "sketch.ino", "old": "a", "new": "b"}],
         "说明": "（测试桩）改了一处", "基础设施失败": ""}

    class _Seq:
        def __init__(self, items): self.items = items
        def __iter__(self): return iter(self.items)

    decisions_seq = [diagnose.Decision(a, "（测试桩）") for a in seq]

    with fakes.sealed(mcp=mcp, decisions=decisions_seq, fixes=[fix],
                      forensics=forensics if forensics is not None else {},
                      max_rounds=max_rounds) as f:
        st = f.run_graph()
        # ★ 每个用例都顺带审计一遍：有没有从 L2 那层溜出去碰真东西
        assert not f.escapes(), f"用例碰了真东西：{f.escapes()}"
        assert not f.leaked_tmp(), f"泄漏临时目录：{f.leaked_tmp()}"
        return (st, f) if ret_sealed else st


print("① 一次过：编译成功 → 烧录成功 → 串口 PASS")
m = FakeMCP([OK_COMPILE], [OK_FLASH], [OK_SERIAL])
s = run(m)
check("outcome = PASS", s.get("outcome"), "PASS")
check("没进修复节点", s.get("fix_round", 0), 0)
check("没做过诊断决策", len(s.get("decisions", [])), 0)

print("② 编译错 → 诊断选改代码 → 修复 → 重编通过 → PASS")
m = FakeMCP([BAD_COMPILE, OK_COMPILE], [OK_FLASH], [OK_SERIAL])
s = run(m, decisions=["改代码"])
check("outcome = PASS", s.get("outcome"), "PASS")
check("修了 1 轮", s.get("fix_round"), 1)
check("编译被调了两次", m.calls.count("compile"), 2)

print("③ ★ 烧录连接类失败 → 诊断选重烧 → 第二次成功（c04/r06 的场景）")
# 这一条就是第三轮评测里两个 case 被误判的原因。改之前跑这条会是 ASK_HUMAN。
m = FakeMCP([OK_COMPILE], [CONN_FAIL, OK_FLASH], [OK_SERIAL])
s = run(m, decisions=["重烧一次"])
check("outcome = PASS（不再被板子抖动判死刑）", s.get("outcome"), "PASS")
check("烧录调了两次", m.calls.count("flash"), 2)
check("一次代码都没改", s.get("fix_round", 0), 0)
check("留下了诊断决策记录", s["decisions"][0]["action"], "重烧一次")

print("④ 烧录连续失败到上限 → 问人（上限由代码强制）")
m = FakeMCP([OK_COMPILE], [CONN_FAIL], [OK_SERIAL])
s = run(m, decisions=["重烧一次"])
check("outcome = ASK_HUMAN", s.get("outcome"), "ASK_HUMAN")
check(f"烧录次数 = 上限+1（{judge.MAX_FLASH_RETRY+1}）",
      m.calls.count("flash"), judge.MAX_FLASH_RETRY + 1)

print("⑤ 烧录被拒绝（预算耗尽）→ 立刻问人，一次都不重试")
m = FakeMCP([OK_COMPILE], [BUDGET_FAIL], [OK_SERIAL])
s = run(m, decisions=["重烧一次"])
check("outcome = ASK_HUMAN", s.get("outcome"), "ASK_HUMAN")
check("烧录只调了一次（没浪费重试）", m.calls.count("flash"), 1)

print("⑥ ★ 基础设施失败（OAuth 过期）→ INFRA_ERROR，不空转")
# 2026-09-15 第四轮评测的真实场景：模型调不通，但闭环当成「模型说没啥可改」
m = FakeMCP([BAD_COMPILE], [OK_FLASH], [OK_SERIAL])
s = run(m, decisions=["改代码"],
        fix_result={"edits": [], "说明": "Failed to authenticate: OAuth session expired",
                    "基础设施失败": "Failed to authenticate: OAuth session expired"})
check("outcome = INFRA_ERROR（不是 ASK_HUMAN）", s.get("outcome"), "INFRA_ERROR")
check("只尝试了一轮就停（不空转到上限）", s.get("fix_round"), 1)
check("编译只跑了一次（没白烧板子）", m.calls.count("compile"), 1)
check("终态消息点明不是 agent 的问题", "非 agent 问题" in s.get("final_message", ""), True)

print("⑦ 修复轮次到上限 → 问人")
m = FakeMCP([BAD_COMPILE], [OK_FLASH], [OK_SERIAL])
s = run(m, decisions=["改代码"], max_rounds=2)
check("outcome = ASK_HUMAN", s.get("outcome"), "ASK_HUMAN")
check("修复轮次不超过上限", s.get("fix_round") <= 2, True)

print("⑧ 串口全空 → 诊断可以选「再采数据」而不是直接改代码")
m = FakeMCP([OK_COMPILE], [OK_FLASH], [EMPTY_SERIAL, OK_SERIAL])
s = run(m, decisions=["再采数据"])
check("outcome = PASS（多读一次就好了，不该改代码）", s.get("outcome"), "PASS")
check("读串口调了两次", m.calls.count("read_serial"), 2)
check("一次代码都没改", s.get("fix_round", 0), 0)

print("⑨ 诊断选升级给人 → 立刻停")
m = FakeMCP([OK_COMPILE], [OK_FLASH], [EMPTY_SERIAL])
s = run(m, decisions=["升级给人"])
check("outcome = ASK_HUMAN", s.get("outcome"), "ASK_HUMAN")
check("一次代码都没改", s.get("fix_round", 0), 0)

print("⑩ ★ 总选「重烧一次」不会无限空转（端到端测试抓出来的活性 bug）")
# 烧录成功 → 串口不过 → 诊断 → 重烧一次 → 烧录成功 → … 
# fix_round 不涨、flash_retry 也不涨，原来所有终止条件都不触发，
# 只能靠 LangGraph 的 recursion_limit 兜底 —— 那是最后一道防线，不是终止条件。
m = FakeMCP([OK_COMPILE], [OK_FLASH], [EMPTY_SERIAL])
s = run(m, decisions=["重烧一次"])
check("能停下来（不靠看门狗）", s.get("outcome"), "ASK_HUMAN")
check(f"决策次数不超过预算（{judge.MAX_DECISIONS}）",
      len(s.get("decisions", [])) <= judge.MAX_DECISIONS, True)

print("⑪ 累积型字段跨轮不丢")
m = FakeMCP([BAD_COMPILE, BAD_COMPILE, OK_COMPILE], [OK_FLASH], [OK_SERIAL])
s = run(m, decisions=["改代码"])
check("decisions 累积了 2 条", len(s.get("decisions", [])), 2)
check("rounds 里有 fix 记录",
      sum(1 for r in s.get("rounds", []) if "fix" in r), 2)

print()
print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")
sys.exit(1 if fails else 0)
