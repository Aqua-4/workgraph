import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from services.collector_supervisor import CollectorSupervisor
from services.linux_session import DesktopSession, SessionDiscovery
from services.service_lock import ALREADY_RUNNING
from services.unified_launcher import (
    _has_sync_config,
    _resolve_settings_path,
    _start_sync_daemon,
    run_unified,
)


class UnifiedLauncherTests(unittest.TestCase):
    def test_sync_daemon_receives_config_after_subcommand(self) -> None:
        with patch("services.unified_launcher.subprocess.Popen") as start:
            _start_sync_daemon("custom.yaml")
        start.assert_called_once_with(
            [sys.executable, "-m", "main", "sync", "daemon", "--config", "custom.yaml"]
        )

    def test_existing_services_are_not_restarted_or_terminated(self) -> None:
        collector = Mock(pid=123)
        dashboard = Mock(pid=124)
        sync = Mock(pid=125)
        for process in (collector, dashboard, sync):
            process.poll.return_value = ALREADY_RUNNING
        with (
            patch(
                "services.unified_launcher.subprocess.Popen", return_value=collector
            ) as start,
            patch(
                "services.unified_launcher._start_dashboard", return_value=dashboard
            ) as web,
            patch(
                "services.unified_launcher._start_sync_daemon", return_value=sync
            ) as daemon,
            patch("services.unified_launcher._has_sync_config", return_value=True),
            patch("services.unified_launcher.time.sleep"),
            patch("services.unified_launcher.error_beep") as beep,
        ):
            run_unified()
        start.assert_called_once()
        web.assert_called_once()
        daemon.assert_called_once()
        beep.assert_not_called()
        for process in (collector, dashboard, sync):
            process.terminate.assert_not_called()

    def test_shutdown_leaves_cron_collector_running(self) -> None:
        collector = Mock(pid=123)
        collector.poll.return_value = ALREADY_RUNNING
        dashboard = Mock(pid=124)
        dashboard.poll.return_value = None
        with (
            patch("services.unified_launcher.subprocess.Popen", return_value=collector),
            patch("services.unified_launcher._start_dashboard", return_value=dashboard),
            patch(
                "services.unified_launcher.time.sleep",
                side_effect=[None, KeyboardInterrupt],
            ),
        ):
            run_unified(enable_sync=False)
        collector.terminate.assert_not_called()
        collector.wait.assert_not_called()
        dashboard.terminate.assert_called_once()

    def test_linux_launcher_recovers_stale_cron_display_authority(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            launcher = temp / "run.sh"
            launcher.write_text(
                Path("run.sh").read_text(encoding="utf-8"), encoding="utf-8"
            )
            uv = temp / ".venv" / "bin" / "uv"
            uv.parent.mkdir(parents=True)
            uv.write_text(
                '#!/bin/sh\nprintf "%s\\n%s\\n" "$DISPLAY" "$XAUTHORITY"\n',
                encoding="utf-8",
            )
            uv.chmod(0o755)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            authority = temp / "session-authority"
            authority.touch()
            systemctl = bin_dir / "systemctl"
            systemctl.write_text(
                f'#!/bin/sh\nprintf "%s\\n" "DISPLAY=:42" "XAUTHORITY={authority}"\n',
                encoding="utf-8",
            )
            systemctl.chmod(0o755)
            env = dict(
                os.environ,
                PATH=f"{bin_dir}:{os.environ['PATH']}",
                DISPLAY=":0",
                XAUTHORITY=str(temp / "missing"),
            )
            result = subprocess.run(
                ["bash", str(launcher)],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(result.stdout.splitlines(), [":42", str(authority)])
            env["XAUTHORITY"] = str(authority)
            result = subprocess.run(
                ["bash", str(launcher)],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(result.stdout.splitlines(), [":0", str(authority)])

    def test_resolve_settings_prefers_my_settings_for_default_path(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            config_dir = temp / "config"
            config_dir.mkdir(parents=True, exist_ok=True)

            (config_dir / "my-settings.yaml").write_text(
                "sync_base_url: http://192.168.1.200:8000\nsync_token: token-1\n",
                encoding="utf-8",
            )

            original_cwd = Path.cwd()
            try:
                os.chdir(temp)
                resolved = _resolve_settings_path("config/settings.yaml")
            finally:
                os.chdir(original_cwd)

        self.assertEqual(resolved, Path("config/my-settings.yaml"))

    def test_has_sync_config_uses_my_settings_when_present(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            config_dir = temp / "config"
            config_dir.mkdir(parents=True, exist_ok=True)

            (config_dir / "settings.yaml").write_text(
                'sync_base_url: http://127.0.0.1:9000\nsync_token: ""\n',
                encoding="utf-8",
            )
            (config_dir / "my-settings.yaml").write_text(
                "sync_base_url: http://192.168.1.200:8000\nsync_token: token-1\n",
                encoding="utf-8",
            )

            original_cwd = Path.cwd()
            try:
                os.chdir(temp)
                has_config = _has_sync_config("config/settings.yaml")
            finally:
                os.chdir(original_cwd)

        self.assertTrue(has_config)

    def test_has_sync_config_false_when_token_missing(self) -> None:
        with TemporaryDirectory() as temp_dir:
            temp = Path(temp_dir)
            config_path = temp / "config.yaml"
            config_path.write_text(
                'sync_base_url: http://192.168.1.200:8000\nsync_token: ""\n',
                encoding="utf-8",
            )

            has_config = _has_sync_config(str(config_path))

        self.assertFalse(has_config)

    def test_collector_failure_signals_error(self) -> None:
        supervisor = CollectorSupervisor()
        process = Mock(pid=123)
        process.wait.return_value = 1
        with (
            patch.object(supervisor, "_configure_logging"),
            patch.object(supervisor, "_register_signal_handlers"),
            patch.object(
                supervisor, "_monitor", return_value=("exited unexpectedly", 1)
            ),
            patch(
                "services.collector_supervisor.discover_session",
                return_value=SessionDiscovery(DesktopSession("3", ()), "ready"),
            ),
            patch(
                "services.collector_supervisor.subprocess.Popen", return_value=process
            ),
            patch("services.collector_supervisor.error_beep") as beep,
            patch.object(
                supervisor,
                "_wait",
                side_effect=lambda _: setattr(supervisor, "_stopping", True),
            ),
        ):
            supervisor.run_forever()
        beep.assert_called_once_with()

    def test_collector_restart_backoff_resets_after_stable_run(self) -> None:
        supervisor = CollectorSupervisor()
        process = Mock(pid=123)
        process.wait.return_value = 1
        delays = []

        def wait_before_restart(delay: int) -> None:
            delays.append(delay)
            if len(delays) == 3:
                supervisor._stopping = True

        with (
            patch.object(supervisor, "_configure_logging"),
            patch.object(supervisor, "_register_signal_handlers"),
            patch.object(
                supervisor, "_monitor", return_value=("exited unexpectedly", 1)
            ),
            patch(
                "services.collector_supervisor.discover_session",
                return_value=SessionDiscovery(DesktopSession("3", ()), "ready"),
            ),
            patch(
                "services.collector_supervisor.subprocess.Popen", return_value=process
            ),
            patch("services.collector_supervisor.error_beep"),
            patch.object(supervisor, "_wait", side_effect=wait_before_restart),
            patch(
                "services.collector_supervisor.time.monotonic",
                side_effect=[0, 1, 2, 3, 4, 40],
            ),
        ):
            supervisor.run_forever()

        self.assertEqual(delays, [2, 4, 2])

    def test_dashboard_start_failure_signals_error_and_stops_collector(self) -> None:
        collector = Mock(pid=123)
        with (
            patch("services.unified_launcher.subprocess.Popen", return_value=collector),
            patch("services.unified_launcher._start_dashboard", side_effect=OSError),
            patch("services.unified_launcher.time.sleep"),
            patch("services.unified_launcher.error_beep") as beep,
        ):
            with self.assertRaises(OSError):
                run_unified(enable_sync=False)
        beep.assert_called_once_with()
        collector.terminate.assert_called_once_with()

    def test_dashboard_exit_signals_error(self) -> None:
        collector = Mock(pid=123)
        collector.poll.return_value = None
        dashboard = Mock(pid=124)
        dashboard.poll.return_value = 1
        restarted = Mock(pid=125)
        with (
            patch("services.unified_launcher.subprocess.Popen", return_value=collector),
            patch(
                "services.unified_launcher._start_dashboard",
                side_effect=[dashboard, restarted],
            ),
            patch(
                "services.unified_launcher.time.sleep",
                side_effect=[None, None, KeyboardInterrupt],
            ),
            patch("services.unified_launcher.error_beep") as beep,
        ):
            run_unified(enable_sync=False)
        beep.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
