"""把 ESP32 的 backtrace 从十六进制地址解成「源码文件:行号」。

【为什么这是这个项目最有含金量的一环】
固件崩溃时串口吐出的是这样一串东西：

    Guru Meditation Error: Core 1 panic'ed (StoreProhibited)
    Backtrace: 0x420015a3:0x3fceb2f0 0x42001621:0x3fceb310 0x4200a2f5:0x3fceb330

对模型来说这是一堆无意义的十六进制。多数人做到「把串口日志喂给模型」就停了，
而模型看着这串地址只能瞎猜。

用 addr2line + 编译产物的 .elf 把地址解回源码位置之后：

    Backtrace:
      #0  stats() at sketch.ino:47
      #1  loop() at sketch.ino:72

**诊断准确率差两个量级** —— 模型从「猜哪里崩了」变成「知道崩在第 47 行」。

这一步需要：① 找到对应工具链的 addr2line ② 找到本次编译的 .elf
两者都由 arduino-cli 的构建产物路径推出来。
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

# ESP32-S3 是 Xtensa 架构；C3/H2 等是 RISC-V。按板型选工具链。
_TOOLCHAIN_CANDIDATES = [
    "xtensa-esp-elf-addr2line",      # ESP32 / S2 / S3（新版统一工具链）
    "xtensa-esp32s3-elf-addr2line",
    "xtensa-esp32-elf-addr2line",
    "riscv32-esp-elf-addr2line",     # C3 / C6 / H2
]

_ARDUINO_PKGS = Path.home() / "Library" / "Arduino15" / "packages"
_BACKTRACE_RE = re.compile(r"Backtrace:((?:\s*0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)+)")
_ADDR_RE = re.compile(r"(0x[0-9a-fA-F]+):0x[0-9a-fA-F]+")


def find_addr2line() -> str | None:
    """找到 addr2line。先看 PATH，再翻 arduino-cli 的工具链目录。"""
    import shutil
    for name in _TOOLCHAIN_CANDIDATES:
        p = shutil.which(name)
        if p:
            return p
    for name in _TOOLCHAIN_CANDIDATES:
        for cand in _ARDUINO_PKGS.glob(f"*/tools/*/*/bin/{name}"):
            if os.access(cand, os.X_OK):
                return str(cand)
    return None


def find_elf(build_path: str | None = None) -> str | None:
    """找本次编译产生的 .elf。

    build_path 来自 compile 工具返回的「构建产物」字段；没有就取最新的一个。
    """
    if build_path:
        for elf in Path(build_path).glob("*.elf"):
            return str(elf)
    cache = Path.home() / "Library" / "Caches" / "arduino" / "sketches"
    elfs = sorted(cache.glob("*/*.elf"), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(elfs[0]) if elfs else None


def extract_addresses(serial_output: str) -> list[str]:
    """从串口输出里抠出 backtrace 的 PC 地址。"""
    m = _BACKTRACE_RE.search(serial_output)
    if not m:
        return []
    return _ADDR_RE.findall(m.group(1))


def resolve(serial_output: str, build_path: str | None = None) -> dict:
    """把串口里的 backtrace 解成源码位置。

    返回 {"有backtrace": bool, "帧": [...], "文本": "...", "说明": "..."}
    任何一步失败都返回可读的原因，不抛异常 —— 这是诊断辅助，不该让闭环崩掉。
    """
    addrs = extract_addresses(serial_output)
    if not addrs:
        return {"有backtrace": False, "帧": [], "文本": "",
                "说明": "串口输出里没有 Backtrace:（这次崩溃没产生调用栈，"
                        "或根本不是 panic 类崩溃）"}

    tool = find_addr2line()
    if not tool:
        return {"有backtrace": True, "帧": [], "文本": "",
                "说明": f"找到 {len(addrs)} 个地址但没有 addr2line 工具，无法解析"}

    elf = find_elf(build_path)
    if not elf:
        return {"有backtrace": True, "帧": [], "文本": "",
                "说明": f"找到 {len(addrs)} 个地址但没有 .elf（需要先编译一次）"}

    try:
        r = subprocess.run([tool, "-pfiaC", "-e", elf, *addrs],
                           capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"有backtrace": True, "帧": [], "文本": "",
                "说明": f"addr2line 执行失败：{e}"}

    frames = []
    for i, line in enumerate(r.stdout.strip().splitlines()):
        line = line.strip()
        if not line:
            continue
        frames.append({"#": i, "raw": line})

    # 拼成给模型看的文本，突出项目自己的源码。
    #
    # ★ 入口文件名从【档案】取，不能写死 "sketch.ino" ——
    # 那是自带占位固件的名字。换成别的被测工程后，它自己那几帧
    # 就不会被标星，模型也就丢了「优先看这几帧」这个提示。
    # 2026-09-20 的写死路径扫描抓到的。
    import os as _os
    import target as _target
    _entry = _os.path.basename(_target.current().sketch_dir.rstrip("/")) + ".ino"

    lines = ["Backtrace（已解析为源码位置）:"]
    for f in frames:
        mark = "  ★ " if _entry in f["raw"] else "    "
        lines.append(f"{mark}#{f['#']}  {f['raw']}")
    if any(_entry in f["raw"] for f in frames):
        lines.append("")
        lines.append("★ 标记的是你的代码，优先看这几帧。")

    return {"有backtrace": True, "帧": frames, "文本": "\n".join(lines),
            "说明": f"解析了 {len(frames)} 帧",
            "工具": os.path.basename(tool), "elf": os.path.basename(elf)}


if __name__ == "__main__":
    import sys
    print("addr2line:", find_addr2line())
    print("elf      :", find_elf())
    sample = """
Guru Meditation Error: Core  1 panic'ed (StoreProhibited). Exception was unhandled.
Backtrace: 0x420015a3:0x3fceb2f0 0x42001621:0x3fceb310 0x4200a2f5:0x3fceb330
"""
    out = resolve(sample)
    print("\n说明:", out["说明"])
    print(out["文本"])
