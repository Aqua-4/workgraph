import os
import sqlite3
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from api.app import app
from db.repository import ActivityRepository
from services.sync_config import load_sync_entities
from services.sync_worker import SyncWorker, SyncWorkerSettings


class ManifestTestClient(TestClient):
    def post(self, url, *, json=None, **kwargs):
        if (
            url in {"/api/sync/v1/push", "/api/sync/v1/pull"}
            and json is not None
            and "supported_entities" not in json
        ):
            json = {**json, "supported_entities": list(load_sync_entities())}
        return super().post(url, json=json, **kwargs)


class SyncApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "sync-server.db"
        self.patcher = patch("api.app.get_db_path", return_value=self.db_path)
        self.patcher.start()
        self.client = ManifestTestClient(app)

    def tearDown(self) -> None:
        self.patcher.stop()
        self.temp_dir.cleanup()

    def test_wellbeing_manifest_rejects_clients_without_capabilities(self) -> None:
        response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-1", "name": "User"},
                "device": {"id": "device-1", "name": "Device", "type": "work"},
            },
        )
        token = response.json()["device_token"]
        response = self.client.post(
            "/api/sync/v1/pull",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "user_id": "user-1",
                "device_id": "device-1",
                "supported_entities": None,
                "cursor": None,
                "limit": 10,
            },
        )
        self.assertEqual(response.status_code, 409)

    def test_new_wellbeing_events_sync_and_legacy_stays_local(self) -> None:
        class ApiClient:
            def __init__(self, client, token):
                self.client = client
                self.headers = {"Authorization": f"Bearer {token}"}
                self.fail_after_push = False

            def push(self, payload):
                response = self.client.post(
                    "/api/sync/v1/push", json=payload, headers=self.headers
                )
                if response.status_code != 200:
                    raise RuntimeError(response.text)
                if self.fail_after_push:
                    self.fail_after_push = False
                    raise RuntimeError("simulated lost acknowledgement")
                return response.json()

            def pull(self, payload):
                response = self.client.post(
                    "/api/sync/v1/pull", json=payload, headers=self.headers
                )
                if response.status_code != 200:
                    raise RuntimeError(response.text)
                return response.json()

        tokens = {}
        for device in ("device-a", "device-b"):
            response = self.client.post(
                "/api/sync/v1/devices/register",
                json={
                    "user": {"id": "user-1", "name": "User"},
                    "device": {"id": device, "name": device, "type": "work"},
                },
            )
            self.assertEqual(response.status_code, 200)
            tokens[device] = response.json()["device_token"]

        device_a_path = Path(self.temp_dir.name) / "device-a.db"
        with sqlite3.connect(device_a_path) as connection:
            connection.execute(
                "CREATE TABLE wellbeing_events (id INTEGER PRIMARY KEY, "
                "created_at TEXT NOT NULL, reminder_type TEXT NOT NULL, "
                "action TEXT NOT NULL, exercise_name TEXT, metadata TEXT)"
            )
            connection.execute(
                "INSERT INTO wellbeing_events VALUES (?, ?, ?, ?, ?, ?)",
                (
                    1,
                    "2026-01-01T00:00:00+00:00",
                    "workout",
                    "workout_complete",
                    "Push-ups",
                    '{"reps": 50}',
                ),
            )
        with (
            ActivityRepository(
                device_a_path, user_id="user-1", device_id="device-a"
            ) as first,
            ActivityRepository(
                Path(self.temp_dir.name) / "device-b.db",
                user_id="user-1",
                device_id="device-b",
            ) as second,
        ):
            first.save_wellbeing_event(
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
                reminder_type="workout",
                action="workout_complete",
                exercise_name="Push-ups",
                metadata={"reps": 12, "verified": False},
            )
            first_client = ApiClient(self.client, tokens["device-a"])
            first_client.fail_after_push = True
            first_worker = SyncWorker(first, first_client)
            second_worker = SyncWorker(
                second, ApiClient(self.client, tokens["device-b"])
            )
            with self.assertRaisesRegex(RuntimeError, "lost acknowledgement"):
                first_worker.run_once()
            self.assertEqual(len(first.pending_wellbeing_events(100)), 1)
            first_worker.run_once()
            second_worker.run_once()
            self.assertEqual(first.workout_records()["Push-ups"]["reps"], 50)
            self.assertEqual(second.workout_records()["Push-ups"]["reps"], 12)
            self.assertEqual(second.pending_wellbeing_events(100), [])
            remote = second.recent_wellbeing_events()[0]
            self.assertEqual(remote["device_id"], "device-a")
            self.assertEqual(remote["sync_eligible"], 1)
            state = first.get_sync_state()
            first.update_sync_state(
                last_push_cursor=None, last_pull_cursor=state["last_pull_cursor"]
            )
            self.assertEqual(first_worker.run_once()["push"]["wellbeing_events"], 0)
            self.assertEqual(len(second.recent_wellbeing_events()), 1)

            second.save_wellbeing_event(
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
                reminder_type="workout",
                action="workout_complete",
                exercise_name="Push-ups",
                metadata={"reps": 20},
            )
            second_worker.run_once()
            first_worker.run_once()
            self.assertEqual(second.workout_records()["Push-ups"]["reps"], 20)
            self.assertEqual(first.workout_records()["Push-ups"]["reps"], 50)
            self.assertEqual(len(first.recent_wellbeing_events()), 3)
            self.assertEqual(len(second.recent_wellbeing_events()), 2)

            own_event = next(
                row
                for row in second.recent_wellbeing_events()
                if row["device_id"] == "device-b"
            )
            tombstone = {
                key: own_event[key]
                for key in (
                    "uuid",
                    "created_at",
                    "reminder_type",
                    "action",
                    "exercise_name",
                    "metadata",
                )
            }
            tombstone["updated_at"] = "2026-12-03T00:00:00+00:00"
            tombstone["deleted_at"] = tombstone["updated_at"]
            response = self.client.post(
                "/api/sync/v1/push",
                headers={"Authorization": f"Bearer {tokens['device-b']}"},
                json={
                    "device_id": "device-b",
                    "user_id": "user-1",
                    "batch_id": "wellbeing-delete",
                    "client_cursor": None,
                    "changes": {"wellbeing_events": [tombstone]},
                },
            )
            self.assertEqual(response.status_code, 200)
            second_worker.run_once()
            first_worker.run_once()
            self.assertEqual(second.workout_records()["Push-ups"]["reps"], 12)
            self.assertEqual(len(first.recent_wellbeing_events()), 2)

    def test_manifest_only_entity_push_pull_and_tombstone(self) -> None:
        sync_config_path = Path(self.temp_dir.name) / "sync.yaml"
        sync_config_path.write_text(
            "version: 1\n"
            "entities:\n"
            "  custom_items:\n"
            "    table: custom_items\n"
            "    local_id: id\n"
            "    uuid: uuid\n"
            "    created_at: created_at\n"
            "    updated_at: updated_at\n"
            "    deleted_at: deleted_at\n"
            "    user_id: user_id\n"
            "    device_id: device_id\n",
            encoding="utf-8",
        )
        with patch("api.app.SYNC_CONFIG_PATH", sync_config_path):
            register_response = self.client.post(
                "/api/sync/v1/devices/register",
                json={
                    "user": {"id": "custom-user", "name": "Custom User"},
                    "device": {
                        "id": "custom-device",
                        "name": "Custom Device",
                        "type": "work",
                    },
                },
            )
            token = register_response.json()["device_token"]
            headers = {"Authorization": f"Bearer {token}"}
            mismatch = self.client.post(
                "/api/sync/v1/push",
                headers=headers,
                json={
                    "device_id": "custom-device",
                    "user_id": "custom-user",
                    "supported_entities": ["stale_items"],
                    "client_cursor": None,
                    "batch_id": "custom-push-mismatch",
                    "changes": {},
                },
            )
            self.assertEqual(mismatch.status_code, 409)
            first_push = self.client.post(
                "/api/sync/v1/push",
                headers=headers,
                json={
                    "device_id": "custom-device",
                    "user_id": "custom-user",
                    "supported_entities": ["custom_items"],
                    "client_cursor": None,
                    "batch_id": "custom-push-1",
                    "changes": {
                        "custom_items": [
                            {
                                "id": 88,
                                "uuid": "custom-row-1",
                                "user_id": "forged-user",
                                "device_id": "forged-device",
                                "created_at": "2026-07-11T10:00:00+00:00",
                                "updated_at": "2026-07-11T10:00:00+00:00",
                                "title": "Opaque row",
                            }
                        ]
                    },
                },
            )
            self.assertEqual(first_push.status_code, 200)
            first_pull = self.client.post(
                "/api/sync/v1/pull",
                headers=headers,
                json={
                    "device_id": "custom-device",
                    "user_id": "custom-user",
                    "supported_entities": ["custom_items"],
                    "cursor": None,
                    "limit": 10,
                },
            )
            self.assertEqual(first_pull.status_code, 200)
            first_page = first_pull.json()
            row = first_page["changes"]["custom_items"][0]
            self.assertNotIn("id", row)
            self.assertEqual(row["user_id"], "custom-user")
            self.assertEqual(row["device_id"], "custom-device")

            second_push = self.client.post(
                "/api/sync/v1/push",
                headers=headers,
                json={
                    "device_id": "custom-device",
                    "user_id": "custom-user",
                    "supported_entities": ["custom_items"],
                    "client_cursor": first_push.json()["next_push_cursor"],
                    "batch_id": "custom-push-2",
                    "changes": {
                        "custom_items": [
                            {
                                "uuid": "custom-row-1",
                                "created_at": "2026-07-11T10:00:00+00:00",
                                "updated_at": "2026-07-11T11:00:00+00:00",
                                "deleted_at": "2026-07-11T11:00:00+00:00",
                                "title": "Opaque row",
                            }
                        ]
                    },
                },
            )
            self.assertEqual(second_push.status_code, 200)
            second_pull = self.client.post(
                "/api/sync/v1/pull",
                headers=headers,
                json={
                    "device_id": "custom-device",
                    "user_id": "custom-user",
                    "supported_entities": ["custom_items"],
                    "cursor": first_page["next_cursor"],
                    "limit": 10,
                },
            )

        self.assertEqual(second_pull.status_code, 200)
        tombstones = second_pull.json()["changes"]["tombstones"]
        self.assertEqual(tombstones[0]["entity"], "custom_items")
        self.assertEqual(tombstones[0]["id"], "custom-row-1")

    def test_legacy_server_rows_are_migrated_to_generic_pull_store(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "legacy-user", "name": "Legacy User"},
                "device": {
                    "id": "legacy-device",
                    "name": "Legacy Device",
                    "type": "work",
                },
            },
        )
        token = register_response.json()["device_token"]
        headers = {"Authorization": f"Bearer {token}"}

        with sqlite3.connect(self.db_path) as connection:
            connection.execute("DELETE FROM sync_entity_migrations")
            connection.execute(
                """INSERT INTO sync_sessions (
                    uuid, user_id, device_id, created_at, updated_at,
                    deleted_at, payload_json
                ) VALUES (?, ?, ?, ?, ?, NULL, ?)""",
                (
                    "legacy-session",
                    "legacy-user",
                    "legacy-device",
                    "2026-07-11T10:00:00+00:00",
                    "2026-07-11T10:00:00+00:00",
                    '{"uuid":"legacy-session","created_at":"2026-07-11T10:00:00+00:00",'
                    '"updated_at":"2026-07-11T10:00:00+00:00","app_name":"Code"}',
                ),
            )

        pull_response = self.client.post(
            "/api/sync/v1/pull",
            headers=headers,
            json={
                "device_id": "legacy-device",
                "user_id": "legacy-user",
                "cursor": None,
                "limit": 10,
            },
        )

        self.assertEqual(pull_response.status_code, 200)
        sessions = pull_response.json()["changes"]["sessions"]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["uuid"], "legacy-session")

    def test_register_push_pull_and_idempotent_batch(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-1", "name": "Parashar"},
                "device": {
                    "id": "device-1",
                    "name": "Office Laptop",
                    "type": "work",
                    "hostname": "LAT-001",
                    "category": "employer",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)
        token = register_response.json()["device_token"]
        auth_headers = {"Authorization": f"Bearer {token}"}

        push_payload = {
            "device_id": "device-1",
            "user_id": "user-1",
            "client_cursor": None,
            "batch_id": "batch-1",
            "changes": {
                "sessions": [
                    {
                        "uuid": "sess-1",
                        "user_id": "user-1",
                        "device_id": "device-1",
                        "created_at": "2026-07-11T10:00:00+00:00",
                        "updated_at": "2026-07-11T10:00:00+00:00",
                        "app_name": "Code",
                        "duration_sec": 600,
                    }
                ],
                "journal_entries": [
                    {
                        "uuid": "journal-1",
                        "user_id": "user-1",
                        "device_id": "device-1",
                        "created_at": "2026-07-11T10:05:00+00:00",
                        "updated_at": "2026-07-11T10:05:00+00:00",
                        "title": "Incident note",
                    }
                ],
                "daily_reflections": [
                    {
                        "uuid": "refl-1",
                        "user_id": "user-1",
                        "device_id": "device-1",
                        "date": "2026-07-11",
                        "created_at": "2026-07-11T12:00:00+00:00",
                        "updated_at": "2026-07-11T12:00:00+00:00",
                        "wins": "Completed sync",
                    }
                ],
            },
        }

        push_response = self.client.post(
            "/api/sync/v1/push",
            json=push_payload,
            headers=auth_headers,
        )
        self.assertEqual(push_response.status_code, 200)
        push_json = push_response.json()
        self.assertEqual(push_json["accepted"]["sessions"], 1)
        self.assertEqual(push_json["accepted"]["journal_entries"], 1)
        self.assertEqual(push_json["accepted"]["daily_reflections"], 1)

        # Same batch replay should return same response body.
        replay_response = self.client.post(
            "/api/sync/v1/push",
            json=push_payload,
            headers=auth_headers,
        )
        self.assertEqual(replay_response.status_code, 200)
        self.assertEqual(replay_response.json(), push_json)

        pull_response = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "cursor": None,
                "limit": 1000,
            },
            headers=auth_headers,
        )
        self.assertEqual(pull_response.status_code, 200)
        pull_json = pull_response.json()
        self.assertEqual(len(pull_json["changes"]["sessions"]), 1)
        self.assertEqual(len(pull_json["changes"]["journal_entries"]), 1)
        self.assertEqual(len(pull_json["changes"]["daily_reflections"]), 1)

    def test_push_rejects_invalid_token(self) -> None:
        response = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "client_cursor": None,
                "batch_id": "batch-x",
                "changes": {},
            },
            headers={"Authorization": "Bearer invalid"},
        )
        self.assertEqual(response.status_code, 401)

    def test_pull_uses_global_cursor_paging(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-1", "name": "Parashar"},
                "device": {
                    "id": "device-1",
                    "name": "Office Laptop",
                    "type": "work",
                    "hostname": "LAT-001",
                    "category": "employer",
                },
            },
        )
        token = register_response.json()["device_token"]
        auth_headers = {"Authorization": f"Bearer {token}"}

        push_response = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "client_cursor": None,
                "batch_id": "batch-global-page",
                "changes": {
                    "sessions": [
                        {
                            "uuid": "sess-1",
                            "created_at": "2026-07-11T10:00:00+00:00",
                            "updated_at": "2026-07-11T10:00:00+00:00",
                            "app_name": "Code",
                            "duration_sec": 600,
                        }
                    ],
                    "journal_entries": [
                        {
                            "uuid": "journal-1",
                            "created_at": "2026-07-11T10:01:00+00:00",
                            "updated_at": "2026-07-11T10:01:00+00:00",
                            "title": "Note",
                        },
                        {
                            "uuid": "journal-2",
                            "created_at": "2026-07-11T10:02:00+00:00",
                            "updated_at": "2026-07-11T10:02:00+00:00",
                            "title": "Another note",
                        },
                        {
                            "uuid": "journal-3",
                            "created_at": "2026-07-11T10:03:00+00:00",
                            "updated_at": "2026-07-11T10:03:00+00:00",
                            "title": "Later note",
                        },
                        {
                            "uuid": "journal-4",
                            "created_at": "2026-07-11T10:04:00+00:00",
                            "updated_at": "2026-07-11T10:04:00+00:00",
                            "title": "Final note",
                        },
                    ],
                    "daily_reflections": [
                        {
                            "uuid": "refl-1",
                            "date": "2026-07-11",
                            "created_at": "2026-07-11T10:02:00+00:00",
                            "updated_at": "2026-07-11T10:02:00+00:00",
                            "wins": "Done",
                        }
                    ],
                },
            },
            headers=auth_headers,
        )
        self.assertEqual(push_response.status_code, 200)

        pull_page_1 = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "cursor": None,
                "limit": 2,
            },
            headers=auth_headers,
        )
        self.assertEqual(pull_page_1.status_code, 200)
        page_1 = pull_page_1.json()
        total_1 = (
            len(page_1["changes"]["sessions"])
            + len(page_1["changes"]["journal_entries"])
            + len(page_1["changes"]["daily_reflections"])
            + len(page_1["changes"]["tombstones"])
        )
        self.assertEqual(total_1, 2)
        self.assertTrue(page_1["has_more"])

        pull_page_2 = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "cursor": page_1["next_cursor"],
                "limit": 2,
            },
            headers=auth_headers,
        )
        self.assertEqual(pull_page_2.status_code, 200)
        page_2 = pull_page_2.json()
        total_2 = (
            len(page_2["changes"]["sessions"])
            + len(page_2["changes"]["journal_entries"])
            + len(page_2["changes"]["daily_reflections"])
            + len(page_2["changes"]["tombstones"])
        )
        self.assertEqual(total_2, 2)
        self.assertTrue(page_2["has_more"])

        pull_page_3 = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "cursor": page_2["next_cursor"],
                "limit": 2,
            },
            headers=auth_headers,
        )
        self.assertEqual(pull_page_3.status_code, 200)
        page_3 = pull_page_3.json()
        self.assertFalse(page_3["has_more"])
        rows = [
            row["uuid"]
            for page in (page_1, page_2, page_3)
            for entity in ("sessions", "journal_entries", "daily_reflections")
            for row in page["changes"][entity]
        ]
        self.assertCountEqual(
            rows,
            ["sess-1", "journal-1", "journal-2", "journal-3", "journal-4", "refl-1"],
        )
        self.assertIn(
            "journal-4", [row["uuid"] for row in page_3["changes"]["journal_entries"]]
        )

        repository = MagicMock()
        repository.sync_entities = load_sync_entities()
        sync_client = MagicMock()
        sync_client.pull.side_effect = lambda payload: self.client.post(
            "/api/sync/v1/pull", json=payload, headers=auth_headers
        ).json()
        worker = SyncWorker(repository, sync_client, SyncWorkerSettings(pull_limit=2))
        summary = worker._pull_changes(
            device_id="device-1", user_id="user-1", initial_cursor=None
        )
        self.assertEqual(summary["pages"], 3)
        self.assertEqual(summary["journal_entries"], 4)
        self.assertTrue(
            any(
                call.args[0] == "journal_entries"
                and call.args[1]["uuid"] == "journal-4"
                for call in repository.upsert_sync_entity.call_args_list
            )
        )

        legacy_page = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "cursor": "2026-07-11T10:01:00+00:00|journal-1",
                "limit": 1,
            },
            headers=auth_headers,
        )
        self.assertEqual(legacy_page.status_code, 200)
        self.assertTrue(legacy_page.json()["has_more"])

    def test_sync_health_and_two_device_conflict_resolution(self) -> None:
        register_device_1 = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-1", "name": "Parashar"},
                "device": {
                    "id": "device-1",
                    "name": "Office Laptop",
                    "type": "work",
                    "hostname": "LAT-001",
                    "category": "employer",
                },
            },
        )
        register_device_2 = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-1", "name": "Parashar"},
                "device": {
                    "id": "device-2",
                    "name": "Home PC",
                    "type": "personal",
                    "hostname": "HOME-001",
                    "category": "personal",
                },
            },
        )
        self.assertEqual(register_device_1.status_code, 200)
        self.assertEqual(register_device_2.status_code, 200)

        token_1 = register_device_1.json()["device_token"]
        token_2 = register_device_2.json()["device_token"]
        headers_1 = {"Authorization": f"Bearer {token_1}"}
        headers_2 = {"Authorization": f"Bearer {token_2}"}

        push_old = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "client_cursor": None,
                "batch_id": "batch-conflict-1",
                "changes": {
                    "sessions": [],
                    "journal_entries": [
                        {
                            "uuid": "journal-conflict-1",
                            "created_at": "2026-07-11T08:00:00+00:00",
                            "updated_at": "2026-07-11T08:00:00+00:00",
                            "title": "Conflict Entry",
                            "notes": "Old value",
                        }
                    ],
                    "daily_reflections": [],
                },
            },
            headers=headers_1,
        )
        self.assertEqual(push_old.status_code, 200)

        push_new = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-2",
                "user_id": "user-1",
                "client_cursor": None,
                "batch_id": "batch-conflict-2",
                "changes": {
                    "sessions": [],
                    "journal_entries": [
                        {
                            "uuid": "journal-conflict-1",
                            "created_at": "2026-07-11T08:00:00+00:00",
                            "updated_at": "2026-07-11T09:00:00+00:00",
                            "title": "Conflict Entry",
                            "notes": "New value",
                        }
                    ],
                    "daily_reflections": [],
                },
            },
            headers=headers_2,
        )
        self.assertEqual(push_new.status_code, 200)

        pull_after_conflict = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-1",
                "user_id": "user-1",
                "cursor": None,
                "limit": 100,
            },
            headers=headers_1,
        )
        self.assertEqual(pull_after_conflict.status_code, 200)
        pulled = pull_after_conflict.json()["changes"]["journal_entries"]
        self.assertEqual(len(pulled), 1)
        self.assertEqual(pulled[0]["notes"], "New value")

        health_response = self.client.get("/api/sync/health")
        self.assertEqual(health_response.status_code, 200)
        health = health_response.json()
        self.assertTrue(health["enabled"])
        self.assertEqual(health["registered_devices"], 2)
        self.assertEqual(health["active_tokens"], 2)
        self.assertIn("push_success_rate", health)
        self.assertIn("push_conflict_rate", health)
        self.assertIn("avg_push_latency_ms", health)
        self.assertIn("synced_devices", health)
        self.assertIn("unsynced_devices", health)
        self.assertIn("pending_pull_rows", health)
        self.assertIn("pending_sessions", health)
        self.assertIn("pending_journal_entries", health)
        self.assertIn("pending_reflections", health)
        self.assertIn("sync_failures", health)
        self.assertIn("recent_errors", health)
        self.assertIn("device_statuses", health)
        self.assertEqual(len(health["device_statuses"]), 2)

    def test_sync_health_reports_pending_pull_counts(self) -> None:
        register_device_1 = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-pending", "name": "Pending User"},
                "device": {
                    "id": "device-pending-1",
                    "name": "Pending Source",
                    "type": "work",
                    "hostname": "PD-1",
                    "category": "linux",
                },
            },
        )
        register_device_2 = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-pending", "name": "Pending User"},
                "device": {
                    "id": "device-pending-2",
                    "name": "Pending Target",
                    "type": "work",
                    "hostname": "PD-2",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(register_device_1.status_code, 200)
        self.assertEqual(register_device_2.status_code, 200)

        token_1 = register_device_1.json()["device_token"]
        push_response = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-pending-1",
                "user_id": "user-pending",
                "client_cursor": None,
                "batch_id": "batch-pending-health-1",
                "changes": {
                    "sessions": [
                        {
                            "uuid": "sess-pending-1",
                            "created_at": "2026-07-11T10:00:00+00:00",
                            "updated_at": "2026-07-11T10:00:00+00:00",
                            "app_name": "Code",
                            "duration_sec": 300,
                        }
                    ],
                    "journal_entries": [
                        {
                            "uuid": "journal-pending-1",
                            "created_at": "2026-07-11T10:05:00+00:00",
                            "updated_at": "2026-07-11T10:05:00+00:00",
                            "title": "Pending journal",
                        }
                    ],
                    "daily_reflections": [
                        {
                            "uuid": "reflection-pending-1",
                            "date": "2026-07-11",
                            "created_at": "2026-07-11T10:10:00+00:00",
                            "updated_at": "2026-07-11T10:10:00+00:00",
                            "wins": "Pending reflection",
                        }
                    ],
                },
            },
            headers={"Authorization": f"Bearer {token_1}"},
        )
        self.assertEqual(push_response.status_code, 200)

        health_response = self.client.get("/api/sync/health")
        self.assertEqual(health_response.status_code, 200)
        health = health_response.json()
        self.assertGreaterEqual(health["pending_pull_rows"], 3)
        self.assertGreaterEqual(health["pending_sessions"], 1)
        self.assertGreaterEqual(health["pending_journal_entries"], 1)
        self.assertGreaterEqual(health["pending_reflections"], 1)
        device_two = next(
            item
            for item in health["device_statuses"]
            if item["device_id"] == "device-pending-2"
        )
        self.assertGreaterEqual(device_two["pending_pull_rows"], 3)

    def test_sync_errors_endpoint_lists_failed_requests(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-error", "name": "Error User"},
                "device": {
                    "id": "device-error-1",
                    "name": "Error Device",
                    "type": "work",
                    "hostname": "ER-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)

        failed_push = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-error-1",
                "user_id": "user-error",
                "client_cursor": None,
                "batch_id": "batch-error-1",
                "changes": {},
            },
            headers={"Authorization": "Bearer invalid-token"},
        )
        self.assertEqual(failed_push.status_code, 401)

        errors_response = self.client.get("/api/sync/errors")
        self.assertEqual(errors_response.status_code, 200)
        body = errors_response.json()
        self.assertGreaterEqual(body["count"], 1)
        self.assertEqual(body["errors"][0]["endpoint"], "/api/sync/v1/push")
        self.assertEqual(body["errors"][0]["status_code"], 401)

    def test_retry_storm_duplicate_batch_id_is_idempotent(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-1", "name": "Parashar"},
                "device": {
                    "id": "device-1",
                    "name": "Office Laptop",
                    "type": "work",
                    "hostname": "LAT-001",
                    "category": "employer",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)
        token = register_response.json()["device_token"]
        auth_headers = {"Authorization": f"Bearer {token}"}

        push_payload = {
            "device_id": "device-1",
            "user_id": "user-1",
            "client_cursor": None,
            "batch_id": "batch-retry-storm-1",
            "changes": {
                "sessions": [
                    {
                        "uuid": "sess-storm-1",
                        "created_at": "2026-07-11T10:00:00+00:00",
                        "updated_at": "2026-07-11T10:00:00+00:00",
                        "app_name": "Code",
                        "duration_sec": 600,
                    }
                ],
                "journal_entries": [],
                "daily_reflections": [],
            },
        }

        first_response = self.client.post(
            "/api/sync/v1/push",
            json=push_payload,
            headers=auth_headers,
        )
        self.assertEqual(first_response.status_code, 200)
        first_body = first_response.json()

        for _ in range(30):
            replay_response = self.client.post(
                "/api/sync/v1/push",
                json=push_payload,
                headers=auth_headers,
            )
            self.assertEqual(replay_response.status_code, 200)
            self.assertEqual(replay_response.json(), first_body)

        health = self.client.get("/api/sync/health").json()
        self.assertEqual(health["push_requests_total"], 31)
        self.assertEqual(health["push_conflict_rate"], 0.0)
        self.assertEqual(health["push_success_rate"], 1.0)

    @unittest.skipUnless(
        os.getenv("WORKGRAPH_RUN_LOAD_TESTS") == "1",
        "Set WORKGRAPH_RUN_LOAD_TESTS=1 to run 100k batch push safety test.",
    )
    def test_load_batch_push_100k_sessions(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-load", "name": "Load Tester"},
                "device": {
                    "id": "device-load",
                    "name": "Load Device",
                    "type": "work",
                    "hostname": "LOAD-001",
                    "category": "test",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)
        token = register_response.json()["device_token"]
        auth_headers = {"Authorization": f"Bearer {token}"}

        sessions = [
            {
                "uuid": f"sess-load-{i}",
                "created_at": "2026-07-11T10:00:00+00:00",
                "updated_at": f"2026-07-11T10:00:{i % 60:02d}+00:00",
                "app_name": "Code",
                "duration_sec": 60,
            }
            for i in range(100_000)
        ]

        push_response = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-load",
                "user_id": "user-load",
                "client_cursor": None,
                "batch_id": "batch-load-100k",
                "changes": {
                    "sessions": sessions,
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers=auth_headers,
        )
        self.assertEqual(push_response.status_code, 200)
        body = push_response.json()
        self.assertEqual(body["accepted"]["sessions"], 100_000)

    def test_pull_is_scoped_to_user_and_metadata_endpoints_work(self) -> None:
        reg_user_1 = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-a", "name": "User A"},
                "device": {
                    "id": "device-a1",
                    "name": "A Laptop",
                    "type": "work",
                    "hostname": "A-1",
                    "category": "linux",
                },
            },
        )
        reg_user_2 = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-b", "name": "User B"},
                "device": {
                    "id": "device-b1",
                    "name": "B Laptop",
                    "type": "work",
                    "hostname": "B-1",
                    "category": "windows",
                },
            },
        )
        self.assertEqual(reg_user_1.status_code, 200)
        self.assertEqual(reg_user_2.status_code, 200)

        token_a = reg_user_1.json()["device_token"]
        token_b = reg_user_2.json()["device_token"]

        push_a = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-a1",
                "user_id": "user-a",
                "client_cursor": None,
                "batch_id": "batch-a",
                "changes": {
                    "sessions": [
                        {
                            "uuid": "sess-a",
                            "created_at": "2026-07-11T10:00:00+00:00",
                            "updated_at": "2026-07-11T10:00:00+00:00",
                            "start_time": "2026-07-11T10:00:00+00:00",
                            "end_time": "2026-07-11T10:30:00+00:00",
                            "duration_sec": 1800,
                            "app_name": "Code",
                        }
                    ],
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        push_b = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-b1",
                "user_id": "user-b",
                "client_cursor": None,
                "batch_id": "batch-b",
                "changes": {
                    "sessions": [
                        {
                            "uuid": "sess-b",
                            "created_at": "2026-07-11T11:00:00+00:00",
                            "updated_at": "2026-07-11T11:00:00+00:00",
                            "start_time": "2026-07-11T11:00:00+00:00",
                            "end_time": "2026-07-11T11:45:00+00:00",
                            "duration_sec": 2700,
                            "app_name": "Browser",
                        }
                    ],
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(push_a.status_code, 200)
        self.assertEqual(push_b.status_code, 200)

        pull_a = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-a1",
                "user_id": "user-a",
                "cursor": None,
                "limit": 100,
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(pull_a.status_code, 200)
        sessions_a = pull_a.json()["changes"]["sessions"]
        self.assertEqual(len(sessions_a), 1)
        self.assertEqual(sessions_a[0]["uuid"], "sess-a")

        users_response = self.client.get("/api/sync/users")
        self.assertEqual(users_response.status_code, 200)
        self.assertGreaterEqual(len(users_response.json()["users"]), 2)

        devices_response = self.client.get(
            "/api/sync/devices", params={"user_id": "user-a"}
        )
        self.assertEqual(devices_response.status_code, 200)
        devices = devices_response.json()["devices"]
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["device_id"], "device-a1")

    def test_sync_stats_endpoint_and_api_stats_source_sync(self) -> None:
        session_end = datetime.now(UTC).replace(microsecond=0)
        session_start = session_end - timedelta(hours=1)
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-sync", "name": "Sync User"},
                "device": {
                    "id": "device-sync-1",
                    "name": "Sync Laptop",
                    "type": "work",
                    "hostname": "SYNC-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)
        token = register_response.json()["device_token"]

        push_response = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-sync-1",
                "user_id": "user-sync",
                "client_cursor": None,
                "batch_id": "batch-sync-stats-1",
                "changes": {
                    "sessions": [
                        {
                            "uuid": "sess-sync-1",
                            "created_at": session_start.isoformat(),
                            "updated_at": session_end.isoformat(),
                            "start_time": session_start.isoformat(),
                            "end_time": session_end.isoformat(),
                            "duration_sec": 3600,
                            "app_name": "Code",
                            "tag": "Build",
                            "git_repo": "workgraph",
                            "focus_seconds": 1200,
                            "meeting_seconds": 300,
                            "context_switches": 5,
                        }
                    ],
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(push_response.status_code, 200)

        stats_response = self.client.get(
            "/api/sync/stats",
            params={"user_id": "user-sync", "days": 3650},
        )
        self.assertEqual(stats_response.status_code, 200)
        stats = stats_response.json()
        self.assertEqual(stats["total_seconds"], 3600)
        self.assertEqual(stats["meeting_seconds"], 300)
        self.assertIn("Build", stats["tag_stats"])

        api_stats_sync = self.client.get(
            "/api/stats",
            params={"source": "sync", "user_id": "user-sync", "days": 30},
        )
        self.assertEqual(api_stats_sync.status_code, 200)
        body = api_stats_sync.json()
        self.assertEqual(body["total_seconds"], 3600)
        self.assertIn("Code", body["app_stats"])

    def test_same_uuid_allowed_for_different_users(self) -> None:
        reg_a = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-dup-a", "name": "User A"},
                "device": {
                    "id": "device-dup-a",
                    "name": "Laptop A",
                    "type": "work",
                    "hostname": "A",
                    "category": "linux",
                },
            },
        )
        reg_b = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-dup-b", "name": "User B"},
                "device": {
                    "id": "device-dup-b",
                    "name": "Laptop B",
                    "type": "work",
                    "hostname": "B",
                    "category": "windows",
                },
            },
        )
        self.assertEqual(reg_a.status_code, 200)
        self.assertEqual(reg_b.status_code, 200)

        token_a = reg_a.json()["device_token"]
        token_b = reg_b.json()["device_token"]

        shared_uuid = "sess-shared-uuid"
        push_a = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-dup-a",
                "user_id": "user-dup-a",
                "client_cursor": None,
                "batch_id": "batch-dup-a",
                "changes": {
                    "sessions": [
                        {
                            "uuid": shared_uuid,
                            "created_at": "2026-07-11T10:00:00+00:00",
                            "updated_at": "2026-07-11T10:00:00+00:00",
                            "start_time": "2026-07-11T10:00:00+00:00",
                            "end_time": "2026-07-11T10:30:00+00:00",
                            "duration_sec": 1800,
                        }
                    ],
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        push_b = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-dup-b",
                "user_id": "user-dup-b",
                "client_cursor": None,
                "batch_id": "batch-dup-b",
                "changes": {
                    "sessions": [
                        {
                            "uuid": shared_uuid,
                            "created_at": "2026-07-11T11:00:00+00:00",
                            "updated_at": "2026-07-11T11:00:00+00:00",
                            "start_time": "2026-07-11T11:00:00+00:00",
                            "end_time": "2026-07-11T11:20:00+00:00",
                            "duration_sec": 1200,
                        }
                    ],
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(push_a.status_code, 200)
        self.assertEqual(push_b.status_code, 200)

        pull_a = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-dup-a",
                "user_id": "user-dup-a",
                "cursor": None,
                "limit": 100,
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        pull_b = self.client.post(
            "/api/sync/v1/pull",
            json={
                "device_id": "device-dup-b",
                "user_id": "user-dup-b",
                "cursor": None,
                "limit": 100,
            },
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(pull_a.status_code, 200)
        self.assertEqual(pull_b.status_code, 200)
        self.assertEqual(len(pull_a.json()["changes"]["sessions"]), 1)
        self.assertEqual(len(pull_b.json()["changes"]["sessions"]), 1)

    def test_sync_rollup_rebuild_endpoint(self) -> None:
        reg = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-rebuild", "name": "Rebuilder"},
                "device": {
                    "id": "device-rebuild-1",
                    "name": "Rebuild Device",
                    "type": "work",
                    "hostname": "RB-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(reg.status_code, 200)
        token = reg.json()["device_token"]

        push = self.client.post(
            "/api/sync/v1/push",
            json={
                "device_id": "device-rebuild-1",
                "user_id": "user-rebuild",
                "client_cursor": None,
                "batch_id": "batch-rebuild-1",
                "changes": {
                    "sessions": [
                        {
                            "uuid": "sess-rebuild-1",
                            "created_at": "2026-07-10T10:00:00+00:00",
                            "updated_at": "2026-07-10T10:00:00+00:00",
                            "start_time": "2026-07-10T10:00:00+00:00",
                            "end_time": "2026-07-10T10:30:00+00:00",
                            "duration_sec": 1800,
                        }
                    ],
                    "journal_entries": [],
                    "daily_reflections": [],
                },
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(push.status_code, 200)

        rebuild = self.client.post(
            "/api/sync/rollups/rebuild",
            params={"user_id": "user-rebuild"},
        )
        self.assertEqual(rebuild.status_code, 200)
        self.assertGreaterEqual(rebuild.json()["rebuilt_rows"], 1)

    def test_mode_aware_device_register_standalone_and_sync_server(self) -> None:
        standalone_response = self.client.post(
            "/api/device/register",
            json={
                "mode": "standalone",
                "user": {"id": "user-standalone", "name": "Standalone User"},
                "device": {
                    "id": "device-standalone-1",
                    "name": "Standalone Laptop",
                    "type": "personal",
                    "hostname": "ST-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(standalone_response.status_code, 200)
        self.assertTrue(standalone_response.json()["registered"])
        self.assertIsNone(standalone_response.json()["device_token"])

        server_response = self.client.post(
            "/api/device/register",
            json={
                "mode": "sync-server",
                "user": {"id": "user-sync-server", "name": "Server User"},
                "device": {
                    "id": "device-sync-server-1",
                    "name": "Server Laptop",
                    "type": "work",
                    "hostname": "SV-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(server_response.status_code, 200)
        self.assertTrue(server_response.json()["registered"])
        self.assertTrue(server_response.json()["device_token"])

    def test_mode_aware_device_register_sync_client_requires_base_url(self) -> None:
        response = self.client.post(
            "/api/device/register",
            json={
                "mode": "sync-client",
                "user": {"id": "user-client", "name": "Client User"},
                "device": {
                    "id": "device-client-1",
                    "name": "Client Device",
                    "type": "work",
                    "hostname": "CL-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_mode_aware_device_register_sync_client_forwards_registration(self) -> None:
        mock_response = MagicMock()
        mock_response.read.return_value = (
            b'{"device_token":"remote-token","server_time":"2026-07-12T00:00:00+00:00"}'
        )
        context_manager = MagicMock()
        context_manager.__enter__.return_value = mock_response
        context_manager.__exit__.return_value = None

        with patch(
            "api.app.urllib_request.urlopen", return_value=context_manager
        ) as mocked_urlopen:
            response = self.client.post(
                "/api/device/register",
                json={
                    "mode": "sync-client",
                    "sync_base_url": "http://127.0.0.1:8000",
                    "user": {"id": "user-client", "name": "Client User"},
                    "device": {
                        "id": "device-client-2",
                        "name": "Client Device 2",
                        "type": "work",
                        "hostname": "CL-2",
                        "category": "linux",
                    },
                },
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["device_token"], "remote-token")
        mocked_urlopen.assert_called_once()

    def test_dashboard_mode_is_enforced_from_settings(self) -> None:
        bootstrap = self.client.post(
            "/api/device/register",
            json={
                "mode": "standalone",
                "user": {"id": "user-bootstrap", "name": "Bootstrap User"},
                "device": {
                    "id": "device-bootstrap-1",
                    "name": "Bootstrap Device",
                    "type": "personal",
                    "hostname": "BP-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(bootstrap.status_code, 200)

        with patch("api.app._configured_dashboard_mode", return_value="standalone"):
            local_response = self.client.get("/")
            self.assertEqual(local_response.status_code, 200)
            self.assertIn("Configured Mode", local_response.text)
            self.assertIn("standalone", local_response.text)

            attempted_override = self.client.get("/?mode=sync-server")
            self.assertEqual(attempted_override.status_code, 200)
            self.assertIn("standalone", attempted_override.text)

    def test_api_stats_uses_configured_mode_over_query_source(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-mode-sync", "name": "Mode Sync User"},
                "device": {
                    "id": "device-mode-sync-1",
                    "name": "Mode Sync Device",
                    "type": "work",
                    "hostname": "MS-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)

        with patch("api.app._configured_dashboard_mode", return_value="sync-server"):
            response = self.client.get(
                "/api/stats",
                params={"source": "local", "user_id": "user-mode-sync", "days": 7},
            )
            self.assertEqual(response.status_code, 200)
            body = response.json()
            self.assertIn("total_seconds", body)

    def test_dashboard_sync_server_mode_uses_aggregated_template(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-server-dash", "name": "Server Dash User"},
                "device": {
                    "id": "device-server-dash-1",
                    "name": "Server Dash Device",
                    "type": "work",
                    "hostname": "SD-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)

        with patch("api.app._configured_dashboard_mode", return_value="sync-server"):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Sync Server Dashboard", response.text)
        self.assertNotIn(">Journal<", response.text)

    def test_sync_server_mode_disables_journal_routes(self) -> None:
        with patch("api.app._configured_dashboard_mode", return_value="sync-server"):
            journal_page = self.client.get("/journal")
            self.assertEqual(journal_page.status_code, 404)

            journal_api = self.client.get("/api/journal")
            self.assertEqual(journal_api.status_code, 404)

            reflections_api = self.client.get("/api/reflections")
            self.assertEqual(reflections_api.status_code, 404)

            work_events_api = self.client.get("/api/work-events")
            self.assertEqual(work_events_api.status_code, 404)

    def test_sync_server_mode_keeps_timeline_available(self) -> None:
        register_response = self.client.post(
            "/api/sync/v1/devices/register",
            json={
                "user": {"id": "user-server-timeline", "name": "Server Timeline User"},
                "device": {
                    "id": "device-server-timeline-1",
                    "name": "Server Timeline Device",
                    "type": "work",
                    "hostname": "ST-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(register_response.status_code, 200)

        with patch("api.app._configured_dashboard_mode", return_value="sync-server"):
            timeline_response = self.client.get("/timeline")

        self.assertEqual(timeline_response.status_code, 200)
        self.assertIn("Activity Timeline", timeline_response.text)
        self.assertNotIn(">Journal<", timeline_response.text)

    def test_dashboard_sync_client_shows_status_when_registered(self) -> None:
        bootstrap = self.client.post(
            "/api/device/register",
            json={
                "mode": "standalone",
                "user": {"id": "user-bootstrap", "name": "Bootstrap User"},
                "device": {
                    "id": "device-bootstrap-1",
                    "name": "Bootstrap Device",
                    "type": "personal",
                    "hostname": "BP-1",
                    "category": "linux",
                },
            },
        )
        self.assertEqual(bootstrap.status_code, 200)

        with (
            patch(
                "api.app._configured_sync_client_status",
                return_value={
                    "registered": True,
                    "sync_base_url": "http://127.0.0.1:8000",
                    "last_synced_at": "2026-07-12T12:34:56+00:00",
                    "device_id": "device-client-1",
                    "user_id": "user-client-1",
                },
            ),
            patch("api.app._configured_dashboard_mode", return_value="sync-client"),
        ):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Sync Client Status", response.text)
        self.assertIn("Last Synced:", response.text)
        self.assertNotIn("Sync Health", response.text)
        self.assertNotIn("Register On Sync Server", response.text)
        self.assertNotIn("Registered Devices", response.text)
        self.assertNotIn("Active Tokens", response.text)
        self.assertNotIn("No devices registered yet.", response.text)
        self.assertNotIn("User ID:", response.text)
        self.assertNotIn("Device ID:", response.text)


if __name__ == "__main__":
    unittest.main()
