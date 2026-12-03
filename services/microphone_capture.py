from __future__ import annotations

import logging
import platform
import shutil
import subprocess
from enum import Enum

LOGGER = logging.getLogger(__name__)


class MicrophoneCaptureState(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    UNKNOWN = "unknown"


def get_microphone_capture_state(
    timeout_seconds: float = 2.0,
) -> MicrophoneCaptureState:
    if platform.system().lower() != "linux":
        return MicrophoneCaptureState.UNKNOWN

    command = shutil.which("pactl")
    if command is None:
        LOGGER.warning(
            "Microphone capture detection unavailable: pactl is not installed"
        )
        return MicrophoneCaptureState.UNKNOWN

    try:
        result = subprocess.run(
            [command, "list", "source-outputs", "short"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout_seconds,
            check=False,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        LOGGER.warning("Microphone capture detection unavailable", exc_info=True)
        return MicrophoneCaptureState.UNKNOWN

    if result.returncode != 0:
        LOGGER.warning(
            "Microphone capture detection unavailable: pactl returned %s",
            result.returncode,
        )
        return MicrophoneCaptureState.UNKNOWN

    if result.stdout.strip():
        return MicrophoneCaptureState.ACTIVE
    return MicrophoneCaptureState.INACTIVE
