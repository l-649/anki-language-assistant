import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from anki_app import launcher
from anki_app.main import APP_ID, APP_NAME, PROJECT_DIR, app, session_tracker
from anki_app.session_tracker import ClientSessionTracker
from anki_app.shortcut import ICON_PATH, SHORTCUT_NAME, create_desktop_shortcut


class SessionTrackerTests(unittest.TestCase):
    def test_idle_shutdown_waits_for_last_tab_and_cancels_on_reconnect(self):
        triggered = threading.Event()
        tracker = ClientSessionTracker()
        tracker.enable(triggered.set, idle_grace_seconds=0.18, initial_grace_seconds=5.0)
        self.addCleanup(tracker.disable)

        # Two tabs connected; closing one keeps server alive
        tracker.connect()
        tracker.connect()
        tracker.disconnect()
        self.assertEqual(tracker.active_clients, 1)
        self.assertFalse(triggered.wait(timeout=0.25))

        # Closing second tab starts grace period, but quick navigation reconnect cancels it
        tracker.disconnect()
        self.assertEqual(tracker.active_clients, 0)
        time.sleep(0.06)
        tracker.connect()
        self.assertFalse(triggered.wait(timeout=0.25))

        # Closing last tab without reconnecting triggers idle shutdown after grace period
        tracker.disconnect()
        self.assertTrue(triggered.wait(timeout=1.0))
        self.assertTrue(tracker.stopping)

    def test_initial_grace_triggers_if_no_browser_ever_connects(self):
        triggered = threading.Event()
        tracker = ClientSessionTracker()
        tracker.enable(triggered.set, idle_grace_seconds=0.5, initial_grace_seconds=0.12)
        self.addCleanup(tracker.disable)

        self.assertTrue(triggered.wait(timeout=1.0))


class LauncherTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        session_tracker.disable()
        self.addCleanup(session_tracker.disable)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        self.addAsyncCleanup(self.client.aclose)

    async def test_health_endpoint_returns_app_identity(self):
        response = await self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"status": "ok", "app": APP_ID, "title": APP_NAME},
        )

    async def test_session_tracking_attribute_reflects_tracker_state(self):
        unmanaged = await self.client.get("/")
        self.assertEqual(unmanaged.status_code, 200)
        self.assertIn('data-session-tracking="0"', unmanaged.text)
        self.assertNotIn("shutdown-service", unmanaged.text)

        session_tracker.enable(lambda: None, idle_grace_seconds=5.0, initial_grace_seconds=5.0)
        for route in ("/", "/anki", "/video/library"):
            managed = await self.client.get(route)
            self.assertEqual(managed.status_code, 200)
            self.assertIn('data-session-tracking="1"', managed.text)

    def test_find_available_port_skips_occupied_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            occupied_port = blocker.getsockname()[1]
            selected = launcher.find_available_port("127.0.0.1", start_port=occupied_port, max_attempts=20)
            self.assertNotEqual(selected, occupied_port)
            self.assertGreater(selected, occupied_port)

    def test_runtime_state_roundtrip_and_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "launcher_state.json"
            self.assertIsNone(launcher.read_runtime_state(state_file))

            launcher.write_runtime_state("127.0.0.1", 8123, state_file)
            self.assertEqual(launcher.read_runtime_state(state_file), ("127.0.0.1", 8123))

            # Another instance's state should not be deleted by a mismatched clear
            state_file.write_text(json.dumps({"host": "127.0.0.1", "port": 8999, "pid": -1}), encoding="utf-8")
            launcher.clear_runtime_state("127.0.0.1", 8123, state_file)
            self.assertTrue(state_file.is_file())

            launcher.clear_runtime_state("127.0.0.1", 8999, state_file)
            self.assertFalse(state_file.exists())

    def test_server_auto_shuts_down_after_last_sse_client_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            log_file = Path(tmp) / "launcher.log"
            port = launcher.find_available_port("127.0.0.1", start_port=18700, max_attempts=50)
            controller = launcher.ServerController(
                "127.0.0.1",
                port,
                state_file=state_file,
                log_file=log_file,
                idle_grace_seconds=0.35,
                initial_grace_seconds=10.0,
            )
            controller.start()
            try:
                self.assertTrue(controller.wait_until_ready(timeout=10.0))
                self.assertEqual(
                    launcher.find_running_url("127.0.0.1", start_port=18799, state_file=state_file),
                    f"http://127.0.0.1:{port}",
                )

                # Simulate an open browser tab connected to /api/client-session
                with httpx.Client(trust_env=False, timeout=5.0) as client:
                    with client.stream("GET", f"{controller.url}/api/client-session") as stream:
                        self.assertEqual(stream.status_code, 200)
                        first_line = next(stream.iter_lines())
                        self.assertEqual(first_line, "event: connected")
                        self.assertEqual(session_tracker.active_clients, 1)

                # Tab closed -> server should automatically shut down after idle_grace_seconds
                deadline = time.monotonic() + 5.0
                while controller.is_alive and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(controller.is_alive, "Server did not auto-exit after last SSE tab closed")
            finally:
                controller.stop()

            self.assertFalse(state_file.exists())
            self.assertFalse(launcher.check_app_health("127.0.0.1", port))
            self.assertTrue(log_file.is_file())

    def test_main_reuses_existing_running_instance(self):
        with (
            patch.object(launcher, "find_running_url", return_value="http://127.0.0.1:8000"),
            patch.object(launcher.webbrowser, "open") as mock_open,
            patch.object(launcher, "ServerController") as mock_controller,
        ):
            code = launcher.main([])
        self.assertEqual(code, 0)
        mock_open.assert_called_once_with("http://127.0.0.1:8000")
        mock_controller.assert_not_called()

    def test_launcher_scripts_and_icon_exist(self):
        self.assertFalse((PROJECT_DIR / "启动英语材料整理.bat").exists())
        self.assertFalse((PROJECT_DIR / "启动英语材料整理.vbs").exists())
        self.assertTrue((PROJECT_DIR / "启动语言学习助手.vbs").is_file())
        self.assertTrue((PROJECT_DIR / "创建桌面快捷方式.bat").is_file())
        self.assertTrue(ICON_PATH.is_file())
        self.assertGreater(ICON_PATH.stat().st_size, 500)

        vbs_content = (PROJECT_DIR / "启动语言学习助手.vbs").read_text(encoding="utf-16")
        self.assertIn("pythonw.exe", vbs_content)
        self.assertIn("-X utf8 -m anki_app.launcher", vbs_content)

        bat_bytes = (PROJECT_DIR / "创建桌面快捷方式.bat").read_bytes()
        bat_content = bat_bytes.decode("ascii")
        self.assertIn("\r\n", bat_content)
        self.assertNotIn("\n", bat_content.replace("\r\n", ""))
        self.assertIn("-m anki_app.shortcut", bat_content)

    @unittest.skipUnless(os.name == "nt", "Windows shortcut test")
    def test_create_desktop_shortcut_in_temp_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            desktop_dir = Path(tmp)
            legacy_a = desktop_dir / "英语材料整理.lnk"
            legacy_b = desktop_dir / "材料整理.lnk"
            legacy_a.write_bytes(b"legacy")
            legacy_b.write_bytes(b"legacy")

            lnk_path = create_desktop_shortcut(desktop_dir=desktop_dir)
            self.assertTrue(lnk_path.is_file())
            self.assertFalse(legacy_a.exists())
            self.assertFalse(legacy_b.exists())

            inspect_cmd = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$sc = $ws.CreateShortcut('{str(lnk_path).replace(chr(39), chr(39)*2)}'); "
                "@{Target=$sc.TargetPath; Args=$sc.Arguments; WorkDir=$sc.WorkingDirectory; Icon=$sc.IconLocation} "
                "| ConvertTo-Json -Compress"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", inspect_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            info = json.loads(result.stdout.strip())
            self.assertTrue(info["Target"].lower().endswith("pythonw.exe"))
            self.assertEqual(info["Args"], "-X utf8 -m anki_app.launcher")
            self.assertEqual(Path(info["WorkDir"]).resolve(), PROJECT_DIR.resolve())
            self.assertIn("app.ico", info["Icon"])

    @unittest.skipUnless(os.name == "nt", "Windows batch execution test")
    def test_shortcut_bat_runs_cleanly_in_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["ANKI_NO_PAUSE"] = "1"
            result = subprocess.run(
                ["cmd.exe", "/c", str(PROJECT_DIR / "创建桌面快捷方式.bat"), "--desktop-dir", tmp],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self.assertEqual(result.returncode, 0, msg=f"stdout={result.stdout!r}\nstderr={result.stderr!r}")
            self.assertEqual(result.stderr.strip(), "")
            self.assertIn("[完成]", result.stdout)
            self.assertTrue((Path(tmp) / SHORTCUT_NAME).is_file())


if __name__ == "__main__":
    unittest.main()
