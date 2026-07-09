"""Timed serial read: open a port, capture output for a fixed duration, return it.

Used standalone in Phase 1 for verification, and later by the agent loop
as the "抓串口日志" step of the compile -> upload -> read -> judge cycle.
"""

import argparse
import time

import serial

import config


def read_serial(port, baud_rate=None, duration=None):
    """Read from `port` for `duration` seconds and return the captured text.

    Raises serial.SerialException if the port cannot be opened (e.g. it is
    already in use, or the board isn't there) -- callers decide how to
    surface that (agent phase: ask the user).
    """
    baud_rate = baud_rate or config.BAUD_RATE
    duration = duration if duration is not None else config.SERIAL_READ_DURATION

    chunks = []
    with serial.Serial(port, baud_rate, timeout=1) as ser:
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            data = ser.read(ser.in_waiting or 1)
            if data:
                chunks.append(data.decode("utf-8", errors="replace"))

    return "".join(chunks)


def main():
    parser = argparse.ArgumentParser(description="Read ESP32 serial output for a fixed duration.")
    parser.add_argument("--port", required=True, help="Serial port, e.g. COM5 or /dev/cu.usbserial-0001")
    parser.add_argument("--baud", type=int, default=config.BAUD_RATE)
    parser.add_argument("--duration", type=float, default=config.SERIAL_READ_DURATION)
    args = parser.parse_args()

    try:
        output = read_serial(args.port, args.baud, args.duration)
    except serial.SerialException as exc:
        print(f"FAIL: could not read {args.port}: {exc}")
        raise SystemExit(1)

    print(f"--- captured {len(output)} chars over {args.duration}s ---")
    print(output)


if __name__ == "__main__":
    main()
