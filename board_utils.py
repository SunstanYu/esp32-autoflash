"""arduino-cli wrappers: board detection, compile, upload.

Each function returns a (success: bool, message: str) tuple (detect_board
returns the port string or None) so callers can decide how to report
failures without parsing subprocess output themselves.
"""

import json
import subprocess

import config


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def detect_board():
    """Return the first connected board's serial port, or None if not found."""
    if config.COM_PORT:
        return config.COM_PORT

    try:
        result = _run([config.ARDUINO_CLI, "board", "list", "--format", "json"])
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        return None

    if result.returncode != 0 or not result.stdout.strip():
        return None

    try:
        boards = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None

    for entry in boards.get("detected_ports", []):
        port_info = entry.get("port", {})
        if entry.get("matching_boards"):
            address = port_info.get("address")
            if address:
                return address

    return None


def compile_sketch(sketch_dir=None, fqbn=None):
    """Compile the sketch. Returns (success, combined stdout+stderr)."""
    sketch_dir = sketch_dir or config.SKETCH_DIR
    fqbn = fqbn or config.FQBN

    try:
        result = _run([config.ARDUINO_CLI, "compile", "--fqbn", fqbn, sketch_dir])
    except FileNotFoundError:
        return False, "arduino-cli not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "arduino-cli compile timed out"

    output = result.stdout + result.stderr
    return result.returncode == 0, output


def upload_sketch(port, sketch_dir=None, fqbn=None):
    """Upload the compiled sketch to `port`. Returns (success, combined output)."""
    sketch_dir = sketch_dir or config.SKETCH_DIR
    fqbn = fqbn or config.FQBN

    try:
        result = _run(
            [config.ARDUINO_CLI, "upload", "-p", port, "--fqbn", fqbn, sketch_dir]
        )
    except FileNotFoundError:
        return False, "arduino-cli not found on PATH"
    except subprocess.TimeoutExpired:
        return False, "arduino-cli upload timed out"

    output = result.stdout + result.stderr
    return result.returncode == 0, output
