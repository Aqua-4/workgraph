import json
import sqlite3
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from db.repository import ActivityRepository
from services.tag_review import (
    build_tag_review_group_page,
    select_tag_review_group_sessions,
)
from workgraph.models import ActivitySession


class ActivityRepositoryTests(unittest.TestCase):
    def test_wellbeing_migration_queues_only_new_events(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"
            with sqlite3.connect(db_path) as connection:
                connection.execute(
                    "CREATE TABLE wellbeing_events (id INTEGER PRIMARY KEY, "
                    "created_at TEXT NOT NULL, reminder_type TEXT NOT NULL, "
                    "action TEXT NOT NULL, exercise_name TEXT, metadata TEXT)"
                )
                connection.execute(
                    "INSERT INTO wellbeing_events (created_at, reminder_type, action) "
                    "VALUES (?, ?, ?)",
                    ("2026-01-01T00:00:00+00:00", "water", "water_complete"),
                )
            with ActivityRepository(
                db_path, user_id="user", device_id="device"
            ) as repo:
                repo.save_wellbeing_event(
                    created_at=datetime(2026, 12, 2, tzinfo=UTC),
                    reminder_type="workout",
                    action="workout_complete",
                    exercise_name="Push-ups",
                    metadata={"reps": 10},
                )
            with ActivityRepository(
                db_path, user_id="user", device_id="device"
            ) as repo:
                events = repo._connection.execute(
                    "SELECT uuid, sync_eligible FROM wellbeing_events ORDER BY id"
                ).fetchall()
                queued = repo._connection.execute(
                    "SELECT event_uuid FROM wellbeing_sync_outbox"
                ).fetchall()
            self.assertEqual([row["sync_eligible"] for row in events], [0, 1])
            self.assertEqual([row["event_uuid"] for row in queued], [events[1]["uuid"]])

    def test_wellbeing_event_and_outbox_write_are_atomic(self) -> None:
        with TemporaryDirectory() as temp_dir:
            with ActivityRepository(Path(temp_dir) / "activity.db") as repo:
                repo._connection.execute(
                    "CREATE TRIGGER reject_wellbeing_queue BEFORE INSERT "
                    "ON wellbeing_sync_outbox BEGIN SELECT RAISE(ABORT, 'no queue'); END"
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    repo.save_wellbeing_event(
                        created_at=datetime(2026, 12, 2, tzinfo=UTC),
                        reminder_type="water",
                        action="water_complete",
                    )
                self.assertEqual(repo.recent_wellbeing_events(), [])
                self.assertEqual(repo.pending_wellbeing_events(10), [])

    def test_wellbeing_records_ignore_other_users_and_deleted_events(self) -> None:
        with TemporaryDirectory() as temp_dir:
            with ActivityRepository(
                Path(temp_dir) / "activity.db", user_id="user", device_id="device"
            ) as repo:
                repo.save_wellbeing_event(
                    created_at=datetime(2026, 12, 2, tzinfo=UTC),
                    reminder_type="workout",
                    action="workout_complete",
                    exercise_name="Push-ups",
                    metadata={"reps": 10},
                )
                repo._connection.execute(
                    "UPDATE wellbeing_events SET deleted_at = ?", ("2026-12-03",)
                )
                repo._connection.execute(
                    "INSERT INTO wellbeing_events "
                    "(created_at, reminder_type, action, exercise_name, "
                    "metadata, user_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        "2026-12-02",
                        "workout",
                        "workout_complete",
                        "Push-ups",
                        '{"reps": 100}',
                        "other-user",
                    ),
                )
                self.assertEqual(repo.workout_records(), {})
                self.assertEqual(repo.recent_wellbeing_events(), [])

    def test_repository_saves_session(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"
            session = ActivitySession(
                start_time=datetime(2026, 7, 9, 10, 0, tzinfo=UTC),
                end_time=datetime(2026, 7, 9, 10, 5, tzinfo=UTC),
                duration_sec=300,
                app_name="Code",
                process_name="Code.exe",
                window_title="README.md",
                browser_domain=None,
                is_idle=False,
                idle_seconds=0,
                platform="windows",
                git_repo=None,
                git_branch=None,
                context_switches=0,
                tag=None,
            )

            with ActivityRepository(db_path) as repository:
                row_id = repository.save_session(session)
                rows = repository.recent_sessions()

        self.assertEqual(row_id, 1)
        self.assertEqual(rows[0]["app_name"], "Code")
        self.assertEqual(rows[0]["duration_sec"], 300)
        self.assertIsNotNone(rows[0]["uuid"])
        self.assertIsNotNone(rows[0]["user_id"])
        self.assertIsNotNone(rows[0]["device_id"])
        self.assertIsNotNone(rows[0]["updated_at"])

    def test_repository_saves_journal_entry(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                entry_id = repository.save_journal_entry(
                    created_at=datetime(2026, 7, 10, 15, 0, tzinfo=UTC),
                    start_time=datetime(2026, 7, 10, 10, 0, tzinfo=UTC),
                    end_time=datetime(2026, 7, 10, 12, 0, tzinfo=UTC),
                    title="Historical note",
                    notes="Network outage affected delivery.",
                    metadata={"labels": ["incident", "delivery"]},
                )
                entries = repository.recent_journal_entries(limit=10)

        self.assertEqual(entry_id, 1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Historical note")
        self.assertIsNotNone(entries[0]["uuid"])
        self.assertIsNotNone(entries[0]["user_id"])
        self.assertIsNotNone(entries[0]["device_id"])
        self.assertIsNotNone(entries[0]["updated_at"])

    def test_repository_correlated_sessions(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            inside = ActivitySession(
                start_time=datetime(2026, 7, 9, 10, 0, tzinfo=UTC),
                end_time=datetime(2026, 7, 9, 10, 30, tzinfo=UTC),
                duration_sec=1800,
                app_name="Code",
                process_name="Code",
                window_title="main.py",
                browser_domain=None,
                is_idle=False,
                idle_seconds=0,
                platform="linux",
                git_repo="workgraph",
                git_branch="main",
                context_switches=1,
                tag="Client Delivery",
            )
            outside = ActivitySession(
                start_time=datetime(2026, 7, 9, 14, 0, tzinfo=UTC),
                end_time=datetime(2026, 7, 9, 14, 30, tzinfo=UTC),
                duration_sec=1800,
                app_name="Chrome",
                process_name="chrome",
                window_title="docs",
                browser_domain="example.com",
                is_idle=False,
                idle_seconds=0,
                platform="linux",
                git_repo=None,
                git_branch=None,
                context_switches=0,
                tag=None,
            )

            with ActivityRepository(db_path) as repository:
                repository.save_session(inside)
                repository.save_session(outside)
                results = repository.correlated_sessions(
                    start_time=datetime(2026, 7, 9, 9, 45, tzinfo=UTC),
                    end_time=datetime(2026, 7, 9, 11, 0, tzinfo=UTC),
                )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["app_name"], "Code")

    def test_repository_upserts_reflection(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.upsert_daily_reflection(
                    date="2026-07-10",
                    wins="Finished dashboard",
                    problems="Slow review turnaround",
                    tomorrow="Prepare demo checklist",
                    energy=6,
                    stress=5,
                )
                repository.upsert_daily_reflection(
                    date="2026-07-10",
                    wins="Finished dashboard and tests",
                    problems="",
                    tomorrow="Demo dry run",
                    energy=7,
                    stress=4,
                )
                reflections = repository.reflections_between("2026-07-10", "2026-07-10")

        self.assertEqual(len(reflections), 1)
        self.assertEqual(reflections[0]["energy"], 7)
        self.assertIn("tests", reflections[0]["wins"])
        self.assertIsNotNone(reflections[0]["uuid"])
        self.assertIsNotNone(reflections[0]["user_id"])
        self.assertIsNotNone(reflections[0]["device_id"])

    def test_repository_upserts_sync_reflection_twice(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.upsert_sync_entity(
                    "daily_reflections",
                    {
                        "date": "2026-11-27",
                        "wins": "first",
                        "uuid": "reflection-uuid",
                        "created_at": "2026-11-27T10:00:00+00:00",
                        "updated_at": "2026-11-27T10:00:00+00:00",
                    },
                )
                repository.upsert_sync_entity(
                    "daily_reflections",
                    {
                        "date": "2026-11-27",
                        "wins": "second",
                        "uuid": "reflection-uuid",
                        "created_at": "2026-11-27T10:00:00+00:00",
                        "updated_at": "2026-11-27T11:00:00+00:00",
                    },
                )
                reflections = repository.reflections_between("2026-11-27", "2026-11-27")

        self.assertEqual(len(reflections), 1)
        self.assertEqual(reflections[0]["wins"], "second")

    def test_repository_saves_work_event(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                event_id = repository.save_work_event(
                    created_at=datetime(2026, 7, 10, 15, 0, tzinfo=UTC),
                    event_time=datetime(2026, 7, 10, 14, 30, tzinfo=UTC),
                    event_type="Incident",
                    title="Demo failure",
                    impact="High",
                    project="MCP Platform",
                    notes="Auth service timeout.",
                    metadata={"labels": ["prod", "customer"]},
                )
                events = repository.recent_work_events(limit=10)

        self.assertEqual(event_id, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event_type"], "Incident")
        self.assertEqual(events[0]["impact"], "High")

    def test_repository_saves_wellbeing_event(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"
            created_at = datetime(2026, 7, 10, 15, 0, tzinfo=UTC)

            with ActivityRepository(db_path) as repository:
                event_id = repository.save_wellbeing_event(
                    created_at=created_at,
                    reminder_type="workout",
                    action="workout_complete",
                    exercise_name="Push-ups",
                    metadata={"verified": False},
                )
                events = repository.recent_wellbeing_events(limit=10)

        self.assertEqual(event_id, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["reminder_type"], "workout")
        self.assertEqual(events[0]["action"], "workout_complete")
        self.assertEqual(events[0]["exercise_name"], "Push-ups")
        self.assertEqual(json.loads(events[0]["metadata"]), {"verified": False})

    def test_repository_initializes_and_updates_sync_state(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                original_state = repository.get_sync_state()
                repository.update_sync_state(
                    last_push_cursor="push-cursor-1",
                    last_pull_cursor="pull-cursor-1",
                )
                updated_state = repository.get_sync_state()

        self.assertIsNotNone(original_state)
        self.assertIsNotNone(updated_state)
        self.assertEqual(updated_state["last_push_cursor"], "push-cursor-1")
        self.assertEqual(updated_state["last_pull_cursor"], "pull-cursor-1")

    def test_repository_backfills_sync_fields_for_legacy_database(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            # Create a legacy schema row missing sync metadata columns.
            import sqlite3

            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE activity_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    duration_sec INTEGER NOT NULL,
                    app_name TEXT NOT NULL,
                    process_name TEXT,
                    window_title TEXT,
                    browser_domain TEXT,
                    is_idle INTEGER NOT NULL,
                    idle_seconds INTEGER NOT NULL DEFAULT 0,
                    git_repo TEXT,
                    git_branch TEXT,
                    context_switches INTEGER NOT NULL DEFAULT 0,
                    tag TEXT,
                    platform TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                INSERT INTO activity_sessions (
                    start_time,
                    end_time,
                    duration_sec,
                    app_name,
                    process_name,
                    window_title,
                    browser_domain,
                    is_idle,
                    idle_seconds,
                    git_repo,
                    git_branch,
                    context_switches,
                    tag,
                    platform,
                    created_at
                ) VALUES (
                    '2026-07-09T10:00:00+00:00',
                    '2026-07-09T10:05:00+00:00',
                    300,
                    'Code',
                    'Code',
                    'main.py',
                    NULL,
                    0,
                    0,
                    'workgraph',
                    'main',
                    0,
                    'Client Delivery',
                    'linux',
                    '2026-07-09T10:05:00+00:00'
                );
                """
            )
            conn.commit()
            conn.close()

            with ActivityRepository(db_path) as repository:
                rows = repository.all_sessions()

        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["uuid"])
        self.assertIsNotNone(rows[0]["user_id"])
        self.assertIsNotNone(rows[0]["device_id"])
        self.assertIsNotNone(rows[0]["updated_at"])

    def test_repository_lists_session_changes_since_cursor(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.upsert_session_by_uuid(
                    {
                        "uuid": "00000000-0000-0000-0000-000000000001",
                        "start_time": "2026-07-10T10:00:00+00:00",
                        "end_time": "2026-07-10T10:05:00+00:00",
                        "duration_sec": 300,
                        "app_name": "Code",
                        "is_idle": 0,
                        "idle_seconds": 0,
                        "platform": "linux",
                        "updated_at": "2026-07-10T10:05:00+00:00",
                    }
                )
                repository.upsert_session_by_uuid(
                    {
                        "uuid": "00000000-0000-0000-0000-000000000002",
                        "start_time": "2026-07-10T11:00:00+00:00",
                        "end_time": "2026-07-10T11:10:00+00:00",
                        "duration_sec": 600,
                        "app_name": "Chrome",
                        "is_idle": 0,
                        "idle_seconds": 0,
                        "platform": "linux",
                        "updated_at": "2026-07-10T11:10:00+00:00",
                    }
                )

                first_page = repository.list_session_changes_since(limit=1)
                cursor = f"{first_page[0]['updated_at']}|{first_page[0]['uuid']}"
                second_page = repository.list_session_changes_since(
                    cursor=cursor, limit=10
                )

        self.assertEqual(len(first_page), 1)
        self.assertEqual(first_page[0]["uuid"], "00000000-0000-0000-0000-000000000001")
        self.assertEqual(len(second_page), 1)
        self.assertEqual(second_page[0]["uuid"], "00000000-0000-0000-0000-000000000002")

    def test_repository_upsert_session_by_uuid_keeps_newer_version(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.upsert_session_by_uuid(
                    {
                        "uuid": "11111111-1111-1111-1111-111111111111",
                        "start_time": "2026-07-10T10:00:00+00:00",
                        "end_time": "2026-07-10T10:05:00+00:00",
                        "duration_sec": 300,
                        "app_name": "Code",
                        "is_idle": 0,
                        "idle_seconds": 0,
                        "platform": "linux",
                        "updated_at": "2026-07-10T10:05:00+00:00",
                    }
                )
                repository.upsert_session_by_uuid(
                    {
                        "uuid": "11111111-1111-1111-1111-111111111111",
                        "start_time": "2026-07-10T10:00:00+00:00",
                        "end_time": "2026-07-10T10:05:00+00:00",
                        "duration_sec": 300,
                        "app_name": "Overwritten-App",
                        "is_idle": 0,
                        "idle_seconds": 0,
                        "platform": "linux",
                        "updated_at": "2026-07-10T09:59:00+00:00",
                    }
                )
                repository.upsert_session_by_uuid(
                    {
                        "uuid": "11111111-1111-1111-1111-111111111111",
                        "start_time": "2026-07-10T10:00:00+00:00",
                        "end_time": "2026-07-10T10:05:00+00:00",
                        "duration_sec": 300,
                        "app_name": "Code Final",
                        "is_idle": 0,
                        "idle_seconds": 0,
                        "platform": "linux",
                        "updated_at": "2026-07-10T10:06:00+00:00",
                    }
                )
                row = repository._connection.execute(
                    "SELECT * FROM activity_sessions WHERE uuid = ?",
                    ("11111111-1111-1111-1111-111111111111",),
                ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["app_name"], "Code Final")
        self.assertEqual(row["updated_at"], "2026-07-10T10:06:00+00:00")

    def test_repository_mark_deleted_sets_tombstone(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.upsert_session_by_uuid(
                    {
                        "uuid": "22222222-2222-2222-2222-222222222222",
                        "start_time": "2026-07-10T12:00:00+00:00",
                        "end_time": "2026-07-10T12:15:00+00:00",
                        "duration_sec": 900,
                        "app_name": "Terminal",
                        "is_idle": 0,
                        "idle_seconds": 0,
                        "platform": "linux",
                        "updated_at": "2026-07-10T12:15:00+00:00",
                    }
                )
                repository.mark_deleted(
                    entity="sessions",
                    row_uuid="22222222-2222-2222-2222-222222222222",
                    deleted_at="2026-07-10T12:30:00+00:00",
                    updated_at="2026-07-10T12:30:00+00:00",
                )
                row = repository._connection.execute(
                    "SELECT deleted_at, updated_at FROM activity_sessions WHERE uuid = ?",
                    ("22222222-2222-2222-2222-222222222222",),
                ).fetchone()

        self.assertIsNotNone(row)
        self.assertEqual(row["deleted_at"], "2026-07-10T12:30:00+00:00")
        self.assertEqual(row["updated_at"], "2026-07-10T12:30:00+00:00")

    def test_repository_upsert_reflection_by_uuid_resolves_same_date_conflict(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path, user_id="user-1") as repository:
                repository.upsert_reflection_by_uuid(
                    {
                        "uuid": "33333333-3333-3333-3333-333333333333",
                        "user_id": "user-1",
                        "date": "2026-07-11",
                        "wins": "Initial",
                        "updated_at": "2026-07-11T08:00:00+00:00",
                    }
                )
                repository.upsert_reflection_by_uuid(
                    {
                        "uuid": "44444444-4444-4444-4444-444444444444",
                        "user_id": "user-1",
                        "date": "2026-07-11",
                        "wins": "Latest",
                        "updated_at": "2026-07-11T09:00:00+00:00",
                    }
                )
                rows = repository.reflections_between("2026-07-11", "2026-07-11")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["wins"], "Latest")
        self.assertEqual(rows[0]["uuid"], "44444444-4444-4444-4444-444444444444")

    def test_repository_lists_tag_review_candidates(self) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            untagged = ActivitySession(
                start_time=datetime(2026, 7, 13, 10, 0, tzinfo=UTC),
                end_time=datetime(2026, 7, 13, 10, 30, tzinfo=UTC),
                duration_sec=1800,
                app_name="Firefox",
                process_name="firefox",
                window_title="GitHub pull request",
                browser_domain="github.com",
                is_idle=False,
                idle_seconds=0,
                platform="linux",
                git_repo=None,
                git_branch=None,
                context_switches=1,
                tag=None,
            )
            tagged = ActivitySession(
                start_time=datetime(2026, 7, 13, 11, 0, tzinfo=UTC),
                end_time=datetime(2026, 7, 13, 11, 20, tzinfo=UTC),
                duration_sec=1200,
                app_name="Code",
                process_name="code",
                window_title="workgraph",
                browser_domain=None,
                is_idle=False,
                idle_seconds=0,
                platform="linux",
                git_repo="workgraph",
                git_branch="main",
                context_switches=0,
                tag="Development",
            )

            with ActivityRepository(db_path) as repository:
                repository.save_session(untagged)
                repository.save_session(tagged)
                candidates = repository.list_tag_review_candidates(days=3650)
                count = repository.count_tag_review_candidates(days=3650)
                filtered = repository.list_tag_review_candidates(
                    days=3650,
                    only_untagged=True,
                    app_name="Firefox",
                    domain="github.com",
                    limit=10,
                )

        self.assertEqual(count, 1)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["app_name"], "Firefox")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["browser_domain"], "github.com")

    def test_repository_groups_tag_review_candidates_by_repo_domain_and_app(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 8, 0, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 8, 30, tzinfo=UTC),
                        duration_sec=1800,
                        app_name="Code",
                        process_name="code",
                        window_title="main.py",
                        browser_domain=None,
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo="/tmp/workgraph",
                        git_branch="main",
                        context_switches=0,
                        tag=None,
                    )
                )
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 9, 0, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 9, 15, tzinfo=UTC),
                        duration_sec=900,
                        app_name="Code",
                        process_name="code",
                        window_title="README.md",
                        browser_domain=None,
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo="/tmp/workgraph/.git",
                        git_branch="main",
                        context_switches=0,
                        tag=None,
                    )
                )
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 10, 0, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 10, 20, tzinfo=UTC),
                        duration_sec=1200,
                        app_name="Firefox",
                        process_name="firefox",
                        window_title="GitHub issue",
                        browser_domain="github.com",
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo=None,
                        git_branch=None,
                        context_switches=0,
                        tag=None,
                    )
                )
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 11, 0, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 11, 10, tzinfo=UTC),
                        duration_sec=600,
                        app_name="Slack",
                        process_name="slack",
                        window_title="Engineering channel",
                        browser_domain=None,
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo=None,
                        git_branch=None,
                        context_switches=0,
                        tag=None,
                    )
                )

                general_groups, general_count = build_tag_review_group_page(
                    repository.list_tag_review_candidates,
                    days=3650,
                )
                browser_groups, browser_count = build_tag_review_group_page(
                    repository.list_tag_review_candidates,
                    days=3650,
                    browser_only=True,
                )
                groups = general_groups + browser_groups
                count = general_count + browser_count
                repo_sessions = select_tag_review_group_sessions(
                    repository.list_tag_review_candidates,
                    group_type="repo",
                    group_value="workgraph",
                    days=3650,
                )
                updated_count = repository.update_session_tags(
                    [int(row["id"]) for row in repo_sessions],
                    "Development",
                )

        self.assertEqual(count, 3)
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0]["group_type"], "repo")
        self.assertEqual(groups[0]["group_value"], "workgraph")
        self.assertEqual(groups[0]["session_count"], 2)
        self.assertEqual(len(repo_sessions), 2)
        self.assertEqual(updated_count, 2)

    def test_repository_groups_browser_sessions_by_browser_context_when_domain_missing(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"

            with ActivityRepository(db_path) as repository:
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 12, 0, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 12, 20, tzinfo=UTC),
                        duration_sec=1200,
                        app_name="Brave",
                        process_name="brave",
                        window_title="Brave - YouTube Music",
                        browser_domain=None,
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo=None,
                        git_branch=None,
                        context_switches=0,
                        tag=None,
                    )
                )
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 12, 30, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 12, 45, tzinfo=UTC),
                        duration_sec=900,
                        app_name="Brave",
                        process_name="brave",
                        window_title="Brave - New Tab - Brave",
                        browser_domain=None,
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo=None,
                        git_branch=None,
                        context_switches=0,
                        tag=None,
                    )
                )
                repository.save_session(
                    ActivitySession(
                        start_time=datetime(2026, 7, 13, 13, 0, tzinfo=UTC),
                        end_time=datetime(2026, 7, 13, 13, 25, tzinfo=UTC),
                        duration_sec=1500,
                        app_name="Brave",
                        process_name="brave",
                        window_title="Brave - compare text and find differences online or offline - Diffchecker - Brave",
                        browser_domain=None,
                        is_idle=False,
                        idle_seconds=0,
                        platform="linux",
                        git_repo=None,
                        git_branch=None,
                        context_switches=0,
                        tag=None,
                    )
                )

                groups, _ = build_tag_review_group_page(
                    repository.list_tag_review_candidates,
                    days=3650,
                    browser_only=True,
                )
                new_tab_sessions = select_tag_review_group_sessions(
                    repository.list_tag_review_candidates,
                    group_type="browser_context",
                    group_value="New Tab",
                    days=3650,
                    browser_only=True,
                )

        group_keys = {(group["group_type"], group["group_value"]) for group in groups}
        self.assertIn(("browser_context", "YouTube Music"), group_keys)
        self.assertIn(("browser_context", "New Tab"), group_keys)
        self.assertIn(("browser_context", "Diffchecker"), group_keys)
        self.assertEqual(len(new_tab_sessions), 1)
        self.assertEqual(new_tab_sessions[0]["window_title"], "Brave - New Tab - Brave")

    def test_repository_records_tag_review_action_and_updates_tag_timestamp(
        self,
    ) -> None:
        with TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "activity.db"
            session = ActivitySession(
                start_time=datetime(2026, 7, 13, 9, 0, tzinfo=UTC),
                end_time=datetime(2026, 7, 13, 9, 15, tzinfo=UTC),
                duration_sec=900,
                app_name="Chrome",
                process_name="chrome",
                window_title="TradingView",
                browser_domain="tradingview.com",
                is_idle=False,
                idle_seconds=0,
                platform="linux",
                git_repo=None,
                git_branch=None,
                context_switches=0,
                tag=None,
            )

            with ActivityRepository(db_path) as repository:
                session_id = repository.save_session(session)
                original = repository.get_session(session_id)
                action_id = repository.create_tag_review_action(
                    session_id=session_id,
                    original_tag=original["tag"],
                    selected_tag="Finance",
                    reason="User reviewed missed browser activity",
                    source_signal="browser_domain",
                )
                repository.update_session_tag(session_id, "Finance")
                updated = repository.get_session(session_id)
                review_actions = repository.list_review_actions_for_suggestions(
                    days=3650,
                    selected_tag="Finance",
                )

        self.assertGreater(action_id, 0)
        self.assertEqual(updated["tag"], "Finance")
        self.assertNotEqual(updated["updated_at"], original["updated_at"])
        self.assertEqual(len(review_actions), 1)
        self.assertEqual(review_actions[0]["browser_domain"], "tradingview.com")
        self.assertEqual(review_actions[0]["selected_tag"], "Finance")

    def test_repository_creates_and_reuses_identity_file(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            db_path_one = temp / "one.db"
            db_path_two = temp / "two.db"
            identity_path = temp / "identity.json"

            with ActivityRepository(
                db_path_one, identity_path=identity_path
            ) as repository_one:
                state_one = repository_one.get_sync_state()

            self.assertTrue(identity_path.exists())
            identity_data = json.loads(identity_path.read_text(encoding="utf-8"))

            with ActivityRepository(
                db_path_two, identity_path=identity_path
            ) as repository_two:
                state_two = repository_two.get_sync_state()

        self.assertIsNotNone(state_one)
        self.assertIsNotNone(state_two)
        self.assertEqual(state_one["user_id"], identity_data["user_id"])
        self.assertEqual(state_one["device_id"], identity_data["device_id"])
        self.assertEqual(state_two["user_id"], identity_data["user_id"])
        self.assertEqual(state_two["device_id"], identity_data["device_id"])


if __name__ == "__main__":
    unittest.main()
