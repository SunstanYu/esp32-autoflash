"""真硬件层。**默认不跑** —— 需要 ESP32_AUTOFLASH_LIVE=1。

    .venv/bin/python tests/run_all.py --live

需要：一块插着的 ESP32-S3 板子
耗时：约 10 秒
消耗烧录预算：**0 次**（只做只读观察，不烧录、不进下载模式）

【为什么这些只能真跑】
离线层能验的是「_board_now 不抛、返回字符串」这类自身契约。
「这块板真的在那儿、VID 真的是档案期望的那个」只有真查才知道 ——
而 2026-09-20 正是靠这类观察才发现「应用从未运行」这件事，
它在串口上和「固件缺 Serial.begin」完全同构。
"""
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent))

if os.environ.get("ESP32_AUTOFLASH_LIVE") != "1":
    print("（live 用例：需要插着板子，且要 ESP32_AUTOFLASH_LIVE=1 才跑。跳过）")
    sys.exit(0)

import fakes                                      # noqa: E402
from fakes import check                           # noqa: E402

import forensics                                  # noqa: E402
import diagnose                                   # noqa: E402

print("board_identity —— 主机侧查 USB 描述符，不碰板子")

r = forensics.board_identity()
print(f"  {r}")
check("能拿到结果（不抛）", isinstance(r, dict), True)

if "设备" in r:
    vids = [d["VID:PID"] for d in r["设备"]]
    print(f"  枚举到 {len(vids)} 个：{vids}")
    check("至少一个设备", len(vids) >= 1, True)
    # ★ 这条是「应用到底启动了没有」的判据本身
    rom = [v for v in vids if v.upper().startswith("303A")]
    app = [v for v in vids if v.upper().startswith("239A")]
    if rom and not app:
        print("  ⚠ 板子是 ROM 的 USB-Serial-JTAG（303A）—— 应用没在跑，"
              "或者芯片停在下载模式")
    elif app:
        print("  ✔ 板子已换成应用 VID（239A）—— 应用接管了 USB，说明它在运行")
    check("VID 要么是 ROM 的要么是应用的，不该是别的",
          bool(rom or app), True)
else:
    print("  ⚠ USB 上没有串口设备 —— 芯片可能进了深睡（USB 外设掉电）")
    check("至少给出了结论", "结论" in r, True)

print("\n_board_now —— 每轮诊断自动调它，结果直接进 prompt")
now = diagnose._board_now()
print(f"  {now[:160]}")
check("是字符串", isinstance(now, str), True)
check("内容和 board_identity 一致（同一个来源）",
      ("设备" in now) == ("设备" in r), True)

print("\n取证目录卫生")
before = set(pathlib.Path("/tmp").glob("forensics-*")) if os.path.isdir("/tmp") else set()
forensics.board_identity()
after = set(pathlib.Path("/tmp").glob("forensics-*")) if os.path.isdir("/tmp") else set()
check("免费取证不建临时目录", after - before, set())

fakes.done()
