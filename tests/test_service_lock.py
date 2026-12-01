import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from services.service_lock import ALREADY_RUNNING, acquire_service_lock, service_lock


@pytest.mark.skipif(os.name != "posix", reason="macOS uses POSIX file locks")
@pytest.mark.parametrize(
    "service",
    [
        "collector",
        "collector-supervisor",
        "sync-daemon",
        "dashboard",
        "unified-launcher",
    ],
)
def test_macos_launches_share_locks_despite_different_temp_directories(
    tmp_path, service
):
    cron_temp = tmp_path / "cron"
    terminal_temp = tmp_path / "terminal"
    cron_temp.mkdir()
    terminal_temp.mkdir()
    resource = str(tmp_path / "activity.db")
    with (
        patch.object(sys, "platform", "darwin"),
        patch(
            "services.service_lock.tempfile.gettempdir",
            side_effect=[str(cron_temp), str(terminal_temp)],
        ),
        service_lock(service, resource),
        pytest.raises(SystemExit) as error,
    ):
        with service_lock(service, resource):
            pytest.fail("cron and terminal started the same service twice")
    assert error.value.code == ALREADY_RUNNING


def test_lock_contention_and_release(tmp_path):
    resource = str(tmp_path / "activity.db")
    with service_lock("collector", resource):
        with pytest.raises(SystemExit) as error:
            with service_lock("collector", resource):
                pytest.fail("duplicate collector entered")
        assert error.value.code == ALREADY_RUNNING
        with service_lock("sync-daemon", resource):
            pass
        with service_lock("collector", str(tmp_path / "other.db")):
            pass
    with service_lock("collector", resource):
        pass


def test_lock_is_released_after_exception(tmp_path):
    resource = str(tmp_path)
    with pytest.raises(ValueError), service_lock("dashboard", resource):
        raise ValueError("startup failed")
    descriptor = acquire_service_lock("dashboard", resource)
    os.close(descriptor)


def test_lock_excludes_other_processes_and_survives_stale_file(tmp_path):
    resource = str(tmp_path)
    command = [
        sys.executable,
        "-c",
        "import sys; from services.service_lock import service_lock; "
        "lock = service_lock('collector', sys.argv[1]); lock.__enter__()",
        resource,
    ]
    with service_lock("collector", resource):
        result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        assert result.returncode == ALREADY_RUNNING, result.stderr
    result = subprocess.run(command, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    with service_lock("collector", resource):
        pass


def test_process_crash_releases_lock(tmp_path):
    resource = str(tmp_path)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys; from services.service_lock import service_lock; "
            "lock = service_lock('collector', sys.argv[1]); "
            "lock.__enter__(); os._exit(1)",
            resource,
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1, result.stderr
    with service_lock("collector", resource):
        pass


@pytest.mark.parametrize("service", ["collector", "dashboard", "sync-daemon"])
def test_cli_rejects_duplicate_before_service_initialization(tmp_path, service):
    from main import main

    database = str(tmp_path / "activity.db")
    config = tmp_path / "settings.yaml"
    config.write_text(
        f'database_path: "{database}"\n'
        "sync_base_url: http://127.0.0.1:9000\n"
        "sync_token: test-token\n",
        encoding="utf-8",
    )
    arguments = ["main.py", "--config", str(config)]
    resource = database
    if service == "dashboard":
        resource = "41234"
        arguments.extend(["--web", "--port", resource])
    elif service == "sync-daemon":
        arguments = ["main.py", "sync", "daemon", "--config", str(config)]
    with (
        service_lock(service, resource),
        patch.object(sys, "argv", arguments),
        patch("main.configure_logging"),
        patch("main.CollectorService") as collector,
        patch("main.ActivityRepository") as repository,
        patch("uvicorn.run") as dashboard,
        patch("main.SyncDaemon") as daemon,
        pytest.raises(SystemExit) as error,
    ):
        main()
    assert error.value.code == ALREADY_RUNNING
    collector.assert_not_called()
    repository.assert_not_called()
    dashboard.assert_not_called()
    daemon.assert_not_called()
