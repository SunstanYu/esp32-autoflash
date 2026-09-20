"""从 flash 读崩溃现场 —— backtrace.py 那条路走不通时的替代输入源。

【为什么需要它】
2026-09-15 的硬件在环评测给出一个结论：**真实 panic 数 = 0**。
5 个崩溃类 case，一个都没能把 `Backtrace:` 送到主机：两个端口直接消失、
一个只吐了半行、两个根本没崩。

原因写在 config.py 的注释里，只是当时没把它和 backtrace 联系起来：
ESP32-S3 用原生 USB，**CDC 由固件实现**。固件一 panic，CDC 栈跟着死，
而 panic 消息是崩溃【之后】才打印的 —— 它永远到不了主机。

于是 backtrace.py（138 行 + 13 项单测全过）成了纸面能力：
代码是对的、测试是对的，错的是「这个输入会出现」这个假设，
而那个假设不在任何断言里。

【coredump 为什么能绕过去】
ESP-IDF 的 core dump 写的是 **flash 分区**，不是串口：

    panic handler → 把寄存器 + 所有任务栈以 ELF 格式写进 coredump 分区
    重启之后     → CDC 重新枚举，用 esp-coredump 从 flash 读回来

**串口日志丢了无所谓，现场在 flash 里。**

而且 Arduino-ESP32 核心默认就编译进了这个能力
（esp32s3-libs/3.3.11/sdkconfig 里 CONFIG_ESP_COREDUMP_ENABLE_TO_FLASH=y），
唯一的前提是**分区表里得有 coredump 分区**。

【前提】被测工程的 partitions.csv 需含：
    coredump, data, coredump, <offset>, 0x10000,
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

import config

# esp-coredump 在没有现场时的输出特征（不是错误，是「这次没崩过」）
_NO_DUMP = ("No core dump partition found", "Incorrect size of core dump",
            "core dump image not found", "Core dump image not found")


def _tool() -> str | None:
    """找 esp-coredump。优先本 venv，其次 PATH。"""
    here = os.path.join(os.path.dirname(sys.executable), "esp-coredump")
    if os.access(here, os.X_OK):
        return here
    from shutil import which
    return which("esp-coredump")


def available() -> bool:
    return _tool() is not None


def read(port: str, elf: str, timeout: int = 90) -> dict:
    """从板子的 coredump 分区读出崩溃现场并解析。

    返回 dict，永远不抛异常 —— 判定层不该因为取证失败而崩掉。
    """
    tool = _tool()
    if not tool:
        return {"有现场": False, "说明": "esp-coredump 未安装（pip install esp-coredump）"}
    if not elf or not os.path.exists(elf):
        return {"有现场": False, "说明": f"找不到 .elf：{elf}"}

    cmd = [tool, "info_corefile", "--port", port, "--chip", "esp32s3", elf]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"有现场": False, "说明": f"esp-coredump 超时（{timeout}s）"}
    except Exception as e:
        return {"有现场": False, "说明": f"esp-coredump 调用失败：{e}"}

    out = (r.stdout or "") + (r.stderr or "")
    if any(m.lower() in out.lower() for m in _NO_DUMP):
        return {"有现场": False, "说明": "flash 里没有崩溃现场（这次没 panic，或分区未配置）"}
    if r.returncode != 0 and "Backtrace" not in out:
        return {"有现场": False, "说明": f"解析失败（退出码 {r.returncode}）",
                "原始输出": out[-1200:]}

    return {"有现场": True, "说明": "已从 flash 读出崩溃现场",
            "摘要": summarize(out), "原始输出": out[-4000:]}


_PANIC_RE = re.compile(r"(Guru Meditation.*|.*panic'ed.*|Exception was unhandled.*)")
_CRASHED_TASK_RE = re.compile(r"Crashed task handle.*?, name: '([^']+)'", re.S)
_BT_RE = re.compile(r"^(?:#\d+\s+.*|Backtrace:.*)$", re.M)


def summarize(raw: str) -> str:
    """把 esp-coredump 的长输出压成能塞进 fix_hint 的几行。

    诊断层要的是「崩在哪、哪个任务、调用栈」，不是完整的寄存器转储。
    """
    parts: list[str] = []

    m = _CRASHED_TASK_RE.search(raw)
    if m:
        parts.append(f"崩溃任务：{m.group(1)}")

    reasons = [t.strip() for t in _PANIC_RE.findall(raw)][:2]
    if reasons:
        parts.append("崩溃原因：" + " / ".join(reasons))

    frames = [f.strip() for f in _BT_RE.findall(raw)][:12]
    if frames:
        parts.append("调用栈：")
        parts += [f"  {f}" for f in frames]

    return "\n".join(parts) if parts else raw[-800:]


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="从 flash 读 ESP32 崩溃现场")
    ap.add_argument("--port", default=None)
    ap.add_argument("--elf", required=True)
    a = ap.parse_args()

    port = a.port
    if not port:
        import recover_board
        port = recover_board.find_port()
    if not port:
        print("检测不到串口"); raise SystemExit(1)

    print(f"工具：{_tool()}\n端口：{port}\n")
    res = read(port, a.elf)
    print(res["说明"])
    if res.get("摘要"):
        print("\n" + res["摘要"])
