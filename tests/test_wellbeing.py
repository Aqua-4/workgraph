import json
import sqlite3
import subprocess
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from collector.git_tracker import GitActivity
from collector.idle_tracker import IdleState
from main import load_settings
from services.collector_service import CollectorService, CollectorSettings
from services.microphone_capture import (
    MicrophoneCaptureState,
    get_microphone_capture_state,
)
from services.wellbeing import WellbeingPrompt, WellbeingService, WellbeingSettings
from services.wellbeing_delivery import (
    WellbeingDelivery,
    read_control_commands,
    send_control_command,
)
from services.wellbeing_ui import TkWellbeingUI
from workgraph.models import ActiveWindow, ActivitySession


def test_breaks_snooze_and_unavailable_idle() -> None:
    notifications: list[str] = []
    settings = WellbeingSettings(
        break_reminders_enabled=True,
        break_work_minutes=1,
        break_idle_minutes=1,
        break_snooze_minutes=1,
    )
    service = WellbeingService(settings, notifications.append, lambda text: None)
    now = datetime(2026, 11, 15, 10)
    service.update(0, now, 0, True, False)
    service.update(30, now + timedelta(seconds=30), 0, True, False)
    service.update(60, now + timedelta(seconds=60), 0, False, False)
    assert len(notifications) == 1
    service.update(90, now + timedelta(seconds=90), 0, True, False)
    service.update(120, now + timedelta(seconds=120), 0, True, False)
    assert len(notifications) == 2
    service.update(150, now + timedelta(seconds=150), 60, True, True)
    assert service.work_seconds == 150
    service.update(180, now + timedelta(seconds=180), 0, True, False)
    assert len(notifications) == 3
    service.update(240, now + timedelta(seconds=240), 0, True, False)
    assert len(notifications) == 4
    service.snooze()
    service.update(300, now + timedelta(seconds=300), 0, True, False)
    assert len(notifications) == 5
    service.take_break()
    assert service.work_seconds == 0


def test_time_announcements_respect_activity_and_hours() -> None:
    spoken: list[str] = []
    settings = WellbeingSettings(time_announcements_enabled=True)
    service = WellbeingService(settings, lambda text: None, spoken.append)
    now = datetime(2026, 11, 15, 9, 29, 55)
    service.update(0, now, 0, True, False)
    service.update(5, now + timedelta(seconds=5), 0, True, False)
    service.update(10, now + timedelta(seconds=10), 0, True, False)
    assert spoken == ["It's 9:30 AM."]
    service.update(20, datetime(2026, 11, 15, 9, 59, 55), 0, True, False)
    service.update(25, datetime(2026, 11, 15, 10), 300, True, True)
    assert len(spoken) == 1
    service.update(35, datetime(2026, 11, 15, 17, 59, 55), 0, True, False)
    service.update(40, datetime(2026, 11, 15, 18), 0, True, False)
    assert len(spoken) == 1


def test_hourly_time_announcements_use_sixty_minute_boundaries() -> None:
    spoken: list[str] = []
    service = WellbeingService(
        WellbeingSettings(
            time_announcements_enabled=True,
            time_announcement_interval_minutes=60,
        ),
        lambda text: None,
        spoken.append,
    )
    now = datetime(2026, 11, 15, 9, 59, 55)
    service.update(0, now, 0, True, False)
    service.update(5, now + timedelta(seconds=5), 0, True, False)
    assert spoken == ["It's 10:00 AM."]


def test_time_announcements_continue_when_idle_detection_is_unavailable() -> None:
    spoken: list[str] = []
    service = WellbeingService(
        WellbeingSettings(time_announcements_enabled=True),
        lambda text: None,
        spoken.append,
    )
    now = datetime(2026, 11, 15, 9, 29, 55)
    service.update(0, now, 0, False, False)
    service.update(5, now + timedelta(seconds=5), 0, False, False)
    assert spoken == ["It's 9:30 AM."]


def test_microphone_capture_detector_states() -> None:
    active = subprocess.CompletedProcess(
        [], 0, stdout="41\talsa_input.active\n", stderr=""
    )
    inactive = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="failed")

    with (
        patch("services.microphone_capture.platform.system", return_value="Linux"),
        patch(
            "services.microphone_capture.shutil.which", return_value="/usr/bin/pactl"
        ),
        patch("services.microphone_capture.subprocess.run", return_value=active),
    ):
        assert get_microphone_capture_state() == MicrophoneCaptureState.ACTIVE

    with (
        patch("services.microphone_capture.platform.system", return_value="Linux"),
        patch(
            "services.microphone_capture.shutil.which", return_value="/usr/bin/pactl"
        ),
        patch("services.microphone_capture.subprocess.run", return_value=inactive),
    ):
        assert get_microphone_capture_state() == MicrophoneCaptureState.INACTIVE

    with (
        patch("services.microphone_capture.platform.system", return_value="Linux"),
        patch(
            "services.microphone_capture.shutil.which", return_value="/usr/bin/pactl"
        ),
        patch("services.microphone_capture.subprocess.run", return_value=failed),
    ):
        assert get_microphone_capture_state() == MicrophoneCaptureState.UNKNOWN

    with (
        patch("services.microphone_capture.platform.system", return_value="Linux"),
        patch("services.microphone_capture.shutil.which", return_value=None),
    ):
        assert get_microphone_capture_state() == MicrophoneCaptureState.UNKNOWN


class _FakeCoreAudio:
    def __init__(
        self,
        processes: list[int] | OSError,
        running_input: dict[int, int] | None = None,
        default_device: int | OSError = 7,
        device_running: int = 0,
    ) -> None:
        self.processes = processes
        self.running_input = running_input or {}
        self.default_device = default_device
        self.device_running = device_running

    def get_object_ids(self, object_id: int, selector: int) -> list[int]:
        if isinstance(self.processes, OSError):
            raise self.processes
        return self.processes

    def get_u32(self, object_id: int, selector: int) -> int:
        if selector == _fourcc("piri"):
            return self.running_input.get(object_id, 0)
        if selector == _fourcc("dIn "):
            if isinstance(self.default_device, OSError):
                raise self.default_device
            return self.default_device
        if selector == _fourcc("gone"):
            return self.device_running
        raise AssertionError(f"unexpected selector {selector}")


def _fourcc(code: str) -> int:
    return int.from_bytes(code.encode("ascii"), "big")


def _macos_capture_state_for(audio: object) -> MicrophoneCaptureState:
    with (
        patch("services.microphone_capture.platform.system", return_value="Darwin"),
        patch("services.microphone_capture._CoreAudio", return_value=audio),
    ):
        return get_microphone_capture_state()


def test_macos_microphone_capture_states() -> None:
    # Process API: any process running input is ACTIVE.
    assert (
        _macos_capture_state_for(_FakeCoreAudio([10, 11], {11: 1}))
        == MicrophoneCaptureState.ACTIVE
    )
    # Process API: processes present but none capturing is INACTIVE, even if the
    # default device is running (e.g. playback through a headset).
    assert (
        _macos_capture_state_for(_FakeCoreAudio([10], {10: 0}, device_running=1))
        == MicrophoneCaptureState.INACTIVE
    )
    assert (
        _macos_capture_state_for(_FakeCoreAudio([])) == MicrophoneCaptureState.INACTIVE
    )

    # Process API unavailable: fall back to the default input device.
    unsupported = OSError("unsupported")
    assert (
        _macos_capture_state_for(_FakeCoreAudio(unsupported, device_running=1))
        == MicrophoneCaptureState.ACTIVE
    )
    assert (
        _macos_capture_state_for(_FakeCoreAudio(unsupported, device_running=0))
        == MicrophoneCaptureState.INACTIVE
    )

    # No usable data anywhere is UNKNOWN.
    assert (
        _macos_capture_state_for(_FakeCoreAudio(unsupported, default_device=0))
        == MicrophoneCaptureState.UNKNOWN
    )
    assert (
        _macos_capture_state_for(
            _FakeCoreAudio(unsupported, default_device=OSError("failed"))
        )
        == MicrophoneCaptureState.UNKNOWN
    )

    # CoreAudio cannot be loaded.
    with (
        patch("services.microphone_capture.platform.system", return_value="Darwin"),
        patch(
            "services.microphone_capture._CoreAudio",
            side_effect=OSError("no CoreAudio"),
        ),
    ):
        assert get_microphone_capture_state() == MicrophoneCaptureState.UNKNOWN


