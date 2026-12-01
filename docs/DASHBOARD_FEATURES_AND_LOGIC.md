# Dashboard Features and Logic

This document describes how the WorkGraph dashboard is rendered, which data is used in each mode, and what sections are visible to users.

## Entry Point and Mode Routing

Main route:

- `GET /` in `api/app.py` (`dashboard` handler)

Routing behavior:

1. Reads `dashboard_mode` from configuration.
2. If mode is `sync-server`, renders `api/templates/sync_server_dashboard.html`.
3. Otherwise (`standalone` or `sync-client`), renders `api/templates/dashboard.html`.

Key consequence:

- `sync-server` has a dedicated template and does not share the main local dashboard template.

## Modes and Data Sources

### 1) standalone

Template:

- `api/templates/dashboard.html`

Stats source:

- `get_summary_stats(db_path, days=7)` using local activity tables.

Registration behavior:

- Shows device registration form for local identity registration.

Sync health behavior:

- Sync Health block on the main dashboard is hidden.
- Category, application, and repository breakdowns are ranked by time with values shown as shares of total active time. Application and repository lists are limited to the top 10 and top 5, respectively.
- The daily active-hours chart shows recorded days in the rolling seven-day window; boundary days can be partial. The table retains meeting-proxy and switch-rate values.

### 2) sync-client

Template:

- `api/templates/dashboard.html`

Stats source:

- Sync-backed summary (`get_sync_summary_stats`) via user/device scope when sync source is active.

Registration and status behavior:

- If device is already registered (`client_sync.registered == true`), show `Sync Client Status` card.
- If device is not registered, show the `Device Registration` form with `sync_base_url` input.

Sync health behavior:

- Sync Health block on the main dashboard is hidden.
- Category, application, and repository breakdowns use the same ranked bars as standalone mode. Device registration, status, and debug details remain available in the expandable device section.

Client debug behavior:

- Sync client dashboard shows a debug card with:
   - synced session count
   - distinct synced days
   - earliest/latest synced timestamps
   - pending local sessions/journal/reflections (based on sync cursor)
   - recent synced day-level counts

### 3) sync-server

Template:

- `api/templates/sync_server_dashboard.html`

Stats source:

- `get_sync_server_overview(db_path, user_id, device_id, days=7)`
- `get_sync_health(db_path)`

Scope behavior:

- `user_id` and `device_id` can be passed as filters in the top form.
- If `user_id` is omitted and users exist, the latest-updated user is selected by default.

Timeline behavior:

- Timeline stays available in sync-server mode and uses a dedicated template: `api/templates/sync_server_timeline.html`.
- Data defaults to sync-backed sessions for the selected user/device scope.
- Server timeline includes explicit user and device filter controls and device-aware session columns.
- Server timeline includes chart sections for device activity and top application activity.

Journal behavior:

- Journal UI and journal-related APIs are disabled in sync-server mode.

## Well-being Activity

The Well-being tab is available in standalone and sync-client modes. It reads the local database for the current user across devices, excluding deleted records. The 7-, 30-, and 90-day selections include today and use UTC dates. Reminder activity shows recorded water, workout, and idle responses, not reminders shown or completion rates. An idle-break response is not a measured break. Energy and stress charts show recorded ratings only when at least two days are available; missing dates and ratings are not filled in.

Exercise totals and session counts cover the selected period; personal bests cover recorded history through today. Repetitions and seconds are reported separately and are self-reported. Energy and stress show valid journal ratings from the selected period. If no records are available, the tab shows an empty state rather than treating missing data as proof that no activity occurred.

The work-pattern and rating comparisons use the existing fixed 7-day versus 21-day complete UTC windows described below, independently of the selected period. Activity data can omit offline work. These are descriptive patterns, not medical assessments.

## Workload and Wellbeing Trends

In standalone and sync-client modes, the dashboard handler calls `get_burnout_trends(db_path)` in `api/app.py` and renders its results in `api/templates/dashboard.html`. It reads the local `activity_sessions` and `daily_reflections` tables, including in sync-client mode; it does not use server-side or sync analytics. Sync-server mode uses a separate template and does not show this section.

Comparison windows use the latest 7 complete UTC days and the preceding 21 complete UTC days. The view includes:

