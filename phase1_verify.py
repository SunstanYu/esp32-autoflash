"""Phase 1 driver: no agent involved.

Verifies the four building blocks end to end -- detect COM port, compile,
upload, timed serial read -- and prints a pass/fail summary for each step.
Run this manually on the machine with the ESP32 attached.
"""

import sys

import board_utils
import config
import interaction
from read_serial import read_serial


def step(name):
    print(f"\n=== {name} ===")


def fail(message):
    print(f"FAIL: {message}")
    sys.exit(1)


def main():
    step("1/4 Detect COM port")
    port = board_utils.detect_board()
    if not port:
        fail("no board detected (check cable / drivers, or set config.COM_PORT)")
    print(f"OK: board on {port}")

    step("2/4 Compile sketch")
    ok, output = board_utils.compile_sketch()
    if not ok:
        print(output)
        fail("compile failed")
    print("OK: compiled")

    step("3/4 Upload sketch")
    interaction.confirm_mode_switch(
        "请把 ESP32-S3 切换到烧录模式（按住 BOOT/IO0，点一下 RESET/EN，再松开 BOOT）"
    )
    ok, output = board_utils.upload_sketch(port)
    if not ok:
        print(output)
        fail("upload failed")
    print("OK: uploaded")

    step(f"4/4 Read serial for {config.SERIAL_READ_DURATION}s")
    interaction.confirm_mode_switch(
        "请把 ESP32-S3 切换回运行模式（点一下 RESET/EN 键）"
    )
    try:
        output = read_serial(port)
    except Exception as exc:  # serial.SerialException etc.
        fail(f"serial read failed: {exc}")
    print(f"OK: captured {len(output)} chars")
    print("--- output ---")
    print(output)

    print("\nAll four steps passed.")


if __name__ == "__main__":
    main()
