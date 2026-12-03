# Microphone-Aware Hourly Chime MVP

## Goal

Add a simple hourly time reminder that uses a consistent, bundled chime when microphone capture is inactive and switches to a desktop notification when capture is active or cannot be determined.

This first release detects microphone capture, not meetings. It covers calls, dictation, and recording when the OS exposes an active capture session, but may not detect muted or listen-only meetings.

## Phase 1: MVP Scope

- Target Kubuntu/Linux first, matching the current development environment. macOS support is covered in the macOS section below.
- Reuse the existing time-announcement scheduler; configure a 60-minute interval for hourly mode.
- Support the existing speech output and a new bundled chime output. The chime is an optional alternative to TTS.
- At the scheduled reminder time, check microphone capture state:
  - `INACTIVE`: use the selected output (speech or chime).
  - `ACTIVE`: do not play speech or chime; send a desktop notification.
  - `UNKNOWN`: use the notification path and log that microphone detection is unavailable.
- Apply this MVP only to scheduled time announcements. Leave other reminders, startup speech, and operational error sounds unchanged.
- Preserve current behavior unless the user enables time announcements and selects chime output.

Desktop notifications are not guaranteed silent; their sound depends on OS and desktop settings. This is the requested fallback, but the UI should not claim it is always inaudible. Do not add a WorkGraph beep fallback when capture is active or unknown.

## Chime Asset

Ship an original/generated, mono PCM WAV asset with the product:

- One clean, neutral electronic tone; no speech, melody, or repeating alarm.
- 100-200 ms duration, targeting about 150 ms.
- Low asset level, approximately 10-20% linear amplitude, with short fades to avoid clicks.
- Include the asset in Linux package/build configuration and verify playback through the chosen Linux audio backend.

The bundled file makes the waveform consistent, but perceived loudness still depends on system volume, audio routing, and the user's device. The asset-level target is not a guaranteed playback volume. Do not use the OS default beep as the chime.

## Implementation Outline

1. Confirm a lightweight, reliable way to query active microphone capture on the supported Kubuntu setup, likely through PipeWire/PulseAudio-compatible system tooling. Do not infer mic use from a conferencing process alone.
2. Add a small capture-state check at the time-announcement dispatch point. It should return `ACTIVE`, `INACTIVE`, or `UNKNOWN`; detection errors must not stop collection.
3. Add the chime output option and route the scheduled reminder to speech/chime when capture is inactive, or to the existing desktop-notification delivery when active/unknown.
4. Configure the hourly-chime example with `time_announcements_enabled: true`, `time_announcement_interval_minutes: 60`, and `time_announcement_output: chime`. Keep existing defaults and speech behavior compatible unless chime mode is selected.
5. Keep the MVP ephemeral and local. No database changes, sync behavior, background detector service, new dashboard, or generalized meeting-policy framework.

## Validation

- Unit tests cover the 60-minute schedule, selected output when capture is inactive, notification routing when capture is active/unknown, and detector errors.
- Verify existing speech behavior remains unchanged when chime mode is not selected.
- Verify the WAV asset is packaged, has the intended duration/level, and plays through the selected Linux backend.
- Manually test on Kubuntu with an active microphone capture session and with no capture session. Confirm notifications follow the desktop's configured sound behavior.

## macOS Support

Capture detection and chime playback dispatch on `platform.system()`, following the same pattern as activity tracking in `collector/platforms.py`:

- Detection (`services/microphone_capture.py`) uses CoreAudio through `ctypes`, with no microphone permission needed:
  - Primary (macOS 14.2+): any audio process object reporting `kAudioProcessPropertyIsRunningInput` means `ACTIVE`; none means `INACTIVE`.
  - Fallback: `kAudioDevicePropertyDeviceIsRunningSomewhere` on the default input device. This can report `ACTIVE` for headsets that are only playing audio, which fails safe to a notification.
  - Any CoreAudio failure, or no default input device, returns `UNKNOWN`.
- Chime playback (`services/wellbeing_delivery.py`) uses `afplay`, which ships with macOS.
- Routing in `_announce_time` is unchanged: `INACTIVE` uses speech or chime, while `ACTIVE` and `UNKNOWN` send a notification.
- Muted-but-joined meetings usually still count as `ACTIVE` because apps keep the input stream open, but this is not guaranteed.
- Manual validation: with no microphone in use an announcement should play; during a call or recording it should notify instead.

## Deferred

After the MVP is useful and reliable, consider:

- Meeting-specific window/domain detection for meetings that do not use the microphone.
- Manual quiet-mode controls.
- Windows microphone-capture adapter.
- Applying the policy to break, workout, idle, startup, and operational error sounds.
- Dashboard/tray status, calendar context, or other interruption-aware behavior.

## Relevant Code

- `services/wellbeing.py` — time-announcement settings and scheduling.
- `services/collector_service.py` — announcement dispatch and wellbeing integration.
- `services/wellbeing_delivery.py` — speech and desktop notification delivery.
- `config/settings.yaml`, `config/README.md` — configuration defaults and documentation.
- `tests/test_wellbeing.py` — existing time-announcement scheduling and delivery tests.
