"""Central configuration for the ESP32 auto-flash/debug loop.

As of the embedded-mcp migration, arduino-cli invocation, board FQBN
mapping, serial baud rate, COM-port detection, mode-switch markers, and the
flash iteration counter are no longer this repo's problem -- they live in
embedded-mcp's own boards.py/state.py, keyed by board id / port / project,
not by files in this directory. What's left here is just how to find and
launch that server, plus the couple of settings still specific to this
repo (which board, how many flashes per session, which model).
"""

import os

# --- embedded-mcp ---
# Local checkout, not a published package -- launched with this on PYTHONPATH
# (matches embedded-mcp's own README example) rather than requiring it be
# pip-installed into whatever environment runs this repo.
EMBEDDED_MCP_PATH = os.environ.get("EMBEDDED_MCP_PATH", "/Users/yujincheng/code/embedded-mcp")

# Board id from embedded-mcp/embedded_mcp/boards.py. Confirmed against the
# real hardware (not the generic "esp32s3_devkit" profile, which shares this
# board's FQBN family but defaults CDCOnBoot to Disabled -- Serial binds to
# the UART0 physical pins instead of native USB, and the serial-read step of
# this whole closed loop would silently come back empty):
#   CDCOnBoot=cdc   -- Serial rides native USB; the generic profile doesn't
#                      enable this, so USB serial reads nothing
#   USBMode=default -- TinyUSB; board re-enumerates under the Adafruit VID
#                      0x239A after flashing (embedded-mcp's flash tool
#                      handles this -- see reenumerates_after_flash)
#   FlashSize=8M    -- actual chip is 8MB; the generic profile assumes 4M
EMBEDDED_MCP_BOARD = os.environ.get("EMBEDDED_MCP_BOARD", "adafruit_feather_esp32s3_nopsram")

# Flash attempts per session before embedded-mcp's `flash` tool refuses
# outright (its own circuit breaker against an agent stuck in an edit-flash-
# still-broken loop, not a flash-wear limit -- see embedded-mcp/README.md).
FLASH_BUDGET = 5

# --- Agent ---
AGENT_MODEL = "sonnet"  # model alias; claude_agent_sdk resolves it via the CLI

# --- Paths ---
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# ★ B8：被测工程不再写死。判据与路径都来自 target.py 的档案，
# 用 ESP32_AUTOFLASH_TARGET 切换（默认 selftest = 自带的占位固件）。
# 这是「这套工具对别的项目管不管用」这个问题的前提条件。
import target as _target
_T = _target.current()
SKETCH_DIR = _T.sketch_dir
EMBEDDED_MCP_BOARD = os.environ.get("EMBEDDED_MCP_BOARD", _T.board)
# 授予 embedded-mcp 的目录边界。默认只给本仓库；换 target 时由档案显式放开。
ALLOW_ROOT = _T.allow_root or PROJECT_ROOT
