"""Central configuration for the ESP32 auto-flash/debug loop.

All tunable parameters live here so later phases (hooks, agent) can
import a single source of truth instead of hardcoding values.
"""

import os

# --- Board / toolchain ---
FQBN = "esp32:esp32:esp32s3"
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
