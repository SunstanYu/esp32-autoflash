"""Single-use marker files that gate flash/run mode transitions.

hooks.py's PreToolUse guard requires the matching marker before it lets
an upload or read_serial Bash call through, and deletes it immediately
after (so every single upload/read needs a fresh confirmation, not just
the first one). The agent must always ask the user via AskUserQuestion
first -- this script is what it runs after getting a "done" answer.
"""

import sys

import config

MARKERS = {
    "flash": config.MODE_FLASH_MARKER,
    "run": config.MODE_RUN_MARKER,
}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in MARKERS:
        print("usage: python mode_confirm.py {flash|run}")
        raise SystemExit(1)

    open(MARKERS[sys.argv[1]], "w").close()
    print(f"OK: {sys.argv[1]} mode confirmed")


if __name__ == "__main__":
    main()