def test_unsupported_platform_microphone_capture_is_unknown() -> None:
    with patch("services.microphone_capture.platform.system", return_value="Windows"):
        assert get_microphone_capture_state() == MicrophoneCaptureState.UNKNOWN


def test_macos_chime_uses_afplay() -> None:
    delivery = WellbeingDelivery()
    result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with (
        patch("services.wellbeing_delivery.platform.system", return_value="Darwin"),
        patch(
            "services.wellbeing_delivery.shutil.which",
            side_effect=lambda name: "/usr/bin/afplay" if name == "afplay" else None,
        ),
        patch("services.wellbeing_delivery.subprocess.run", return_value=result) as run,
    ):
        delivery._play_chime()

    command = run.call_args.args[0]
    assert command[0] == "/usr/bin/afplay"
    assert command[1].endswith("hourly_chime.wav")


def test_time_announcement_routing_by_capture_state() -> None:
    class DummyDelivery:
        def __init__(self) -> None:
            self.speech: list[str] = []
            self.chimes = 0
            self.notifications: list[tuple[str, str]] = []

        def speak(self, message: str) -> None:
            self.speech.append(message)

        def play_chime(self) -> None:
            self.chimes += 1

        def notify_reminder(self, title: str, message: str) -> None:
            self.notifications.append((title, message))

    class DummyCollector:
        def __init__(self, output: str) -> None:
            self.settings = type("Settings", (), {})()
            self.settings.wellbeing = WellbeingSettings(
                time_announcements_enabled=True,
                time_announcement_output=output,
            )
            self.wellbeing_delivery = DummyDelivery()

    for output in ("speech", "chime"):
        collector = DummyCollector(output)
        with patch(
            "services.collector_service.get_microphone_capture_state",
            return_value=MicrophoneCaptureState.INACTIVE,
        ):
            CollectorService._announce_time(collector, "It's 10:00 AM.")
        if output == "speech":
            assert collector.wellbeing_delivery.speech == ["It's 10:00 AM."]
            assert collector.wellbeing_delivery.chimes == 0
        else:
            assert collector.wellbeing_delivery.speech == []
            assert collector.wellbeing_delivery.chimes == 1
        assert collector.wellbeing_delivery.notifications == []

    for capture_state in (
        MicrophoneCaptureState.ACTIVE,
        MicrophoneCaptureState.UNKNOWN,
    ):
        collector = DummyCollector("chime")
        with patch(
            "services.collector_service.get_microphone_capture_state",
            return_value=capture_state,
        ):
            CollectorService._announce_time(collector, "It's 10:00 AM.")
        assert collector.wellbeing_delivery.speech == []
        assert collector.wellbeing_delivery.chimes == 0
        assert collector.wellbeing_delivery.notifications == [
            ("Time announcement", "It's 10:00 AM.")
        ]