- Average active hours per recorded day and the share of recorded days with at least 8 active hours (extended days).
- Average meeting-time proxy and longest focus block per recorded day; focus blocks join active sessions separated by at most 90 seconds.
- Average energy and stress ratings from `daily_reflections`; free-text reflection fields are not queried or displayed.
- Coverage counts for each comparison. Activity metrics require at least 4 recent and 11 baseline recorded days; reflection metrics require at least 3 recent and 7 baseline numeric ratings. Otherwise, the comparison is marked as having insufficient data.

Only non-idle, non-deleted activity sessions are included. Reflection values outside the API's 1-10 range and deleted reflections are excluded. Meeting time is inferred from app/domain/title patterns, and focus blocks are inferred by joining nearby sessions; neither establishes attendance, recovery, workload quality, or burnout. The section presents descriptive patterns, not a risk score or diagnosis.

## Sync Server Dashboard Sections

Rendered in `api/templates/sync_server_dashboard.html`:

1. **Configured Mode + Scope Filters**
   - Displays active mode badge.
   - Filter fields: `user_id`, `device_id`.

2. **Server Aggregation Scope**
   - Clarifies this view is server-only and aggregated.

3. **Sync Health**
   - Registered Devices (`sync_health.registered_devices`)
   - Synced Devices (`sync_health.synced_devices`)
   - Active Tokens (`sync_health.active_tokens`)
   - Last Sync (`sync_health.last_sync_at`)

4. **Aggregated Metrics (7 Days)**
   - Total Active Time
   - Focus Time
   - Meeting Time (Proxy)
   - Context Switches

5. **Selected User Breakdown** (conditional)
   - Only rendered when `overview.user_stats` exists.
   - Includes user-level summary metrics and distribution counts.

6. **Registered Users**
   - User ID, Name, Updated timestamp.

7. **Registered Devices**
   - Device ID, Name, User, Type, Last Seen.

8. **Daily Trend (Aggregated)**
   - UTC date, weekday label, active hours, meeting hours, switches/hour.

## How `get_sync_health` is Computed

`get_sync_health(db_path)` aggregates from sync tables:

- `sync_tokens` -> active token count (non-revoked)
- `sync_devices` -> registered device count and last seen
- `sync_checkpoints` -> last sync checkpoint timestamp
- `sync_devices LEFT JOIN sync_checkpoints` -> per-device sync status list
- `sync_request_logs` -> push/pull totals, success counts, conflicts, average latency, latest request

Returned object includes:

- `registered_devices`, `synced_devices`, `unsynced_devices`
- `active_tokens`
- `last_seen_at`, `last_sync_at`, `lag_seconds`
- `device_statuses`
- request/latency health metrics

## Current Visibility Rules (Important)

Main dashboard (`api/templates/dashboard.html`):

- Sync Health section is shown only when `dashboard_mode == "sync-server"`.
- In `sync-client` mode:
  - If registered: show sync client status (last synced time).
  - If not registered: show registration form.

Sync-server dashboard (`api/templates/sync_server_dashboard.html`):

- Always includes Sync Health, because this template is used only in `sync-server` mode.

Global navigation (`api/templates/base.html`):

- Journal nav link is hidden in `sync-server` mode.

Journal and related APIs (`api/app.py`):

- Return 404 in `sync-server` mode:
   - `/journal`
   - `/api/journal*`
   - `/api/reflections*`
   - `/api/work-events*`

## Files to Review Together

- `api/app.py` (mode routing and data shaping)
- `api/templates/dashboard.html` (standalone + sync-client view)
- `api/templates/sync_server_dashboard.html` (sync-server view)
- `api/templates/sync_server_timeline.html` (sync-server timeline view)
- `tests/test_sync_api.py` (mode-aware dashboard assertions)
- `tests/test_api_journal.py` (standalone dashboard assertions)

## Suggested Review Checklist

1. Confirm mode routing always picks the expected template.
2. Confirm `sync-server` filters (`user_id`, `device_id`) match the expected aggregation scope.
3. Confirm sync-client registration/status transition behaves correctly after first registration.
4. Confirm no standalone-only data appears in sync-client mode.
5. Confirm Sync Health is only visible where intended.

## Sync Catchup Command

Use this command on sync clients to flush remaining local historical data:

`uv run python main.py sync catchup --config config/my-settings.yaml`

Useful options:

- `--max-cycles` to cap sync rounds (default 50)
- `--settle-cycles` to stop after consecutive no-progress cycles (default 2)
- `--batch-size`, `--pull-limit`, `--max-pull-pages` for throughput tuning