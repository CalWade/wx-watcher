import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from wx_watcher.appstate import AppState
from wx_watcher.controller import Controller
from wx_watcher.credentials import native_request
from wx_watcher.desktop import create_desktop


class DesktopSecurityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.controller = Controller(Path(self.temp.name) / "app")
        self.server = create_desktop(self.controller, "test-session-token")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.controller.pool.shutdown(wait=True)
        self.controller.services.shutdown_event.set()
        self.temp.cleanup()

    def call(self, route, data=None, authorized=True, origin=None):
        headers = {"Cookie": "wx_session=test-session-token"} if authorized else {}
        if data is not None:
            headers.update(
                {
                    "Content-Type": "application/json",
                    "X-WX-UI": "1",
                    "Origin": origin or self.base,
                }
            )
        req = Request(
            self.base + route,
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers,
        )
        with urlopen(req) as r:
            return r.status, r.headers, json.load(r)

    def test_settings_requires_authentication(self):
        with self.assertRaises(HTTPError) as error:
            self.call("/api/settings", authorized=False)
        self.assertEqual(error.exception.code, 401)

    def test_history_jobs_require_auth_and_do_not_reappear_in_other_profiles_or_status(
        self,
    ):
        c = self.controller
        c.state.update(active_profile="one")
        for url, body in [
            ("/api/history-job", None),
            ("/api/action/history-export", {}),
            ("/api/action/history-search", {}),
            ("/api/action/history-cancel", {}),
        ]:
            with self.assertRaises(HTTPError) as error:
                self.call(url, body, authorized=False)
            self.assertEqual(error.exception.code, 401)
        c.jobs["a"] = c.last_export = {
            "id": "a",
            "operation": "history-export",
            "profile_id": "one",
            "status": "completed",
            "result": {"directory": "/example/private-export"},
        }
        c.jobs["b"] = {
            "id": "b",
            "operation": "history-search",
            "profile_id": "one",
            "status": "completed",
            "result": {"items": [{"name": "private-contact"}]},
        }
        self.assertEqual(self.call("/api/history-job")[2]["id"], "a")
        self.assertEqual(self.call("/api/job?id=b")[2]["id"], "b")
        with (
            patch.object(c.services, "status", return_value={}),
            patch.object(c, "records", return_value=[]),
        ):
            status = self.call("/api/status")[2]
        self.assertNotIn("private-export", str(status))
        self.assertNotIn("private-contact", str(status))
        c.state.update(active_profile="other")
        self.assertEqual(self.call("/api/history-job")[2], {})
        for job_id in ("a", "b"):
            with self.assertRaises(HTTPError) as error:
                self.call("/api/job?id=" + job_id)
            self.assertEqual(error.exception.code, 404)
        rejected = c.submit("history-export", {"profile_id": "one"})
        self.assertEqual(c.visible_job(rejected["job_id"])["status"], "failed")

    def test_cross_origin_write_rejected_even_with_cookie(self):
        with self.assertRaises(HTTPError) as error:
            self.call(
                "/api/action/settings",
                {"send_enabled": True},
                origin="https://untrusted.invalid",
            )
        self.assertEqual(error.exception.code, 403)
        self.assertFalse(self.controller.state.load()["send_enabled"])

    def test_auth_cookie_is_http_only_and_same_site(self):
        code, headers, _ = self.call(
            "/api/auth", {"token": "test-session-token"}, authorized=False
        )
        self.assertEqual(code, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertIn("notebridge_session=", headers["Set-Cookie"])

    def test_branded_header_and_cookie_are_accepted(self):
        request = Request(
            self.base + "/api/auth",
            data=json.dumps({"token": "test-session-token"}).encode(),
            headers={
                "Content-Type": "application/json",
                "X-NoteBridge-UI": "1",
                "Origin": self.base,
            },
        )
        with urlopen(request) as response:
            self.assertEqual(response.status, 200)
        request = Request(
            self.base + "/api/settings",
            headers={"Cookie": "notebridge_session=test-session-token"},
        )
        with urlopen(request) as response:
            self.assertEqual(response.status, 200)

    def test_no_raw_secret_or_arbitrary_command_endpoint(self):
        for endpoint in ["read", "keychain-read", "execute", "sql"]:
            with self.subTest(endpoint=endpoint), self.assertRaises(HTTPError) as error:
                self.call("/api/action/" + endpoint, {})
            self.assertEqual(error.exception.code, 404)

    def test_rebinding_host_rejected(self):
        req = Request(
            self.base + "/api/settings",
            headers={
                "Host": "untrusted.invalid",
                "Cookie": "wx_session=test-session-token",
            },
        )
        with self.assertRaises(HTTPError) as error:
            urlopen(req)
        self.assertEqual(error.exception.code, 403)

    def test_settings_ignores_secret_fields(self):
        self.controller.perform(
            "settings",
            {
                "key_hex": "do-not-save",
                "feishu_secret_ref": "arbitrary",
                "send_enabled": False,
            },
        )
        self.assertNotIn("key_hex", self.controller.state.load())
        self.assertEqual(self.controller.state.load()["feishu_secret_ref"], "")

    def test_state_rejects_protected_or_root_directory(self):
        for path in [
            Path("/"),
            Path.home(),
            Path.home() / "Library/Containers/com.tencent.xinWeChat/unsafe",
        ]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                AppState(path)

    def test_config_file_private(self):
        self.assertEqual(self.controller.state.file.stat().st_mode & 0o777, 0o600)


class CredentialDiagnosticTests(unittest.TestCase):
    def test_denied_data_access_guides_permission_instead_of_recapture(self):
        with (
            patch(
                "wx_watcher.credentials.native_tool",
                return_value=Path("/example/notebridge-access"),
            ),
            patch(
                "wx_watcher.credentials.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=2, stdout='{"ok":false,"error":"database_access_denied"}'
                ),
            ),
        ):
            with self.assertRaises(PermissionError) as error:
                native_request({"operation": "verify"})
        self.assertIn("完整磁盘访问权限", str(error.exception))
        self.assertIn("无需重新获取", str(error.exception))