def test_bundled_chime_asset_properties() -> None:
    path = Path("services/assets/hourly_chime.wav")
    with wave.open(str(path), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getcomptype() == "NONE"
        assert 0.100 <= wav.getnframes() / wav.getframerate() <= 0.200
        frames = wav.readframes(wav.getnframes())

    samples = [
        int.from_bytes(frames[index : index + 2], "little", signed=True)
        for index in range(0, len(frames), 2)
    ]
    peak_ratio = max(abs(sample) for sample in samples) / 32767
    assert 0.10 <= peak_ratio <= 0.20


def test_sleep_gap_does_not_count_as_work_or_announce() -> None:
    notifications: list[str] = []
    spoken: list[str] = []
    settings = WellbeingSettings(
        break_reminders_enabled=True,
        break_work_minutes=1,
        time_announcements_enabled=True,
    )
    service = WellbeingService(settings, notifications.append, spoken.append)
    service.update(0, datetime(2026, 11, 15, 9), 0, True, False)
    service.update(3600, datetime(2026, 11, 15, 10), 0, True, False)
    assert service.work_seconds == 0
    assert not notifications
    assert not spoken


def test_locked_screen_does_not_pause_or_reset_break_timer() -> None:
    settings = WellbeingSettings(
        break_reminders_enabled=True,
        break_work_minutes=2,
        break_idle_minutes=1,
    )
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    now = datetime(2026, 11, 15, 10)
    service.update(0, now, 0, True, False)
    service.update(30, now + timedelta(seconds=30), 0, True, False)
    service.update(60, now + timedelta(seconds=60), 0, False, True, True)
    assert service.work_seconds == 60
    service.update(120, now + timedelta(seconds=120), 0, False, True, True)
    assert service.work_seconds == 120


def test_control_commands_are_consumed_once(tmp_path: Path) -> None:
    log_path = str(tmp_path / "workgraph.log")
    send_control_command(log_path, "snooze")
    assert read_control_commands(log_path) == ["snooze"]
    assert read_control_commands(log_path) == []
    with pytest.raises(ValueError):
        send_control_command(log_path, "unknown")


def test_linux_notification_actions_and_fallback() -> None:
    delivery = WellbeingDelivery()
    result = subprocess.CompletedProcess([], 0, stdout="snooze\n", stderr="")
    with (
        patch("services.wellbeing_delivery.platform.system", return_value="Linux"),
        patch("services.wellbeing_delivery.shutil.which", return_value="notify-send"),
        patch("services.wellbeing_delivery.subprocess.run", return_value=result),
    ):
        delivery._notify("Stretch")
    assert delivery.read_actions() == ["snooze"]

    failed = subprocess.CompletedProcess([], 1, stdout="", stderr="unsupported")
    fallback = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with (
        patch("services.wellbeing_delivery.platform.system", return_value="Linux"),
        patch("services.wellbeing_delivery.shutil.which", return_value="notify-send"),
        patch(
            "services.wellbeing_delivery.subprocess.run", side_effect=[failed, fallback]
        ) as run,
    ):
        delivery._notify("Stretch")
    assert run.call_count == 2
    assert "--action=snooze=Snooze" not in run.call_args.args[0]


def test_macos_reminder_notification_fallback() -> None:
    delivery = WellbeingDelivery()
    result = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with (
        patch("services.wellbeing_delivery.platform.system", return_value="Darwin"),
        patch(
            "services.wellbeing_delivery.shutil.which",
            return_value="/usr/bin/osascript",
        ),
        patch("services.wellbeing_delivery.subprocess.run", return_value=result) as run,
    ):
        delivery._notify_reminder("Stay hydrated", "Take a few sips of water.")

    args = run.call_args.args[0]
    assert args[0] == "/usr/bin/osascript"
    assert args[-2:] == ["Stay hydrated", "Take a few sips of water."]


def test_invalid_wellbeing_settings_rejected() -> None:
    with pytest.raises(ValidationError):
        WellbeingSettings(break_work_minutes=0)
    with pytest.raises(ValidationError):
        WellbeingSettings(time_announcement_interval_minutes=1441)
    with pytest.raises(ValidationError):
        WellbeingSettings(time_announcement_output="beep")
    with pytest.raises(ValidationError):
        WellbeingSettings(idle_check_minutes=0)
    with pytest.raises(ValidationError):
        WellbeingSettings(workout_exercises=({"name": "No prescription"},))


def test_new_wellbeing_settings_defaults() -> None:
    settings = WellbeingSettings()
    assert not settings.idle_check_enabled
    assert settings.idle_check_minutes == 10
    assert settings.idle_check_snooze_minutes == 5
    assert not settings.workout_reminders_enabled
    assert settings.workout_interval_minutes == 90
    assert settings.workout_snooze_minutes == 15
    assert not settings.water_reminders_enabled
    assert settings.water_interval_minutes == 60
    assert settings.water_snooze_minutes == 15
    assert settings.wellbeing_start_time.isoformat() == "09:00:00"
    assert settings.wellbeing_end_time.isoformat() == "17:00:00"
    assert len(settings.workout_exercises) == 4


def test_exercise_mapping_and_legacy_settings_define_units_without_targets() -> None:
    mapped = WellbeingSettings(
        workout_exercises={"Push-ups": "reps", "Plank": "duration_seconds"}
    )
    legacy = WellbeingSettings(workout_exercises=({"name": "Push-ups", "reps": 10},))
    assert [
        (exercise.name, exercise.unit) for exercise in mapped.workout_exercises
    ] == [
        ("Push-ups", "reps"),
        ("Plank", "duration_seconds"),
    ]
    assert legacy.workout_exercises[0].unit == "reps"
    assert not hasattr(legacy.workout_exercises[0], "reps")
    with pytest.raises(ValidationError):
        WellbeingSettings(workout_exercises={"Plank": "minutes"})


def test_idle_check_requires_available_idle_measurement() -> None:
    settings = WellbeingSettings(idle_check_enabled=True, idle_check_minutes=10)
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    now = datetime(2026, 11, 15, 10)

    assert service.next_prompt(0, now, 600, False) is None
    prompt = service.next_prompt(5, now, 600, True)
    assert prompt is not None
    assert prompt.kind == "idle"

    assert service.apply_action("idle_working", 5, now)
    assert service.next_prompt(6, now, 600, True) is None
    assert service.next_prompt(305, now, 600, True) is not None


def test_workout_timer_runs_through_os_idle_and_actions_reset_it() -> None:
    settings = WellbeingSettings(
        workout_reminders_enabled=True, workout_interval_minutes=1
    )
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    now = datetime(2026, 11, 15, 10)

    assert service.next_prompt(0, now, 0, True) is None
    prompt = service.next_prompt(60, now, 3600, True)
    assert prompt is not None
    assert prompt.kind == "workout"
    assert len(prompt.exercises) == 4
    assert not service.apply_action("workout_complete", 60, now)
    assert not service.apply_action(
        "workout_complete", 60, now, exercise_name="Push-ups"
    )
    assert service.apply_action(
        "workout_complete", 60, now, exercise_name="Push-ups", workout_amount=12
    )
    assert service.next_prompt(119, now, 3600, True) is None
    assert service.next_prompt(120, now, 3600, True) is not None


def test_legacy_idle_break_does_not_reset_scheduled_workout() -> None:
    settings = WellbeingSettings(
        break_reminders_enabled=True,
        break_idle_minutes=1,
        workout_reminders_enabled=True,
        workout_interval_minutes=1,
    )
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    now = datetime(2026, 11, 15, 10)
    service.next_prompt(0, now, 60, True)
    service.update_break_reminders(0, 60, True, True)
    service.update_break_reminders(60, 60, True, True)

    prompt = service.next_prompt(60, now, 60, True)
    assert prompt is not None and prompt.kind == "workout"


def test_due_prompts_are_prioritized_and_snoozes_recur() -> None:
    settings = WellbeingSettings(
        workout_reminders_enabled=True,
        workout_interval_minutes=1,
        workout_snooze_minutes=1,
        water_reminders_enabled=True,
        water_interval_minutes=1,
        water_snooze_minutes=1,
    )
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    now = datetime(2026, 11, 15, 10)
    service.next_prompt(0, now, 0, True)

    prompt = service.next_prompt(60, now, 0, True)
    assert prompt is not None and prompt.kind == "water"
    assert service.apply_action("water_snooze", 60, now)
    prompt = service.next_prompt(60, now, 0, True)
    assert prompt is not None and prompt.kind == "workout"
    assert service.apply_action("workout_snooze", 60, now)
    assert service.next_prompt(119, now, 0, True) is None
    prompt = service.next_prompt(120, now, 0, True)
    assert prompt is not None and prompt.kind == "water"


def test_selected_water_snooze_controls_next_deadline() -> None:
    service = WellbeingService(
        WellbeingSettings(water_reminders_enabled=True, water_interval_minutes=1),
        lambda text: None,
        lambda text: None,
    )
    now = datetime(2026, 11, 15, 10)
    service.next_prompts(0, now, 0, True)
    service.next_prompts(60, now, 0, True)

    assert not service.apply_action("water_snooze", 60, now, snooze_minutes=0)
    assert service.apply_action("water_snooze", 60, now, snooze_minutes=20)
    assert service.next_prompts(1259, now, 0, True) == ()
    assert service.next_prompts(1260, now, 0, True)[0].kind == "water"


@pytest.mark.parametrize("kind", ["idle", "workout"])
def test_selected_snooze_controls_other_reminder_deadlines(kind: str) -> None:
    service = WellbeingService(
        WellbeingSettings(
            idle_check_enabled=kind == "idle",
            idle_check_minutes=1,
            workout_reminders_enabled=kind == "workout",
            workout_interval_minutes=1,
        ),
        lambda text: None,
        lambda text: None,
    )
    now = datetime(2026, 11, 15, 10)
    service.next_prompts(0, now, 0, True)
    assert service.next_prompts(60, now, 60, True)[0].kind == kind
    assert service.apply_action(f"{kind}_snooze", 60, now, snooze_minutes=30)
    assert service.next_prompts(1859, now, 60, True) == ()
    assert service.next_prompts(1860, now, 60, True)[0].kind == kind


def test_due_prompts_and_actions_are_independent_without_idle_detection() -> None:
    settings = WellbeingSettings(
        break_reminders_enabled=True,
        break_work_minutes=1,
        workout_reminders_enabled=True,
        workout_interval_minutes=1,
        water_reminders_enabled=True,
        water_interval_minutes=1,
        idle_check_enabled=True,
        idle_check_minutes=1,
    )
    notifications: list[str] = []
    service = WellbeingService(settings, notifications.append, lambda text: None)
    now = datetime(2026, 11, 15, 10)
    assert service.next_prompts(0, now, 0, False) == ()
    service.update_break_reminders(0, 0, False, False)
    service.update_break_reminders(60, 0, False, False)
    prompts = service.next_prompts(60, now, 60, False)
    assert {prompt.kind for prompt in prompts} == {"water", "workout"}
    assert len(notifications) == 1

    service.take_break()
    assert service.apply_action("workout_snooze", 60, now)
    assert service.prompt_for_action("water_snooze") is not None
    assert service.apply_action("water_snooze", 60, now)
    assert service.next_prompts(61, now, 0, False) == ()


def test_water_complete_resets_deadline_to_interval() -> None:
    service = WellbeingService(
        WellbeingSettings(
            water_reminders_enabled=True,
            water_interval_minutes=10,
            water_snooze_minutes=1,
        ),
        lambda text: None,
        lambda text: None,
    )
    now = datetime(2026, 11, 15, 10)
    service.next_prompt(0, now, 0, True)
    prompt = service.next_prompt(600, now, 0, True)
    assert prompt is not None and prompt.kind == "water"

    assert service.apply_action("water_complete", 600, now)
    assert service.next_prompt(1199, now, 0, True) is None
    prompt = service.next_prompt(1200, now, 0, True)
    assert prompt is not None and prompt.kind == "water"


def test_break_action_does_not_reset_workout_deadline() -> None:
    service = WellbeingService(
        WellbeingSettings(workout_reminders_enabled=True, workout_interval_minutes=1),
        lambda text: None,
        lambda text: None,
    )
    now = datetime(2026, 11, 15, 10)
    service.next_prompts(0, now, 0, False)
    service.take_break()
    assert [prompt.kind for prompt in service.next_prompts(60, now, 0, False)] == [
        "workout"
    ]


def test_scheduled_reminders_defer_until_wellbeing_hours() -> None:
    settings = WellbeingSettings(
        water_reminders_enabled=True,
        water_interval_minutes=1,
        wellbeing_start_time="09:00",
        wellbeing_end_time="17:00",
    )
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    service.next_prompt(0, datetime(2026, 11, 15, 8), 0, True)

    assert service.next_prompt(60, datetime(2026, 11, 15, 8, 1), 0, True) is None
    prompt = service.next_prompt(61, datetime(2026, 11, 15, 9), 0, True)
    assert prompt is not None and prompt.kind == "water"
    assert service.apply_action("water_snooze", 61, datetime(2026, 11, 15, 9))
    assert service.next_prompt(62, datetime(2026, 11, 15, 17), 0, True) is None


def test_wellbeing_ui_hands_actions_off_and_ignores_close() -> None:
    ui = object.__new__(TkWellbeingUI)
    ui.action_queue = Queue(maxsize=1)
    ui._windows = {}
    ui._selected_exercises = {}

    assert ui._ignore_close() == "break"
    assert ui._submit_action("water_snooze")
    assert ui.action_queue.get_nowait() == ("water_snooze", None)

    ui.action_queue.put_nowait(("idle_break", None))
    assert not ui._submit_action("workout_snooze")


def test_water_popup_offers_snooze_and_completion() -> None:
    window = MagicMock()
    with (
        patch("tkinter.Toplevel", return_value=window),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label"),
        patch("tkinter.ttk.Button") as button,
    ):
        actions: Queue[tuple[str, str | int | None]] = Queue(maxsize=2)
        ui = TkWellbeingUI(MagicMock(), actions, WellbeingSettings())
        ui.show(WellbeingPrompt("water", "Stay hydrated", "Take a few sips."))

    window.protocol.assert_called_once_with("WM_DELETE_WINDOW", ui._ignore_close)
    window.bind.assert_any_call("<Escape>", ui._ignore_close)
    assert ui._ignore_close() == "break"
    assert button.call_count == 5
    assert [call.kwargs["text"] for call in button.call_args_list] == [
        "Completed",
        "+5 min",
        "+10 min",
        "+20 min",
        "+30 min",
    ]
    button.call_args_list[0].kwargs["command"]()
    assert actions.get_nowait() == ("water_complete", None)


@pytest.mark.parametrize(
    ("button_index", "label", "action", "value"),
    [(0, "Break taken", "break_taken", None), (1, "+5 min", "break_snooze", 5)],
)
def test_break_popup_buttons_submit_actions(
    button_index: int, label: str, action: str, value: int | None
) -> None:
    window = MagicMock()
    with (
        patch("tkinter.Toplevel", return_value=window),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label"),
        patch("tkinter.ttk.Button") as button,
    ):
        actions: Queue[tuple[str, str | int | None]] = Queue()
        ui = TkWellbeingUI(MagicMock(), actions, WellbeingSettings())
        ui.show(WellbeingPrompt("break", "Time for a break", "Stretch"))

    assert button.call_args_list[button_index].kwargs["text"] == label
    button.call_args_list[button_index].kwargs["command"]()
    assert actions.get_nowait() == (action, value)
    window.destroy.assert_called_once()


@pytest.mark.parametrize("kind", ["break", "idle", "workout", "water"])
@pytest.mark.parametrize("minutes", [5, 10, 20, 30])
def test_popup_snooze_choices_submit_selected_interval(kind: str, minutes: int) -> None:
    with (
        patch("tkinter.Toplevel", return_value=MagicMock()),
        patch("tkinter.StringVar", return_value=MagicMock()),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label"),
        patch("tkinter.ttk.Button") as button,
        patch("tkinter.ttk.Radiobutton"),
    ):
        actions: Queue[tuple[str, str | int | None]] = Queue()
        ui = TkWellbeingUI(MagicMock(), actions, WellbeingSettings())
        ui.show(WellbeingPrompt(kind, "Reminder", "Message"))

    selected = next(
        call
        for call in button.call_args_list
        if call.kwargs["text"] == f"+{minutes} min"
    )
    selected.kwargs["command"]()
    assert actions.get_nowait() == (f"{kind}_snooze", minutes)


def test_workout_popup_shows_best_and_validates_entered_amount() -> None:
    class FakeStringVar:
        def __init__(self, value: str = "") -> None:
            self.value = value

        def get(self) -> str:
            return self.value

        def set(self, value: str) -> None:
            self.value = value

    settings = WellbeingSettings(
        workout_exercises={"Push-ups": "reps", "Plank": "duration_seconds"}
    )
    actions = Queue()
    window = MagicMock()
    with (
        patch("tkinter.Toplevel", return_value=window),
        patch("tkinter.StringVar", side_effect=FakeStringVar),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label") as label,
        patch("tkinter.ttk.Button") as button,
        patch("tkinter.ttk.Combobox") as combobox,
        patch("tkinter.ttk.Entry"),
    ):
        ui = TkWellbeingUI(
            MagicMock(),
            actions,
            settings,
            lambda: {"Push-ups": {"reps": 12}, "Plank": {"duration_seconds": 45}},
        )
        ui.show(
            WellbeingPrompt("workout", "Workout", "Move", settings.workout_exercises)
        )

    best_label = label.return_value
    best_label.configure.assert_any_call(text="Best: 12 reps")
    complete = next(
        call.kwargs["command"]
        for call in button.call_args_list
        if call.kwargs["text"] == "Workout complete"
    )
    complete()
    assert actions.empty()
    assert ui._workout_error.get() == "Enter a positive whole number."
    window.destroy.assert_not_called()

    ui._selected_exercises["workout"].set("Plank")
    combobox.return_value.bind.call_args.args[1](None)
    best_label.configure.assert_any_call(text="Best: 45 seconds")
    ui._workout_amount.set("55")
    complete()
    assert actions.get_nowait() == ("workout_complete", ("Plank", 55))
    window.destroy.assert_called_once()


def test_wellbeing_windows_are_independent_and_nonmodal() -> None:
    water_window = MagicMock()
    workout_window = MagicMock()
    with (
        patch("tkinter.Toplevel", side_effect=[water_window, workout_window]),
        patch("tkinter.StringVar", return_value=MagicMock()),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label"),
        patch("tkinter.ttk.Button"),
        patch("tkinter.ttk.Radiobutton"),
    ):
        ui = TkWellbeingUI(MagicMock(), Queue(), WellbeingSettings())
        ui.show(WellbeingPrompt("water", "Water", "Drink water"))
        ui.show(WellbeingPrompt("workout", "Workout", "Move"))
        assert set(ui._windows) == {"water", "workout"}
        water_window.grab_set.assert_not_called()
        workout_window.grab_set.assert_not_called()
        assert ui._submit_action("workout_snooze")
        workout_window.destroy.assert_called_once()
        water_window.destroy.assert_not_called()
        assert set(ui._windows) == {"water"}
        ui.close()
        water_window.destroy.assert_called_once()


def test_speech_process_failure_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    delivery = WellbeingDelivery()
    with patch("services.wellbeing_delivery.subprocess.Popen", side_effect=OSError):
        delivery._speak("It is noon")
    assert "Could not start speech engine" in caplog.text
    assert not delivery._speaking
    delivery.close()


def test_startup_speech_failure_signals_error() -> None:
    delivery = WellbeingDelivery()
    with (
        patch("services.wellbeing_delivery.subprocess.Popen", side_effect=OSError),
        patch("services.wellbeing_delivery.error_beep") as beep,
    ):
        delivery._speak("WorkGraph started", error_on_failure=True)
    beep.assert_called_once()
    assert delivery.startup_speech_status == "Failed"


def test_startup_speech_success_is_reported() -> None:
    delivery = WellbeingDelivery()
    process = MagicMock(returncode=0)
    process.communicate.return_value = ("", "")
    with patch("services.wellbeing_delivery.subprocess.Popen", return_value=process):
        delivery._speak("WorkGraph started", error_on_failure=True)
    assert delivery.startup_speech_status == "Completed"
    delivery.close()


def test_error_beep_uses_terminal_fallback() -> None:
    from services.wellbeing_delivery import error_beep

    with (
        patch("services.wellbeing_delivery.platform.system", return_value="Linux"),
        patch("services.wellbeing_delivery.shutil.which", return_value=None),
        patch("services.wellbeing_delivery.sys.stderr") as stderr,
    ):
        error_beep()
    stderr.write.assert_called_once_with("\a")
    stderr.flush.assert_called_once()


@pytest.mark.parametrize("sample_fails", [False, True])
def test_collector_announces_only_after_successful_first_sample(
    tmp_path: Path, sample_fails: bool
) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )

    def collect() -> None:
        collector._running = False
        if sample_fails:
            raise RuntimeError("sampling failed")

    with (
        patch.object(collector, "collect_once", side_effect=collect),
        patch.object(collector.wellbeing_delivery, "speak") as speak,
        patch.object(collector, "_run_tk_loop", side_effect=RuntimeError("no display")),
        patch("services.collector_service.signal.signal"),
        patch("services.collector_service.time.sleep"),
    ):
        if sample_fails:
            with pytest.raises(RuntimeError, match="sampling failed"):
                collector.run_forever()
            speak.assert_not_called()
        else:
            collector.run_forever()
            speak.assert_called_once_with(
                "WorkGraph collector started.", error_on_failure=True
            )


