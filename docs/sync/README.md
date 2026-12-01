# Sync Docs

This folder contains implementation and operations documents for WorkGraph multi-device sync.

## Sync Architecture

```mermaid
flowchart LR
	subgraph Clients[Client Devices]
		Collector["Collectors<br/>(window, browser, git, idle)"]
		LocalDB[(Local SQLite DB)]
		Daemon[Sync Daemon]
		Worker[Sync Worker]
		Collector --> LocalDB
		LocalDB --> Daemon
		Daemon --> Worker
	end

	subgraph Server[Sync Server]
		API["FastAPI Sync API<br/>register • push • pull"]
		ServerDB[(Server SQLite DB)]
		Dashboard["Sync-aware Dashboard<br/>& aggregate metrics"]
		API --> ServerDB
		Dashboard --> ServerDB
	end

	Worker -- authenticated push/pull --> API
	API -- sync state, rows, cursors --> Worker
	ServerDB -- cross-device summaries --> Dashboard
```

## Entity Configuration

The shared allowlist is `../../config/sync.yaml`. The worker and API load its
entity definitions at runtime. Clients need the table schema and feature code
installed; the server stores generic payloads in the shared change stream.
Configured legacy projections preserve existing session metrics.

Push and pull requests advertise the client manifest. A mismatch is rejected
with HTTP 409 rather than allowing a client to advance its cursor past an entity
it cannot handle. Deploy matching manifest changes to the server and clients
together before enabling a new entity.

### Wellbeing Events

Only wellbeing events recorded after upgrading a device are queued for sync.
Earlier events remain local even if sync cursors are reset; they continue to
contribute to that device's workout bests. Once pulled, new events from the same
user's devices also contribute to workout bests on the next popup. Events are
self-reported and may contain exercise names and reminder actions; they are not
displayed in the dashboard. Configuration files and credentials are not synced.

New local events use a durable outbox, independent of the shared push cursor.
The collector currently creates append-only events; any future local update or
deletion must also enqueue its change. Incoming deletions are respected locally.

For rollout, back up each database, pause collectors and sync daemons, and deploy
the matching code and manifest to the server and every client. Run `uv run
workgraph sync migrate --config config/settings.yaml` and `uv run workgraph sync
validate --config config/settings.yaml` on each client, then restart collectors
and sync daemons. Avoid running catchup concurrently with a sync daemon. Use the
same user identity and a distinct device identity on each client. During a mixed
version deployment, requests fail with HTTP 409 until manifests match. Restoring
a backup for rollback can discard changes made after that backup; stop services
and coordinate versions and data recovery before restoring it.

## Documents

- [MULTI_DEVICE_SETUP.md](MULTI_DEVICE_SETUP.md): practical setup steps for Raspberry Pi sync server and multiple client devices.
- [SERVER_AGGREGATE_METRICS_APPROACH.md](SERVER_AGGREGATE_METRICS_APPROACH.md): implemented approach and current behavior for computing dashboard metrics from synced multi-device server data.
- [SYNC_HARDENING_LAUNCH.md](SYNC_HARDENING_LAUNCH.md): implemented hardening summary, resilience guarantees, and pre-launch test checklist.
- [JOURNAL_SYNC_CURSOR_RECOVERY.md](JOURNAL_SYNC_CURSOR_RECOVERY.md): runbook for recovering missing journal entries caused by cursor ordering gaps.
- [../operations/README.md](../operations/README.md): architecture diagrams, sync lifecycle, troubleshooting, deployment, and upgrade notes.

## Suggested Additions

- `API_CONTRACT.md`: endpoint examples and error model.
- `OPERATIONS.md`: deployment/runbook for Raspberry Pi sync service.
- `TEST_PLAN.md`: integration and load test scenarios.
