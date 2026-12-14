"""Resource limits and fixed paths (SPEC 8.2).

A request may *lower* a limit but never exceed the maximum. The defaults also define
the "default profile" that the warm pool prepares sandboxes for.
"""

from __future__ import annotations

from typing import Final

KiB: Final = 1024
MiB: Final = 1024 * 1024

# --- per-run limits: (default, minimum, maximum) -----------------------------
TIMEOUT_S_DEFAULT: Final = 10
TIMEOUT_S_MIN: Final = 1
TIMEOUT_S_MAX: Final = 60

MEMORY_MB_DEFAULT: Final = 256
MEMORY_MB_MIN: Final = 64
MEMORY_MB_MAX: Final = 1024

CPUS_DEFAULT: Final = 0.5
CPUS_MIN: Final = 0.1
CPUS_MAX: Final = 2.0

PIDS_DEFAULT: Final = 64
PIDS_MIN: Final = 16
PIDS_MAX: Final = 256

# --- data size limits ------------------------------------------------------------
OUTPUT_MAX_BYTES: Final = 1 * MiB  # stdout + stderr combined
CODE_MAX_BYTES: Final = 200 * KiB
INPUT_FILES_MAX_BYTES: Final = 10 * MiB
INPUT_FILES_MAX_COUNT: Final = 20
OUTPUT_FILES_MAX_BYTES: Final = 20 * MiB
OUTPUT_FILES_MAX_COUNT: Final = 20
PATH_MAX_CHARS: Final = 255
PATH_SEGMENT_MAX_CHARS: Final = 100

# --- sessions ----------------------------------------------------------------------
SESSION_IDLE_S_DEFAULT: Final = 600
SESSION_IDLE_S_MIN: Final = 30
SESSION_IDLE_S_MAX: Final = 1800
SESSION_MAX_LIFETIME_S: Final = 3600

# --- sandbox layout (inside the container) ------------------------------------------
SANDBOX_USER: Final = "65534:65534"  # "nobody": never run untrusted code as root
WORKSPACE_DIR: Final = "/workspace"
OUT_DIR: Final = "/workspace/out"
MAIN_FILE: Final = "main.py"
# tmpfs mounts: in-memory, size-capped, gone when the container is removed.
WORKSPACE_TMPFS: Final = "size=128m,mode=1777,nosuid,nodev"
TMP_TMPFS: Final = "size=64m,mode=1777,nosuid,nodev,noexec"
ULIMIT_NOFILE: Final = 256
ULIMIT_FSIZE_BYTES: Final = 50 * MiB
# The outer watchdog fires this many seconds after the inner `timeout` should have.
WATCHDOG_GRACE_S: Final = 5