@pytest.mark.parametrize(
    ("hour", "greeting"),
    [
        (4, "Good evening"),
        (5, "Good morning"),
        (11, "Good morning"),
        (12, "Good afternoon"),
        (16, "Good afternoon"),
        (17, "Good evening"),
    ],
)
def test_startup_greeting_uses_local_time(hour: int, greeting: str) -> None:
    window = MagicMock()
    with (
        patch("tkinter.Toplevel", return_value=window),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label") as label,
        patch("tkinter.ttk.Button") as button,
    ):
        ui = TkWellbeingUI(MagicMock(), Queue(), WellbeingSettings())
        ui.show_greeting(hour)

    assert label.call_args_list[0].kwargs["text"] == f"{greeting}!"
    button.call_args.kwargs["command"]()
    window.destroy.assert_called_once()


def test_startup_greeting_displays_service_statuses() -> None:
    with (
        patch("tkinter.Toplevel", return_value=MagicMock()),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label") as label,
        patch("tkinter.ttk.Button"),
    ):
        ui = TkWellbeingUI(MagicMock(), Queue(), WellbeingSettings())
        ui.show_greeting(
            9,
            lambda: [
                ("Collector", "Running"),
                ("Idle detection", "Unavailable"),
                ("Water reminders", "Disabled"),
            ],
        )

    texts = [
        call.kwargs["text"] for call in label.return_value.configure.call_args_list
    ]
    assert "\u2713  Collector" in texts
    assert "\u2717  Idle detection" in texts
    assert "Unavailable" in texts
    assert "\u2717  Water reminders" in texts
    assert "Disabled" in texts


