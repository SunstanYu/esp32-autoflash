"""User-interaction touchpoints for hardware steps that need a human hand.

This board doesn't auto-reset between flash and run mode: entering
bootloader/download mode (before upload) and returning to run mode
(before reading serial) both require a physical button press on the
ESP32-S3. Phase 1 blocks on stdin for this. The agent (Phase 3) will
swap `confirm_mode_switch` for an `AskUserQuestion` call at the same
two touchpoints -- the call sites in phase1_verify.py mark exactly
where that swap needs to happen.
"""


def confirm_mode_switch(message):
    input(f"\n>>> {message}\n>>> 完成后按 Enter 继续...")
