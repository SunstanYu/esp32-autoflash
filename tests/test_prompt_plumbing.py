"""每个入参都必须到得了模型眼前。

【这是哪一类 bug】
这个仓库栽过两次同一个形态：

  · `verdict_details` —— n_read_serial 写它、n_diagnose 读它，
    但没在 S 里声明，langgraph 静默丢弃。
    结果诊断节点 prompt 的 `{details}` 槽位【一直是 {}】，
    判定的六条 checks 从没到过模型眼前，308 条断言一条没抓到。
  · `fix.说明` —— n_fix 把它存进 rounds、也传进了 memory.timeline，
    但 timeline 只读 edits。修复环节自己对「我想解决什么」的说明，
    下一轮永远看不到。

共同点是：**数据流的每一段单看都对，合起来中间断了一节**，
而断的那一节不报错、不打日志，只是让模型少看见一样东西。

【为什么要用哨兵，不用逐个字段断言】
逐个写断言只能覆盖你想得到的字段，而这类 bug 的定义就是「你没想到」。
哨兵扫是反过来的：给每个入参一个独特字串，跑真实调用路径，
把模型【实际收到的那段文本】抓出来，看谁没到。
新增一个入参而忘了渲染，这里会自己红。
"""
import asyncio
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent))

import fakes                                       # noqa: E402
from fakes import check                            # noqa: E402


def capture(mod, coro_factory) -> str:
    """替掉 ClaudeSDKClient，抓住这个模块真正 query 出去的那段文本。"""
    seen: list = []

    class _Cli:
        def __init__(self, options=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def query(self, text):
            seen.append(text)

        async def receive_response(self):
            return
            yield                                  # 空异步生成器

    old = mod.ClaudeSDKClient
    mod.ClaudeSDKClient = _Cli
    try:
        asyncio.run(coro_factory())
    except Exception:
        pass                                       # 抓到 prompt 就够了
    finally:
        mod.ClaudeSDKClient = old
    return seen[0] if seen else ""


def quiet(*a, **k):
    pass


# ═════════════════════════════════════════════ diagnose.decide

print("diagnose.decide —— 每个入参都要到得了模型眼前")

import diagnose                                    # noqa: E402

DG_ARGS = dict(
    fix_round=1, max_rounds=3,
    reason="REASON_SENT",
    fix_hint="HINT_SENT",
    details={"DKEY_SENT": "DVAL_SENT"},
    forensics_seen={"FKEY_SENT": "FVAL_SENT"},
    answers=[{"问": "QQ_SENT", "答": "AA_SENT"}],
    history=[{"round": 0, "action": "改代码", "why": "WHY_SENT"}],
    rounds=[{"round": 0, "reason": "RREASON_SENT",
             "fix": {"edits": [{"file": "a.ino", "old": "OLD_SENT",
                                "new": "NEW_SENT"}],
                     "说明": "FIXNOTE_SENT"}}],
)

DG = capture(diagnose, lambda: diagnose.decide(log=quiet, **DG_ARGS))
check("抓到了 prompt", len(DG) > 500, True)

for tag, what in [
    ("REASON_SENT", "判定依据"),
    ("HINT_SENT", "失败线索"),
    ("DKEY_SENT", "判定细节的键"),
    ("DVAL_SENT", "判定细节的值"),
    ("FKEY_SENT", "已查到的板子信息"),
    ("QQ_SENT", "人回答过的问题"),
    ("AA_SENT", "人给的答案"),
    ("WHY_SENT", "上一轮为什么选那个动作"),
    ("RREASON_SENT", "上一轮的判定"),
    ("OLD_SENT", "上一轮改动的原文"),
    ("NEW_SENT", "上一轮改动的新文"),
    # ★ 这一条 2026-09-21 之前是红的 —— 哨兵扫就是这么找到它的
    ("FIXNOTE_SENT", "修复环节自己的说明"),
]:
    check(f"decide：{what}到得了模型眼前", tag in DG, True)


# ═════════════════════════════════════════════ fixer.fix

print("\nfixer.fix —— 同上")

import fixer                                       # noqa: E402

FX = capture(fixer, lambda: fixer.fix("HINT_SENT",
                                      memory_block="MEM_SENT", log=quiet))
check("抓到了 prompt", len(FX) > 200, True)
check("fix：失败线索到得了模型眼前", "HINT_SENT" in FX, True)
check("fix：工作记忆到得了模型眼前", "MEM_SENT" in FX, True)


# ═════════════════════════════════════════════ review.review

print("\nreview.review —— PASS 复审也是调模型的节点，同样要扫")

import os                                          # noqa: E402

import review as _rv                               # noqa: E402
import target as _tgt                              # noqa: E402

_SAVE = os.environ.get("ESP32_AUTOFLASH_TARGET")
os.environ["ESP32_AUTOFLASH_TARGET"] = "starved-tasks"

RV = capture(_rv, lambda: _rv.review("SERIAL_SENT\n第二行", {"CKEY_SENT": "CVAL_SENT"},
                                     log=quiet))
check("抓到了 prompt", len(RV) > 200, True)
check("review：串口原文到得了模型眼前", "SERIAL_SENT" in RV, True)
check("review：判据的键到得了模型眼前", "CKEY_SENT" in RV, True)
check("review：判据的值到得了模型眼前", "CVAL_SENT" in RV, True)

# ★ 档案声明的硬件在不在场，必须进 prompt。
#   复审最容易误报的就是「DHT11 读失败」这类 —— 台面上根本没接那个传感器，
#   不告诉它的话它会把预期内的缺席报成问题。
_t = _tgt.current()
check("review：档案声明的「在场硬件」进了 prompt",
      all(h in RV for h in _t.hardware_present), True)
check("review：档案声明的「预期缺席」进了 prompt",
      all(h in RV for h in _t.expected_absent), True)
check("review：档案的显示名进了 prompt", _t.display_name in RV, True)

# 空串口不该白起一次模型会话（复审只在 PASS 时跑，空串口根本判不了 PASS）
check("review：空串口直接返回，不调模型",
      capture(_rv, lambda: _rv.review("   ", {}, log=quiet)), "")

if _SAVE:
    os.environ["ESP32_AUTOFLASH_TARGET"] = _SAVE
else:
    os.environ.pop("ESP32_AUTOFLASH_TARGET", None)


# ═════════════════════════════════════════════ 哨兵扫自己要有效

print("\n★ 哨兵扫自己必须被证明有效（会说谎的脚手架比没有更危险）")

# 传一个【没有】的哨兵，必须扫不到 —— 否则说明它在无脑返回 True
check("不存在的哨兵扫不到", "NEVER_PASSED_SENT" in DG, False)

# 抓不到 prompt 时不能静默通过
check("抓不到 prompt 时返回空串", capture(diagnose, lambda: _nothing()), "")


async def _nothing():
    return None


fakes.done()