def test_startup_greeting_refreshes_statuses() -> None:
    window = MagicMock()
    statuses = MagicMock(
        side_effect=[
            [("Dashboard", "Not detected")],
            [("Dashboard", "Process running")],
            [("Dashboard", "Process running")],
        ]
    )
    with (
        patch("tkinter.Toplevel", return_value=window),
        patch("tkinter.ttk.Frame", return_value=MagicMock()),
        patch("tkinter.ttk.Label") as label,
        patch("tkinter.ttk.Button"),
    ):
        ui = TkWellbeingUI(MagicMock(), Queue(), WellbeingSettings())
        ui.show_greeting(9, statuses)
        window.after.call_args.args[1]()
    texts = [
        call.kwargs["text"] for call in label.return_value.configure.call_args_list
    ]
    assert "\u2713  Dashboard" in texts
    assert "Process running" in texts


def test_greeting_detects_only_workgraph_processes(tmp_path: Path) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )

    def process(args: list[str], cwd: str) -> MagicMock:
        return MagicMock(
            info={"name": "python", "cmdline": args, "cwd": cwd, "status": "running"}
        )

    try:
        unrelated = process(["python", "other.py", "--web"], str(Path.cwd()))
        other_workspace = process(
            ["python", "main.py", "sync", "daemon"], str(tmp_path)
        )
        dashboard = process(["python", "-m", "main", "--web"], str(Path.cwd()))
        sync = process(["python", "main.py", "sync", "daemon"], str(Path.cwd()))
        with patch(
            "services.collector_service.psutil.process_iter",
            return_value=[unrelated, other_workspace],
        ):
            statuses = dict(collector._greeting_statuses())
        assert statuses["Dashboard"] == "Not detected"
        assert statuses["Sync daemon"] == "Not detected"
        with patch(
            "services.collector_service.psutil.process_iter",
            return_value=[dashboard, sync],
        ):
            statuses = dict(collector._greeting_statuses())
        assert statuses["Dashboard"] == "Process running"
        assert statuses["Sync daemon"] == "Process running"
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_greeting_reports_disabled_and_unavailable_services(tmp_path: Path) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            wellbeing=WellbeingSettings(
                idle_check_enabled=True, time_announcements_enabled=True
            ),
        )
    )
    try:
        with (
            patch.object(
                collector.window_tracker,
                "get_active_window",
                return_value=ActiveWindow("Unknown", None, None, None, "linux"),
            ),
            patch.object(
                collector.idle_tracker,
                "get_idle_state",
                return_value=IdleState(False, 0, available=False),
            ),
            patch.object(
                collector.git_tracker,
                "get_activity",
                return_value=GitActivity(None, None, None, []),
            ),
            patch.object(collector.browser_tracker, "get_domain", return_value=None),
            patch.object(
                collector.wellbeing,
                "update_time_announcements",
                side_effect=RuntimeError("failure"),
            ),
        ):
            collector.collect_once()
        assert collector._service_status["Window detection"] == "Unavailable"
        assert collector._service_status["Idle detection"] == "Unavailable"
        assert collector._service_status["Idle checks"] == "Unavailable"
        assert collector._service_status["Time announcements"] == "Failed"
        assert collector._service_status["Water reminders"] == "Disabled"
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_startup_greeting_and_speech_only_once(tmp_path: Path) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )
    collector._wellbeing_ui = MagicMock()
    try:
        with (
            patch("services.collector_service.datetime") as clock,
            patch.object(collector.wellbeing_delivery, "speak") as speak,
        ):
            clock.now.return_value = datetime(2026, 11, 21, 14)
            collector._announce_started()
            collector._announce_started()
        speak.assert_called_once_with(
            "WorkGraph collector started.", error_on_failure=True
        )
        collector._wellbeing_ui.show_greeting.assert_called_once_with(
            14, collector._greeting_statuses
        )
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_default_collector_starts_tk_greeting_after_first_sample(
    tmp_path: Path,
) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )
    root = MagicMock()
    ui = MagicMock()
    events: list[str] = []

    def run_mainloop() -> None:
        root.after.call_args_list[0].args[1]()
        collector._running = False

    root.mainloop.side_effect = run_mainloop
    ui.show_greeting.side_effect = lambda hour, statuses: events.append("greeting")
    with (
        patch("tkinter.Tk", return_value=root),
        patch("services.collector_service.TkWellbeingUI", return_value=ui),
        patch("services.collector_service.signal.signal"),
        patch.object(
            collector, "collect_once", side_effect=lambda: events.append("sample")
        ),
        patch.object(
            collector.wellbeing_delivery,
            "speak",
            side_effect=lambda *args, **kwargs: events.append("speech"),
        ),
    ):
        collector.run_forever()

    assert events == ["sample", "speech", "greeting"]
    root.destroy.assert_called_once()


