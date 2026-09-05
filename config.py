"""Central configuration for the ESP32 auto-flash/debug loop.

All tunable parameters live here so later phases (hooks, agent) can
import a single source of truth instead of hardcoding values.
"""

import os

# --- Board / toolchain ---
# Adafruit ESP32-S3 Feather (STEMMA QT/Qwiic) 8MB Flash, No PSRAM  [product 5691]
# 与通用 esp32:esp32:esp32s3 的关键差异：
#   CDCOnBoot=cdc   —— Serial 走原生 USB；通用板默认 Disabled，会绑到 UART0 物理引脚，
#                      导致烧录后从 USB 串口一个字节都读不到（闭环的验证环节直接失效）
#   USBMode=default —— TinyUSB；板子会以 Adafruit VID 0x239A 枚举，端口名可能与烧录前不同
#   FlashSize=8M    —— 实测 embedded 8MB (GD, quad)；通用板默认 4M 会浪费后半片
# 换板子请设 ESP32_FQBN，不要改这里。
FQBN = os.environ.get("ESP32_FQBN", "esp32:esp32:adafruit_feather_esp32s3_nopsram")
ARDUINO_CLI = os.environ.get("ARDUINO_CLI_PATH", "arduino-cli")

# --- Serial ---
BAUD_RATE = 115200
SERIAL_READ_DURATION = 10  # seconds

# --- COM port ---
# Set ESP32_COM_PORT (e.g. "COM12" or "/dev/cu.usbserial-0001") to skip
# detection. Leave it unset to auto-detect via `arduino-cli board list`.
COM_PORT = os.environ.get("ESP32_COM_PORT")

# --- Loop safety (used by later phases) ---
MAX_ITERATIONS = 5  # protects flash write endurance

# --- Agent (Phase 3) ---
AGENT_MODEL = "sonnet"  # model alias; claude_agent_sdk resolves it via the CLI

# --- Paths ---
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
SKETCH_DIR = os.path.join(PROJECT_ROOT, "sketch")

# --- Hook state files (written/read by hooks.py + mode_confirm.py; not for manual editing) ---
ITERATION_FILE = os.path.join(PROJECT_ROOT, ".iteration_count")
MODE_FLASH_MARKER = os.path.join(PROJECT_ROOT, ".mode_flash_confirmed")
MODE_RUN_MARKER = os.path.join(PROJECT_ROOT, ".mode_run_confirmed")
SERIAL_LOCK = os.path.join(PROJECT_ROOT, ".serial_lock")
