"""跨仓库契约测试：本仓库对 embedded-mcp 的假设，一条条写死。

【为什么需要这个文件】
esp32-autoflash 和 embedded-mcp 是两个独立仓库，靠**隐式契约**耦合：
工具名、参数名、schema 约束、返回结构。改 embedded-mcp 那边，这边不会
报错——只会在真机上、跑到一半时失败，而且报错信息指向硬件而不是契约。

盘点时这是「改进方向」里唯一没结清的一条（③ 契约无测试）。

分两层：
  A. 离线（默认跑）—— 只查本仓库这一侧的授权边界，不启动 server
  B. 在线（加 --live）—— 启动 embedded-mcp，只调 tools/list，不碰硬件
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mcp_tools

fails = []
def check(name, got, want):
    ok = got == want
    print(("  ✅ " if ok else "  ❌ ") + name + ("" if ok else f"   got={got!r} want={want!r}"))
    if not ok:
        fails.append(name)


# ── A. 离线：授权边界 ─────────────────────────────────────────
print("① 授予的工具清单（能力边界）")
check("恰好四个工具", len(mcp_tools.EmbeddedMCP.TOOLS), 4)
check("工具名精确匹配", set(mcp_tools.EmbeddedMCP.TOOLS),
      {"status", "compile", "flash", "read_serial"})
check("erase_flash 未授予", "erase_flash" in mcp_tools.EmbeddedMCP.TOOLS, False)

print("② 未授予的工具调不到（不授予 > 拦截）")
async def _call_erase():
    m = mcp_tools.EmbeddedMCP()          # 故意不建连接
    try:
        await m.call("erase_flash", reason="测试用途，不该走到这里")
    except ValueError as e:
        return str(e)
    except AssertionError:
        return "ASSERT"                   # 说明先过了工具名检查才去连接 = 漏
    return "NO_RAISE"
err = asyncio.run(_call_erase())
check("抛 ValueError 而非连接错", err not in ("NO_RAISE", "ASSERT"), True)
check("错误信息点名工具", "erase_flash" in err, True)
check("在建连接之前就拒绝", err != "ASSERT", True)

print("③ flash 的 reason 契约（embedded-mcp schema: minLength=10）")
async def _reason(raw):
    m = mcp_tools.EmbeddedMCP()
    sent = {}
    async def fake_call(tool, **kw):
        sent.update(kw); return {}
    m.call = fake_call
    await m.flash(raw)
    return sent.get("reason", "")
check("空 reason 被兜底", len(asyncio.run(_reason(""))) >= 10, True)
check("短 reason 被兜底", len(asyncio.run(_reason("修了"))) >= 10, True)
check("合格 reason 原样透传",
      asyncio.run(_reason("把第 47 行的空指针解引用改成先判空")),
      "把第 47 行的空指针解引用改成先判空")

print("④ 启动参数：allow-root 不能比项目目录还窄")
params = mcp_tools._server_params()
args = params.args
check("传了 --project", "--project" in args, True)
check("传了 --allow-root", "--allow-root" in args, True)
root = args[args.index("--allow-root") + 1]
sketch = args[args.index("--project") + 1]
check("sketch 在 allow-root 之内", sketch.startswith(root), True)
check("传了烧录预算", "--budget" in args, True)


# ── B. 在线：真的问 server 要 schema ───────────────────────────
if "--live" in sys.argv:
    print("⑤ 【在线】tools/list —— 本仓库的假设 vs server 的实际 schema")

    async def _probe():
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        from contextlib import AsyncExitStack
        async with AsyncExitStack() as st:
            r, w = await st.enter_async_context(stdio_client(mcp_tools._server_params()))
            s = await st.enter_async_context(ClientSession(r, w))
            await s.initialize()
            # 字段名按 SDK 版本不同（inputSchema / input_schema），两个都认
            return {t.name: (getattr(t, "inputSchema", None)
                             or getattr(t, "input_schema", None) or {})
                    for t in (await s.list_tools()).tools}

    schemas = asyncio.run(_probe())
    for name in mcp_tools.EmbeddedMCP.TOOLS:
        check(f"server 提供 {name}", name in schemas, True)

    flash = schemas.get("flash", {})
    props = flash.get("properties", {})
    check("flash 必填 reason", "reason" in flash.get("required", []), True)
    check("reason 的 minLength 仍是 10",
          props.get("reason", {}).get("minLength"), 10)

    rs = schemas.get("read_serial", {}).get("properties", {}).get("duration", {})
    check("read_serial 接受 duration", bool(rs), True)
    check("duration 上限仍是 120", rs.get("maximum"), 120)

    # 危险工具确实存在于 server —— 所以「不授予」是真的在挡，不是碰巧没有
    check("server 上 erase_flash 确实存在（说明护栏在起作用）",
          "erase_flash" in schemas, True)
else:
    print("⑤ 【在线】已跳过（加 --live 启用；只调 tools/list，不碰硬件）")

print()
print("\n诊断层的能力边界（2026-09-20 挪了一格）")
import diagnose as _dg
_o = _dg._options()
# ★ board_identity 做成工具试过，当天就撤了。
# 管道是通的（直接叫它调能调通），但真实场景里：① 模型不主动调
# （工具是 deferred 的，要先 ToolSearch）；② 更糟的是它【假装调过了】——
# 实测它给出的理由是「board_identity 显示已枚举成 Adafruit VID」，
# 而打桩计数显示这个函数一次都没被调用。它编了一个观察结果当决策依据。
# 既然免费，就不该由模型决定要不要查 —— 代码每轮查好塞进 prompt。
check("board_identity 不再是工具（避免「假装查过」）",
      any("board_identity" in t for t in _o.allowed_tools), False)
# 原来这条是 `"239A" in _board_now() or "设备" in _board_now()` ——
# 它会去查【真实 USB】，没插板子的机器上必挂，而挂的原因和被测逻辑无关。
# 离线层只该验 _board_now 自己的契约：不抛、返回字符串。
# 「真的查到了这块板」挪到 tests/live_hardware.py。
check("_board_now 不抛且返回字符串", isinstance(_dg._board_now(), str), True)
check("仍然没有 Edit", any("Edit" in t for t in _o.allowed_tools), False)
check("仍然没有 Bash", any("Bash" in t for t in _o.allowed_tools), False)
# ★ 破坏性取证【不能】做成工具：它停掉运行中的应用，而闭环必须随后重烧恢复，
#   这件事图得知道。工具调用对图是不可见的，所以它只能是提议。
for bad in ("verify_image", "otadata", "partition_table"):
    check(f"{bad} 不在工具里（必须走「查板子」动作）",
          any(bad in t for t in _o.allowed_tools), False)



print(f"结果：{len(fails)} 项失败" if fails else "结果：全部通过 ✅")

# 这行原来在汇总 print 【之前】——汇总永远不会被打印出来。
sys.exit(1 if fails else 0)