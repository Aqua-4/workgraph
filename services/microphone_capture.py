from __future__ import annotations

import ctypes
import logging
import platform
import shutil
import subprocess
from enum import Enum

LOGGER = logging.getLogger(__name__)

_MACOS_CORE_AUDIO = "/System/Library/Frameworks/CoreAudio.framework/CoreAudio"
_AUDIO_SYSTEM_OBJECT = 1
_AUDIO_OBJECT_UNKNOWN = 0


class MicrophoneCaptureState(str, Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"
    UNKNOWN = "unknown"


def get_microphone_capture_state(
    timeout_seconds: float = 2.0,
) -> MicrophoneCaptureState:
    system = platform.system().lower()
    if system == "linux":
        return _linux_capture_state(timeout_seconds)
    if system == "darwin":
        return _macos_capture_state()
    return MicrophoneCaptureState.UNKNOWN


def _linux_capture_state(timeout_seconds: float) -> MicrophoneCaptureState:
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


def _fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "big")


class _AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("selector", ctypes.c_uint32),
        ("scope", ctypes.c_uint32),
        ("element", ctypes.c_uint32),
    ]


_SCOPE_GLOBAL = _fourcc("glob")
_SELECTOR_DEFAULT_INPUT_DEVICE = _fourcc("dIn ")
_SELECTOR_DEVICE_RUNNING_SOMEWHERE = _fourcc("gone")
_SELECTOR_PROCESS_OBJECT_LIST = _fourcc("prs#")
_SELECTOR_PROCESS_RUNNING_INPUT = _fourcc("piri")


class _CoreAudio:
    """Minimal CoreAudio property reader; raises OSError on any failure."""

    def __init__(self) -> None:
        library = ctypes.CDLL(_MACOS_CORE_AUDIO)
        address = ctypes.POINTER(_AudioObjectPropertyAddress)
        self._get_data = library.AudioObjectGetPropertyData
        self._get_data.restype = ctypes.c_int32
        self._get_data.argtypes = [
            ctypes.c_uint32,
            address,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        self._get_size = library.AudioObjectGetPropertyDataSize
        self._get_size.restype = ctypes.c_int32
        self._get_size.argtypes = [
            ctypes.c_uint32,
            address,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]

    @staticmethod
    def _address(selector: int) -> _AudioObjectPropertyAddress:
        return _AudioObjectPropertyAddress(selector, _SCOPE_GLOBAL, 0)

    def get_u32(self, object_id: int, selector: int) -> int:
        address = self._address(selector)
        value = ctypes.c_uint32(0)
        size = ctypes.c_uint32(ctypes.sizeof(value))
        status = self._get_data(
            object_id,
            ctypes.byref(address),
            0,
            None,
            ctypes.byref(size),
            ctypes.byref(value),
        )
        if status != 0:
            raise OSError(f"CoreAudio property read failed ({status})")
        return value.value

    def get_object_ids(self, object_id: int, selector: int) -> list[int]:
        address = self._address(selector)
        size = ctypes.c_uint32(0)
        status = self._get_size(
            object_id, ctypes.byref(address), 0, None, ctypes.byref(size)
        )
        if status != 0:
            raise OSError(f"CoreAudio property size read failed ({status})")
        count = size.value // ctypes.sizeof(ctypes.c_uint32)
        if count == 0:
            return []
        values = (ctypes.c_uint32 * count)()
        size = ctypes.c_uint32(count * ctypes.sizeof(ctypes.c_uint32))
        status = self._get_data(
            object_id,
            ctypes.byref(address),
            0,
            None,
            ctypes.byref(size),
            values,
        )
        if status != 0:
            raise OSError(f"CoreAudio property read failed ({status})")
        return list(values)[: size.value // ctypes.sizeof(ctypes.c_uint32)]


def _macos_process_input_active(audio: _CoreAudio) -> bool:
    """Per-process input state (macOS 14.2+); raises OSError when unsupported."""
    processes = audio.get_object_ids(
        _AUDIO_SYSTEM_OBJECT, _SELECTOR_PROCESS_OBJECT_LIST
    )
    return any(
        audio.get_u32(process, _SELECTOR_PROCESS_RUNNING_INPUT) for process in processes
    )


def _macos_default_input_active(audio: _CoreAudio) -> bool:
    """Whether the default input device is running; raises OSError on failure."""
    device = audio.get_u32(_AUDIO_SYSTEM_OBJECT, _SELECTOR_DEFAULT_INPUT_DEVICE)
    if device == _AUDIO_OBJECT_UNKNOWN:
        raise OSError("No default audio input device")
    return bool(audio.get_u32(device, _SELECTOR_DEVICE_RUNNING_SOMEWHERE))


def _macos_capture_state() -> MicrophoneCaptureState:
    try:
        audio = _CoreAudio()
    except (OSError, AttributeError):
        LOGGER.warning("Microphone capture detection unavailable", exc_info=True)
        return MicrophoneCaptureState.UNKNOWN

    try:
        active = _macos_process_input_active(audio)
    except OSError:
        LOGGER.debug("CoreAudio process input state unavailable", exc_info=True)
    else:
        return (
            MicrophoneCaptureState.ACTIVE if active else MicrophoneCaptureState.INACTIVE
        )

    try:
        active = _macos_default_input_active(audio)
    except OSError:
        LOGGER.warning("Microphone capture detection unavailable", exc_info=True)
        return MicrophoneCaptureState.UNKNOWN
    return MicrophoneCaptureState.ACTIVE if active else MicrophoneCaptureState.INACTIVE
