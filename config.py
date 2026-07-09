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
# Leave as None to auto-detect via `arduino-cli board list`.
# Set explicitly (e.g. "COM5" or "/dev/cu.usbserial-0001") to skip detection.
COM_PORT = None

# --- Loop safety (used by later phases) ---
MAX_ITERATIONS = 5  # protects flash write endurance

# --- Paths ---
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
SKETCH_DIR = os.path.join(PROJECT_ROOT, "sketch")
