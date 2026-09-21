"""板子自动恢复 —— 把跑飞的板子救回来。

【为什么需要它】
ESP32-S3 用原生 USB，CDC 由固件自己实现。固件 panic 反复重启时，
USB 不断枚举/断开，/dev/cu.* 时有时无，esptool 抓不到稳定的连接窗口，
表现为 "Device not configured"。

批量评测会注入崩溃类 bug，板子进这个状态是【必然】而不是意外。
没有自动恢复手段，跑几十轮必定中途卡死 —— 这是 vault 里早就记下的待办。

【策略】
不等"稳定"，而是【高频重试抓瞬间窗口】：CDC 每次重新枚举都有几百毫秒可用，
密集重试就能撞上。实测比"sleep 几秒再试"有效得多。

    .venv/bin/python recover_board.py              # 救板子（烧回 golden）
    .venv/bin/python recover_board.py --check      # 只检查状态
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

GOLDEN = ROOT / "sketch" / "sketch.ino.golden"
SKETCH = ROOT / "sketch" / "sketch.ino"


def find_port() -> str | None:
    ports = glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/cu.usbserial*")
    return ports[0] if ports else None


def usb_present() -> bool:
    """USB 层面板子在不在（CDC 掉了它仍然在）。"""
    try:
        out = subprocess.run(["ioreg", "-p", "IOUSB", "-w0", "-l"],
                             capture_output=True, text=True, timeout=10).stdout
        return "ESP32" in out or "Feather" in out or "JTAG" in out
    except Exception:
        return False


def find_esptool() -> str | None:
    p = shutil.which("esptool")
    if p:
        return p
    base = Path.home() / "Library" / "Arduino15" / "packages" / "esp32" / "tools"
    for c in base.glob("esptool_py/*/esptool"):
        if os.access(c, os.X_OK):
            return str(c)
    return None


def check() -> dict:
    port = find_port()
    return {"USB 层": "在" if usb_present() else "不在",
            "串口设备": port or "无",
            "可烧录": bool(port)}


def nudge(max_attempts: int = 20, quiet: bool = True) -> bool:
    """把板子从崩溃重启环里拽出来，**不碰 sketch.ino**。

    【为什么不能在闭环中途用 recover()】
    recover() 第一步就是 `shutil.copy(GOLDEN, SKETCH)` —— 把源码还原成
    golden。评测跑批时这是对的（case 之间本来就要还原），但**闭环中途**
    调它会把 agent 刚做的修复整个抹掉，然后烧一个跟这一轮无关的固件上去，
    判定拿到的串口输出也就毫无意义了。

    所以拆出这个只做「让板子重新可连」的轻量版：高频重试 esptool 的
    default-reset，把板子按进下载模式，成功一次就返回。源码原封不动。
    """
    def log(m):
        if not quiet:
            print(m, flush=True)

    esptool = find_esptool()
    if not esptool:
        return False
    for i in range(1, max_attempts + 1):
        port = find_port()
        if not port:
            time.sleep(0.3)
            continue
        r = subprocess.run([esptool, "--port", port, "--before", "default-reset",
                            "--after", "no-reset", "chip-id"],
                           capture_output=True, timeout=30)
        if r.returncode == 0:
            log(f"   板子已拽回可连状态（第 {i} 次尝试）")
            return True
        time.sleep(0.3)
    return False


def _guard_selftest(who: str) -> None:
    """★ 只有占位固件档案才有 golden，别的工程调这个会烧错固件。

    recover() 会 `arduino-cli upload ROOT/"sketch"` —— 如果当前被测工程是
    农业传感器节点，这一下会把占位固件烧到那块板上，而调用方还以为
    「板子恢复了」。2026-09-20 的写死路径扫描顺出来的缺口。

    注意 nudge() 【不】受此限制：它只用 esptool 复位，不碰任何源码，
    所以对任何档案都安全 —— 闭环中途用的正是它。
    """
    import target
    tid = target.current().id
    if tid != "selftest":
        raise RuntimeError(
            f"{who}() 只适用于自带占位固件（有 golden 可还原），"
            f"当前档案是 {tid!r}。闭环中途要让板子恢复可连，请用 nudge()。")


def recover(max_attempts: int = 40, quiet: bool = False) -> bool:
    """高频重试烧回 golden 固件。仅限自带占位固件档案，见 _guard_selftest。"""
    _guard_selftest("recover")

    def log(m):
        if not quiet:
            print(m, flush=True)

    if not usb_present():
        log("❌ USB 层面都看不到板子 —— 需要人工检查连线")
        return False

    shutil.copy(GOLDEN, SKETCH)
    log(f"已还原 golden，开始高频重试（最多 {max_attempts} 次）…")

    esptool = find_esptool()
    for i in range(1, max_attempts + 1):
        port = find_port()
        if not port:
            time.sleep(0.3)
            continue
        # 先用 esptool 试着把它按进下载模式（失败也没关系）
        if esptool:
            subprocess.run([esptool, "--port", port, "--before", "default-reset",
                            "--after", "no-reset", "chip-id"],
                           capture_output=True, timeout=30)
        r = subprocess.run(
            ["arduino-cli", "upload", "-p", port, "--fqbn",
             f"esp32:esp32:{config.EMBEDDED_MCP_BOARD}", str(ROOT / "sketch")],
            capture_output=True, text=True, timeout=180)
        if r.returncode == 0:
            log(f"✅ 第 {i} 次尝试成功，板子已恢复")
            return True
        if i % 5 == 0:
            log(f"   第 {i} 次仍失败，继续…")
        time.sleep(0.5)

    log(f"❌ {max_attempts} 次都失败 —— 需要人工按住 BOOT 键复位")
    return False


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只检查状态")
    ap.add_argument("--attempts", type=int, default=40)
    a = ap.parse_args()
    if a.check:
        for k, v in check().items():
            print(f"  {k}: {v}")
        raise SystemExit(0)
    raise SystemExit(0 if recover(a.attempts) else 1)