def test_greeting_failure_does_not_interrupt_startup(tmp_path: Path) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )
    collector._wellbeing_ui = MagicMock()
    collector._wellbeing_ui.show_greeting.side_effect = RuntimeError("no window")
    try:
        with patch.object(collector.wellbeing_delivery, "speak") as speak:
            collector._announce_started()
            collector._announce_started()
        speak.assert_called_once()
        collector._wellbeing_ui.show_greeting.assert_called_once()
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_overnight_announcement_hours() -> None:
    settings = WellbeingSettings(
        wellbeing_start_time="22:00", wellbeing_end_time="06:00"
    )
    service = WellbeingService(settings, lambda text: None, lambda text: None)
    assert service._within_hours(datetime(2026, 11, 15, 23).time())
    assert service._within_hours(datetime(2026, 11, 16, 5).time())
    assert not service._within_hours(datetime(2026, 11, 16, 12).time())


def test_collector_tracks_metadata_across_active_app_switches(
    tmp_path: Path,
) -> None:
    settings = CollectorSettings(
        database_path=str(tmp_path / "activity.db"),
        identity_path=str(tmp_path / "identity.json"),
        log_path=str(tmp_path / "workgraph.log"),
        dashboard_mode="sync-server",
    )
    collector = CollectorService(settings)
    start = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
    active_windows = [
        ActiveWindow("code", "code", "src/main.py", 101, "linux"),
        ActiveWindow("code", "code", "src/main.py", 101, "linux"),
        ActiveWindow("firefox", "firefox", "python docs", 202, "linux"),
        ActiveWindow("firefox", "firefox", "python docs", 202, "linux"),
        ActiveWindow("konsole", "konsole", "workgraph shell", 303, "linux"),
        ActiveWindow("konsole", "konsole", "workgraph shell", 303, "linux"),
    ]
    timestamps = [start + timedelta(seconds=30 * index) for index in range(6)]
    git_activities = {
        "code": GitActivity("workgraph", "feature/test", "abc1234", []),
        "firefox": GitActivity(None, None, None, []),
        "konsole": GitActivity("ops-scripts", "main", "def5678", []),
    }
    git_calls: list[dict[str, object]] = []

    def get_git_activity(**kwargs: object) -> GitActivity:
        git_calls.append(kwargs)
        return git_activities[str(kwargs["app_name"])]

    collector.idle_tracker.get_idle_state = MagicMock(
        side_effect=[
            IdleState(False, 0),
            IdleState(False, 0),
            IdleState(False, 0),
            IdleState(False, 0),
            IdleState(True, 321),
            IdleState(True, 321),
        ]
    )
    collector.git_tracker.get_activity = get_git_activity
    collector.browser_tracker.get_domain = lambda window: (
        "docs.python.org" if window.app_name == "firefox" else None
    )
    collector.activity_tagger.tag_session = lambda session: f"tag:{session.app_name}"

    try:
        with (
            patch("services.collector_service.utc_now", side_effect=timestamps),
            patch.object(
                collector.window_tracker,
                "get_active_window",
                side_effect=active_windows,
            ),
        ):
            for _ in timestamps:
                collector.collect_once()
            collector.flush()
        rows = collector.repository.all_sessions()
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()

    assert len(rows) == 3
    expected_fields = {
        "app_name": ["code", "firefox", "konsole"],
        "process_name": ["code", "firefox", "konsole"],
        "window_title": ["src/main.py", "python docs", "workgraph shell"],
        "browser_domain": [None, "docs.python.org", None],
        "is_idle": [0, 0, 1],
        "idle_seconds": [0, 0, 321],
        "platform": ["linux", "linux", "linux"],
        "git_repo": ["workgraph", None, "ops-scripts"],
        "git_branch": ["feature/test", None, "main"],
        "context_switches": [0, 0, 0],
        "tag": ["tag:code", "tag:firefox", "tag:konsole"],
        "duration_sec": [30, 30, 30],
    }
    for field, expected in expected_fields.items():
        assert [row[field] for row in rows] == expected

    assert [datetime.fromisoformat(row["start_time"]) for row in rows] == timestamps[
        ::2
    ]
    assert [datetime.fromisoformat(row["end_time"]) for row in rows] == timestamps[1::2]
    assert all(
        row[field]
        for row in rows
        for field in ("uuid", "user_id", "device_id", "created_at", "updated_at")
    )
    assert [call["pid"] for call in git_calls] == [101, 101, 202, 202, 303, 303]


def test_collector_wires_samples_and_controls(tmp_path: Path) -> None:
    settings = CollectorSettings(
        database_path=str(tmp_path / "activity.db"),
        identity_path=str(tmp_path / "identity.json"),
        log_path=str(tmp_path / "workgraph.log"),
        wellbeing=WellbeingSettings(break_reminders_enabled=True, break_work_minutes=1),
    )
    collector = CollectorService(settings)
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    with (
        patch("services.collector_service.time.monotonic", side_effect=[0, 60]),
        patch.object(collector.wellbeing, "notify") as notify,
    ):
        collector.collect_once()
        collector.collect_once()
    notify.assert_called_once()
    send_control_command(settings.log_path, "break")
    collector.collect_once()
    assert collector.wellbeing.work_seconds == 0
    collector.repository.close()
    collector.wellbeing_delivery.close()


def test_collector_splits_session_when_native_idle_becomes_unavailable(
    tmp_path: Path,
) -> None:
    provider = MagicMock()
    provider.requires_idle_for_collection = True
    provider.get_active_window.return_value = ActiveWindow(
        "code", "code", "work", 42, "linux"
    )
    provider.get_idle_seconds.side_effect = [0, None, 0]
    with patch(
        "services.collector_service.create_platform_provider", return_value=provider
    ):
        collector = CollectorService(
            CollectorSettings(
                database_path=str(tmp_path / "activity.db"),
                identity_path=str(tmp_path / "identity.json"),
            )
        )
    collector._platform_provider_started = True
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    try:
        collector.collect_once()
        assert collector.session_builder.current is not None
        collector.collect_once()
        assert collector.session_builder.current is None
        assert len(collector.repository.recent_sessions()) == 1
        collector.collect_once()
        assert collector.session_builder.current is not None
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_collector_starts_and_closes_native_provider(tmp_path: Path) -> None:
    provider = MagicMock()
    with patch(
        "services.collector_service.create_platform_provider", return_value=provider
    ):
        collector = CollectorService(
            CollectorSettings(
                database_path=str(tmp_path / "activity.db"),
                identity_path=str(tmp_path / "identity.json"),
            )
        )
    with (
        patch.object(collector, "_run_tk_loop", side_effect=collector.stop),
        patch("services.collector_service.signal.signal"),
    ):
        collector.run_forever()

    provider.start.assert_called_once()
    provider.close.assert_called_once()


def test_collector_flushes_session_even_if_provider_close_fails(tmp_path: Path) -> None:
    provider = MagicMock()
    provider.get_active_window.return_value = ActiveWindow(
        "code", "code", "work", 42, "linux"
    )
    provider.get_idle_seconds.return_value = 0
    provider.close.side_effect = RuntimeError("provider close failed")
    database = tmp_path / "activity.db"
    with patch(
        "services.collector_service.create_platform_provider", return_value=provider
    ):
        collector = CollectorService(
            CollectorSettings(
                database_path=str(database),
                identity_path=str(tmp_path / "identity.json"),
            )
        )
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    collector.collect_once()
    with (
        patch.object(collector, "_run_tk_loop"),
        patch("services.collector_service.signal.signal"),
        pytest.raises(RuntimeError, match="provider close failed"),
    ):
        collector.run_forever()
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute("SELECT count(*) FROM activity_sessions").fetchone()[0]
            == 1
        )


