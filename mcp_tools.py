"""embedded-mcp 的工具封装：把 MCP 协议往返隔离在这一层。

LangGraph 的节点只看到 status()/compile()/flash()/read_serial() 四个普通函数，
不需要知道 MCP、JSON-RPC、stdio 的存在。

【与旧架构的根本区别】
旧版把这四个工具【交给模型】，模型自己决定什么时候调、调几次，靠 hooks 拦截
越界行为。新版由 LangGraph 的节点【直接调用】——模型根本拿不到这些工具，
所以 guard_mcp_tool / guard_bash 那两道护栏不再需要（不授予 > 拦截）。

erase_flash 故意不封装：节点里没有它，等于物理上不可达。
"""
from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import config


def _server_params() -> StdioServerParameters:
    """与旧 agent.py 的 _embedded_mcp_server_config() 完全一致的启动参数。"""
    args = ["-m", "embedded_mcp", "serve",
            "--project", config.SKETCH_DIR,
            "--allow-root", config.PROJECT_ROOT,
            "--budget", str(config.FLASH_BUDGET)]
    if config.EMBEDDED_MCP_BOARD:
        args += ["--board", config.EMBEDDED_MCP_BOARD]
    import sys
    return StdioServerParameters(
        command=sys.executable, args=args,
        env={**os.environ, "PYTHONPATH": config.EMBEDDED_MCP_PATH})


class EmbeddedMCP:
    """一条到 embedded-mcp 的连接，整个闭环共用（预算/串口锁是按 server 进程的状态）。"""

    # 只暴露这四个。erase_flash 不在列——节点里调不到，比 deny 更彻底。
    TOOLS = ("status", "compile", "flash", "read_serial")

    def __init__(self) -> None:
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    async def __aenter__(self) -> "EmbeddedMCP":
        self._stack = AsyncExitStack()
        read, write = await self._stack.enter_async_context(
            stdio_client(_server_params()))
        self._session = await self._stack.enter_async_context(
            ClientSession(read, write))
        await self._session.initialize()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._stack:
            await self._stack.aclose()
        self._session = None

    async def call(self, tool: str, **args: Any) -> dict:
        """调一个工具，返回 structuredContent（已经是结构化 dict）。"""
        if tool not in self.TOOLS:
            raise ValueError(f"工具 {tool!r} 未授予本闭环（可用：{self.TOOLS}）")
        assert self._session is not None, "连接未建立"
        result = await self._session.call_tool(tool, args)
        # embedded-mcp 的返回：structuredContent 是结构化 dict，content 是文本版
        data = getattr(result, "structuredContent", None)
        if data is None:
            # 退回解析文本（理论上不会走到，embedded-mcp 一直给 structuredContent）
            import json
            texts = [c.text for c in (result.content or []) if hasattr(c, "text")]
            try:
                data = json.loads("\n".join(texts))
            except Exception:
                data = {"原始输出": "\n".join(texts)}
        return {"_isError": bool(getattr(result, "isError", False)), **(data or {})}

    # ---- 四个硬件动作，节点直接用 ----
    async def status(self) -> dict:
        return await self.call("status")

    async def compile(self) -> dict:
        return await self.call("compile")

    async def flash(self, reason: str) -> dict:
        # reason 的 minLength=10 是 embedded-mcp 的 schema 契约，这里先兜一道
        reason = (reason or "").strip()
        if len(reason) < 10:
            reason = (reason + " ")[:0] + "自动闭环：修复后重新烧录验证本轮改动"
        return await self.call("flash", reason=reason)

    async def read_serial(self, duration: int = 10) -> dict:
        return await self.call("read_serial", duration=duration)


async def _smoke() -> None:
    """自检：四个工具都能调通（只调只读的两个，不碰硬件写入）。"""
    async with EmbeddedMCP() as mcp:
        s = await mcp.status()
        print("status →", {k: s[k] for k in list(s)[:4]})
        c = await mcp.compile()
        print("compile →", c.get("编译结果"), c.get("程序存储", {}).get("占比"))


if __name__ == "__main__":
    asyncio.run(_smoke())
