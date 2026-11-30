# Tracking Compatibility and Feature Map

This document tracks WorkGraph's desktop collection capabilities and the work
needed to extend them across operating systems and desktop environments. It is
a source-code-based map, not a claim that every environment has been tested on
real hardware. Update it when a provider, its dependencies, or its verified
platform coverage changes.

For overall feature status, see [FEATURES_STATUS.md](../FEATURES_STATUS.md).

## Identify the Environment

Keep these dimensions separate when identifying a device:

- **OS and version:** Windows, Linux distribution, macOS, or another OS.
- **Session type:** X11, Wayland, a native Windows or macOS desktop, or headless.
- **Desktop and compositor:** for example, GNOME Shell, KDE Plasma/KWin, or a
  wlroots-based compositor. Wayland capabilities vary by compositor and version.
- **Session context:** local or remote desktop, VM, container, or WSL; the
  collector must have access to the desktop session it is meant to observe.
- **Dependencies and permissions:** available executables, desktop integration,
  privacy grants, and access to browser profiles or process information.

On Linux, `XDG_SESSION_TYPE`, `XDG_CURRENT_DESKTOP`, `WAYLAND_DISPLAY`, and
`DISPLAY` can help identify the session, but environment variables alone do not
prove a capability is available. In particular, `DISPLAY` can point to XWayland
within a Wayland session. Probe the actual backend and report failures.

## Current Environment Map

**Implemented** means there is a backend in the current code, not that every
version or configuration is verified. **Partial** means results depend on the
desktop, external tools, or accessible data. **Not implemented** means there is
no native tracking backend for that environment.

| Environment | Foreground app, title and PID | Idle | Current scope and extension |
| --- | --- | --- | --- |
| Windows 10/11 desktop | Implemented | Implemented | Uses Win32 foreground-window and last-input APIs. Validate each supported release, including locked and remote sessions. |
| Windows 8/8.1 | Windows backend exists; unverified | Windows backend exists; unverified | Establish a tested runtime and dependency combination before claiming support. |
| Windows XP/7 | Not supported | Not supported | The project requires Python 3.11+, which does not support these versions. Supporting them would require a separate legacy runtime/collector and a security policy. |
| Linux X11, including GNOME, KDE, XFCE and Cinnamon X11 sessions | Partial | Partial | Uses `xprop` with `xdotool` fallback for windows and `xprintidle` for idle. Availability and window properties depend on the installed tools and desktop. |
| Linux GNOME Wayland | No native backend; XWayland results may be incomplete | No native backend | Investigate a GNOME Shell integration and supported idle mechanism; validate per desktop version. |
| Linux KDE Plasma Wayland | Native KWin bridge implemented | Native input-idle monitor implemented | Initial window and input-idle events verified on Plasma 6.6.7. Validate lock, sleep, and other Plasma versions. |
| Other Wayland compositors, including wlroots-based desktops | No native backend; XWayland results may be incomplete | No native backend | Investigate compositor-supported protocols or integrations separately; title, PID and idle availability can differ. |
| macOS | Implemented; verified on one macOS 27 desktop | Implemented | Uses `lsappinfo` (System Events fallback) for app and PID, System Events for titles, and CoreGraphics last-input age for idle. Titles need the Accessibility/Automation grant for the terminal or app running the collector; without it the title is unavailable. Verify other macOS versions, lock, sleep and fast user switching. |
| BSD and other desktop OSs | Not implemented | Not implemented | Assess runtime, desktop protocol and native APIs before planning support. |
| Headless, SSH, containers and WSL | No dependable desktop tracking by default | No dependable desktop tracking by default | Identify the actual graphical session and run a suitable collector with access to it; otherwise expose capabilities as unavailable. |

The provider factory selects a native KDE provider for KDE Wayland sessions,
the X11-oriented provider for other Linux sessions, a Windows provider on
Windows, and a macOS provider on macOS. Other operating systems use an
unsupported provider. The X11 tools
must not be presented as native Wayland support. See
[platforms.py](../collector/platforms.py).

On Ubuntu 26.04.1 with Plasma 6.6.7 Wayland, a temporary live probe verified
that a KWin script can send foreground window metadata to a local Python D-Bus
receiver. The collector starts and stops this bridge and an input-idle monitor.
Live probes received idle and resume events from `ext_idle_notifier_v1` version
2; idle durations are conservative lower bounds rather than exact seconds.
The collector skips samples while the KDE window or idle signal is unavailable,
so those periods are not persisted as active. Recording unknown periods in
storage and reports remains planned. Lock and sleep behavior still need
validation. The session's advertised
`GetSessionIdleTime` D-Bus method returned `NotSupported` and must not be relied
on as a native idle source.

## Feature Dependencies

| Feature | Current behavior | Compatibility considerations |
| --- | --- | --- |
| Active app and process | Windows foreground PID, Linux X11 window PID or macOS frontmost-app PID resolved with `psutil` | Missing window properties, inaccessible processes, desktop isolation or a missing provider can yield `Unknown`. |
| Window title | Win32 window text, X11 properties/`xdotool` or macOS System Events (`front window`) | Titles may be unavailable, restricted or empty; access and permissions vary by platform. |
| Idle | Win32 last-input time, macOS CoreGraphics last-input age, KDE Wayland input-idle notifications, or Linux X11 `xprintidle` | May be unavailable. KDE Wayland reports a conservative elapsed-time lower bound, not exact idle seconds. |
| Browser domain | Extracts a domain from the title, then tries browser history for recognized browsers | History paths are configured for Chrome, Chromium, Brave, Edge and Firefox on Windows, Linux and macOS; Safari, Arc, Opera and Vivaldi have none. On macOS the history files may need Full Disk Access. Results are best-effort, not a reliable active-tab API; private browsing, inaccessible profiles and missing foreground data can limit them. |
| Git context | Resolves a working directory from process/editor information or falls back to the collector's working directory, then invokes Git | Requires Git and accessible repository metadata. The fallback can describe the collector's repository rather than the foreground application. |
| Sessions and attribution | Aggregates and tags collected samples | Quality depends on the underlying app, title, browser, Git and idle signals. Missing data can affect context switches, categorization and reports. |

When KDE Wayland idle detection is unavailable, the collector ends the current
session and skips samples until idle data returns. Those gaps are not persisted.
Other providers currently default an unavailable idle sample to
`is_idle = false` and `idle_seconds = 0`, unless a system-idle rule applies.
This does **not** establish that the user is active; downstream activity and
reports can be misleading. Preserving unknown idle state through collection and
reporting remains planned.

See [browser_tracker.py](../collector/browser_tracker.py),
[git_tracker.py](../collector/git_tracker.py), and
[collector_service.py](../services/collector_service.py).

## Extension Priorities

1. Establish real-desktop baselines for Windows 10/11 and Linux X11, including
   installed dependencies, idle, lock/unlock, sleep, and session changes.
2. Add explicit session detection and per-feature capability reporting, with
   unavailable reasons and no assumption that XWayland covers all windows.
3. Investigate and implement KDE Plasma Wayland and GNOME Wayland providers;
   validate each supported desktop version and its permissions separately.
4. Validate the macOS provider on more macOS versions (lock, sleep, fast user
   switching) and add Safari history support.
5. Evaluate additional compositors and OSs based on actual demand. Treat legacy
   Windows as a separate, explicitly scoped project rather than a backend toggle.

For each supported combination, record OS and desktop versions, session type,
backend, required dependencies and permissions, and the test date. Verify app,
title, PID, idle, browser and Git independently, including failure states and
the effects of unavailable data. Automated provider tests should complement,
not replace, these real-desktop checks.