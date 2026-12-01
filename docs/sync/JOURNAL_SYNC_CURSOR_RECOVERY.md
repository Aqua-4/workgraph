# Journal Sync Recovery

This guide covers missing journal entries, daily reflections, work events, and
other configured sync entities. The allowlist is `config/sync.yaml`.

## Diagnose

1. Confirm all devices use the same user identity, distinct device identities,
   and compatible sync manifests. Check the client and server for sync errors.
2. The journal page reads the client's local tables, not the server's sync
   tables. Compare active UUIDs for the same user on the client and server;
   counts alone cannot identify missing rows. Account for tombstones and the
   page's recent-entry limits.
3. Check the client's `sync_state.last_pull_cursor` and whether the server has
   newer records. Pull requests also update server checkpoints and request logs.

The server normally pages by monotonic ingest sequence (`seq:<number>`), not by
the entry's timestamp. A server with the pagination count bug can incorrectly
return `has_more: false`, leaving a client behind its current cursor. Deploy a
server with the corrected count query before attempting catchup. Do not use the
old timestamp-based cursor rewind procedure with sequence cursors.

## Recovery

1. Back up the server database and each affected client database using the
   procedures in [Operations](../operations/README.md). Confirm the configured
   database path on each machine before creating a backup.
2. Deploy and restart the corrected sync server using the existing server
   deployment procedure. Confirm the API is healthy and sequence-cursor pulls
   report `has_more` correctly across at least three pages.
3. Stop the affected client's sync daemon during manual catchup so it cannot
   race with cursor updates. Use the actual settings path for that device:

   ```bash
   uv run python -m main sync catchup --config config/my-settings.yaml --max-cycles 50 --settle-cycles 3
   ```

   Repeat if the backlog exceeds the configured page or cycle limits. Restore
   the daemon after catchup.
4. Compare active server and client UUIDs scoped to the same user, and check the
   journal page. Verify reflections and work events as well as journal entries.
   The `sync verify` command compares totals, not UUIDs, and session duration
   totals can differ when idle sessions are present.
5. If entries are still missing, investigate identity, deletions, and whether
   they are behind the client cursor before considering a replay. Do not reset
   either cursor blindly; preserve a backup and establish an appropriate
   sequence cursor before any manual recovery.

The server and clients should use matching sync manifests. The server rejects a
manifest mismatch rather than silently skipping an unsupported entity. See
[Multi-Device Setup](MULTI_DEVICE_SETUP.md) for deployment and connectivity.