def test_tracking_status_reports_connecting_and_recovery(
    tmp_path: Path, caplog
) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )
    collector._tracking_started_at = 100
    try:
        with patch("services.collector_service.time.monotonic", side_effect=[110, 140]):
            collector._set_tracking_status("Window detection", False)
            assert collector._service_status["Window detection"] == "Connecting"
            collector._set_tracking_status("Window detection", False)
            assert collector._service_status["Window detection"] == "Unavailable"
        collector._set_tracking_status("Window detection", True)
        assert collector._service_status["Window detection"] == "Running"
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_collector_isolates_optional_tracker_failures_and_recovers(
    tmp_path: Path,
) -> None:
    settings = CollectorSettings(
        database_path=str(tmp_path / "activity.db"),
        identity_path=str(tmp_path / "identity.json"),
        log_path=str(tmp_path / "workgraph.log"),
    )
    collector = CollectorService(settings)
    samples = []
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
    collector.git_tracker.get_activity = lambda **kwargs: (_ for _ in ()).throw(
        RuntimeError("git unavailable")
    )
    collector.browser_tracker.get_domain = lambda window: (_ for _ in ()).throw(
        RuntimeError("browser history unavailable")
    )
    collector.session_builder.ingest = lambda sample: samples.append(sample)
    try:
        collector.collect_once()
        assert samples[0].git_repo is None
        assert samples[0].browser_domain is None
        assert collector._service_status["Git tracking"] == "Unavailable"
        assert collector._service_status["Browser tracking"] == "Unavailable"

        collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
            "workgraph", "main", "abc1234", []
        )
        collector.browser_tracker.get_domain = lambda window: "example.com"
        collector.collect_once()
        assert samples[1].git_repo == "workgraph"
        assert samples[1].browser_domain == "example.com"
        assert collector._service_status["Git tracking"] == "Enabled"
        assert collector._service_status["Browser tracking"] == "Enabled"
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_collector_skips_window_failure_and_propagates_save_failure(
    tmp_path: Path,
) -> None:
    settings = CollectorSettings(
        database_path=str(tmp_path / "activity.db"),
        identity_path=str(tmp_path / "identity.json"),
        log_path=str(tmp_path / "workgraph.log"),
    )
    collector = CollectorService(settings)
    ingested = []

    def fail_window_detection() -> ActiveWindow:
        raise RuntimeError("window source unavailable")

    collector.window_tracker.get_active_window = fail_window_detection
    collector.session_builder.ingest = lambda sample: ingested.append(sample)
    try:
        collector.collect_once()
        assert ingested == []
        assert collector._service_status["Window detection"] == "Unavailable"

        collector.window_tracker.get_active_window = lambda: ActiveWindow(
            "code", "code", "work", None, "linux"
        )
        collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
        collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
            None, None, None, []
        )
        collector.browser_tracker.get_domain = lambda window: None
        completed = ActivitySession(
            start_time=datetime.now(),
            end_time=datetime.now(),
            duration_sec=1,
            app_name="code",
            process_name="code",
            window_title="work",
            browser_domain=None,
            is_idle=False,
            idle_seconds=0,
            platform="linux",
            git_repo=None,
            git_branch=None,
            context_switches=0,
            tag=None,
        )
        collector.session_builder.ingest = lambda sample: completed
        collector.repository.save_session = MagicMock(
            side_effect=RuntimeError("database unavailable")
        )
        with pytest.raises(RuntimeError, match="database unavailable"):
            collector.collect_once()
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_collector_announcements_survive_idle_and_break_failures(
    tmp_path: Path,
) -> None:
    settings = CollectorSettings(
        database_path=str(tmp_path / "activity.db"),
        identity_path=str(tmp_path / "identity.json"),
        log_path=str(tmp_path / "workgraph.log"),
        wellbeing=WellbeingSettings(
            break_reminders_enabled=True,
            time_announcements_enabled=True,
        ),
    )
    collector = CollectorService(settings)
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )

    def fail_idle_detection() -> IdleState:
        raise RuntimeError("idle tracking failed")

    collector.idle_tracker.get_idle_state = fail_idle_detection
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    now = (
        datetime.now().astimezone().replace(hour=9, minute=29, second=55, microsecond=0)
    )
    try:
        with (
            patch("services.collector_service.time.monotonic", side_effect=[0, 5]),
            patch(
                "services.collector_service.utc_now",
                side_effect=[
                    now,
                    now,
                    now + timedelta(seconds=5),
                    now + timedelta(seconds=5),
                ],
            ),
            patch.object(
                collector.wellbeing,
                "update_break_reminders",
                side_effect=RuntimeError("break reminders failed"),
            ),
            patch.object(collector.wellbeing, "speak") as speak,
        ):
            collector.collect_once()
            collector.collect_once()
        speak.assert_called_once_with("It's 9:30 AM.")
        assert collector.session_builder.current is not None
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


@pytest.mark.parametrize("mode", ["standalone", "sync-client", "sync-server"])
@pytest.mark.parametrize(
    "feature", ["break_reminders_enabled", "time_announcements_enabled"]
)
def test_collector_wellbeing_is_only_available_on_clients(
    tmp_path: Path, mode: str, feature: str
) -> None:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'activity.db'}\n"
        f"identity_path: {tmp_path / 'identity.json'}\n"
        f"log_path: {tmp_path / 'workgraph.log'}\n"
        f"dashboard_mode: {mode.upper()}\n"
        f"{feature}: true\n",
        encoding="utf-8",
    )
    collector = CollectorService(load_settings(str(config_path)))
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    try:
        with (
            patch.object(collector.wellbeing, "update_break_reminders") as breaks,
            patch.object(
                collector.wellbeing, "update_time_announcements"
            ) as announcements,
        ):
            collector.collect_once()
        expected_calls = 0 if mode == "sync-server" else 1
        assert breaks.call_count == (
            expected_calls if feature == "break_reminders_enabled" else 0
        )
        assert announcements.call_count == (
            expected_calls if feature == "time_announcements_enabled" else 0
        )
        assert collector.session_builder.current is not None
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_server_mode_disables_new_wellbeing_prompts_and_startup_speech(
    tmp_path: Path,
) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            dashboard_mode="sync-server",
            wellbeing=WellbeingSettings(
                idle_check_enabled=True,
                workout_reminders_enabled=True,
                water_reminders_enabled=True,
            ),
        )
    )
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    try:
        with (
            patch.object(collector.wellbeing, "next_prompts") as next_prompts,
            patch.object(collector.wellbeing_delivery, "notify_reminder") as notify,
            patch.object(collector.wellbeing_delivery, "speak") as speak,
            patch.object(collector, "collect_once", side_effect=collector.stop),
            patch("services.collector_service.signal.signal"),
            patch("services.collector_service.time.sleep"),
        ):
            collector.collect_once()
            collector.run_forever()
        next_prompts.assert_not_called()
        notify.assert_not_called()
        speak.assert_not_called()
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_collector_persists_water_snooze_action(tmp_path: Path) -> None:
    now = datetime(2026, 11, 15, 10)
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            wellbeing=WellbeingSettings(
                water_reminders_enabled=True,
                water_interval_minutes=1,
                water_snooze_minutes=15,
            ),
        )
    )
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    collector._running = True
    try:
        with (
            patch(
                "services.collector_service.time.monotonic",
                side_effect=[0, 60, 61],
            ),
            patch("services.collector_service.utc_now", return_value=now),
            patch.object(collector.wellbeing_delivery, "notify_reminder") as notify,
        ):
            collector.collect_once()
            collector.collect_once()
            assert collector.wellbeing.active_prompt is not None
            assert collector.wellbeing.active_prompt.kind == "water"
            collector._wellbeing_actions.put_nowait(("water_snooze", 20))
            collector.collect_once()

        events = collector.repository.recent_wellbeing_events()
        assert len(events) == 1
        assert events[0]["reminder_type"] == "water"
        assert events[0]["action"] == "water_snooze"
        assert json.loads(events[0]["metadata"]) == {"snooze_minutes": 20}
        assert collector.wellbeing._water_deadline == 61 + 20 * 60
        notify.assert_called_once_with("Stay hydrated", "Take a few sips of water.")
    finally:
        collector._running = False
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_workout_records_use_highest_entered_values_and_ignore_old_events(
    tmp_path: Path,
) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )
    repository = collector.repository
    now = datetime(2026, 11, 15, 10)
    try:
        for metadata in (
            {"verified": False},
            {"reps": 10},
            {"reps": 7},
            {"reps": 14},
            {"duration_seconds": 45},
        ):
            repository.save_wellbeing_event(
                created_at=now,
                reminder_type="workout",
                action="workout_complete",
                exercise_name="Push-ups",
                metadata=metadata,
            )
        assert repository.workout_records() == {
            "Push-ups": {"reps": 14, "duration_seconds": 45}
        }
    finally:
        repository.close()
        collector.wellbeing_delivery.close()


def test_collector_records_entered_workout_amounts(tmp_path: Path) -> None:
    now = datetime(2026, 11, 15, 10)
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            wellbeing=WellbeingSettings(
                workout_reminders_enabled=True,
                workout_interval_minutes=1,
                workout_exercises={"Push-ups": "reps", "Plank": "duration_seconds"},
            ),
        )
    )
    try:
        collector.wellbeing.next_prompts(0, now, 0, True)
        for tick, exercise, amount in (
            (60, "Push-ups", 12),
            (120, "Push-ups", 8),
            (180, "Plank", 45),
        ):
            collector.wellbeing.next_prompts(tick, now, 0, True)
            collector._wellbeing_actions.put_nowait(
                ("workout_complete", (exercise, amount))
            )
            collector._process_wellbeing_actions(tick, now)
        assert collector.repository.workout_records() == {
            "Push-ups": {"reps": 12},
            "Plank": {"duration_seconds": 45},
        }
        events = collector.repository.recent_wellbeing_events()
        assert json.loads(events[0]["metadata"]) == {
            "verified": False,
            "duration_seconds": 45,
        }
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_break_reminder_uses_popup_and_processes_actions(tmp_path: Path) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            log_path=str(tmp_path / "workgraph.log"),
            wellbeing=WellbeingSettings(
                break_reminders_enabled=True,
                break_work_minutes=1,
            ),
        )
    )
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0)
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    collector._wellbeing_ui = MagicMock()
    collector._running = True
    try:
        with (
            patch(
                "services.collector_service.time.monotonic",
                side_effect=[0, 60, 65, 185, 190],
            ),
            patch.object(collector.wellbeing_delivery, "notify") as notify,
        ):
            collector.collect_once()
            collector.collect_once()
            prompt = collector._wellbeing_ui.show.call_args.args[0]
            assert prompt.kind == "break"
            notify.assert_not_called()
            collector._wellbeing_actions.put_nowait(("break_snooze", 5))
            collector.collect_once()
            assert collector.wellbeing.next_reminder == 360
            collector.collect_once()
            collector._wellbeing_actions.put_nowait(("break_taken", None))
            collector.collect_once()
            assert collector.wellbeing.work_seconds == 5
    finally:
        collector._running = False
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_reminder_popup_shows_with_withdrawn_root_and_processes_actions() -> None:
    root = MagicMock()
    root.withdraw()
    window = MagicMock()
    tk = MagicMock()
    tk.Toplevel.return_value = window
    ttk = MagicMock()
    ttk.Frame.return_value = MagicMock()
    ttk.Label.return_value = MagicMock()
    button_commands = {}

    def create_button(*args, **kwargs):
        button = MagicMock()
        button_commands[kwargs["text"]] = kwargs["command"]
        return button

    ttk.Button.side_effect = create_button
    action_queue = Queue()
    ui = TkWellbeingUI.__new__(TkWellbeingUI)
    ui.root = root
    ui.action_queue = action_queue
    ui.settings = WellbeingSettings()
    ui._tk = tk
    ui._ttk = ttk
    ui._windows = {}
    ui._selected_exercises = {}

    ui.show(WellbeingPrompt("break", "Time for a break", "Stretch"))

    tk.Toplevel.assert_called_once_with(root)
    window.transient.assert_not_called()
    window.deiconify.assert_called_once_with()
    button_commands["Break taken"]()
    assert action_queue.get_nowait() == ("break_taken", None)
    window.destroy.assert_called_once_with()


def test_break_reminder_fallback_is_not_suppressed(tmp_path: Path) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
        )
    )
    prompt = WellbeingPrompt("break", "Time for a break", "Stretch")
    now = datetime(2026, 11, 15, 10)
    try:
        with patch.object(collector.wellbeing_delivery, "notify_reminder") as notify:
            collector._present_wellbeing_prompt(prompt, 60, now)
            collector._present_wellbeing_prompt(prompt, 120, now)
        assert notify.call_count == 2
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_collector_delivers_and_records_simultaneous_prompts(tmp_path: Path) -> None:
    now = datetime(2026, 11, 15, 10)
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            wellbeing=WellbeingSettings(
                water_reminders_enabled=True,
                water_interval_minutes=1,
                workout_reminders_enabled=True,
                workout_interval_minutes=1,
            ),
        )
    )
    collector.window_tracker.get_active_window = lambda: ActiveWindow(
        "code", "code", "work", None, "linux"
    )
    collector.idle_tracker.get_idle_state = lambda: IdleState(False, 0, available=False)
    collector.git_tracker.get_activity = lambda **kwargs: GitActivity(
        None, None, None, []
    )
    collector.browser_tracker.get_domain = lambda window: None
    collector._wellbeing_ui = MagicMock()
    collector._running = True
    try:
        with (
            patch("services.collector_service.time.monotonic", side_effect=[0, 60, 61]),
            patch("services.collector_service.utc_now", return_value=now),
        ):
            collector.collect_once()
            collector.collect_once()
            assert {
                call.args[0].kind
                for call in collector._wellbeing_ui.show.call_args_list
            } == {"water", "workout"}
            collector._wellbeing_actions.put_nowait(("workout_snooze", None))
            collector._wellbeing_actions.put_nowait(("water_snooze", None))
            collector.collect_once()
        events = collector.repository.recent_wellbeing_events()
        assert {event["action"] for event in events} == {
            "water_snooze",
            "workout_snooze",
        }
    finally:
        collector._running = False
        collector.repository.close()
        collector.wellbeing_delivery.close()


def test_failed_water_popup_retries_notification_without_closing_tk_loop(
    tmp_path: Path,
) -> None:
    collector = CollectorService(
        CollectorSettings(
            database_path=str(tmp_path / "activity.db"),
            identity_path=str(tmp_path / "identity.json"),
            wellbeing=WellbeingSettings(
                water_reminders_enabled=True, water_interval_minutes=1
            ),
        )
    )
    now = datetime(2026, 11, 15, 10)
    prompt = collector.wellbeing.next_prompt(0, now, 0, True)
    assert prompt is None
    prompt = collector.wellbeing.next_prompt(60, now, 0, True)
    assert prompt is not None and prompt.kind == "water"
    failing_ui = MagicMock()
    failing_ui.show.side_effect = RuntimeError("popup failed")
    collector._wellbeing_ui = failing_ui
    collector._tk_root = MagicMock()
    try:
        with patch.object(collector.wellbeing_delivery, "notify_reminder") as notify:
            collector._present_wellbeing_prompt(prompt, 60, now)
            collector._present_wellbeing_prompt(prompt, 90, now)
            collector._present_wellbeing_prompt(prompt, 120, now)
        assert notify.call_count == 2
        failing_ui.close.assert_called_once()
        collector._tk_root.destroy.assert_not_called()
    finally:
        collector.repository.close()
        collector.wellbeing_delivery.close()
