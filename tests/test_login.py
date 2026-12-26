"""Run with PYTHONPATH=stellantis_token_keeper/rootfs/app python -m unittest discover -s tests."""
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from watchdog import HaApiError, ReauthError, Watchdog
from worker import LoginWorker


class LoginTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.worker = LoginWorker(SimpleNamespace(max_login_attempts=10, login_rate_limit_minutes=15), None)
        self.worker.get_code = AsyncMock(return_value="test-code")
        self.client = TestClient(TestServer(self.worker.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, url):
        return await self.client.post("/", json={
            "email": "private@example.org", "password": "test", "url": url,
        })

    async def test_supported_brands(self):
        with self.assertLogs("worker", level="INFO") as logs:
            for domain in ("peugeot.com", "citroen.com", "driveds.com", "opel.com", "vauxhall.co.uk"):
                url = f"https://idpcvs.{domain}/am/oauth2/authorize?state=private"
                response = await self.post(url)
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.json(), {"code": "test-code"})
        self.assertNotIn("private", str(logs.output))

    async def test_invalid_urls_never_start_browser(self):
        with self.assertLogs("worker") as logs:
            for origin in ("http://idpcvs.peugeot.com", "https://example.org",
                           "https://idpcvs.peugeot.com.example.org", "https://[",
                           "https://private@idpcvs.peugeot.com", "https://idpcvs.opel.com:80",
                           "https://idpcvs.opel.com\n", "https://idpcvs.opel.com/other"):
                with self.subTest(origin=origin):
                    self.assertEqual((await self.post(origin + "/am/oauth2/authorize")).status, 400)
            self.assertEqual((await self.post(["private"])).status, 400)
            self.assertEqual((await self.client.post("/", json=[])).status, 400)
        self.assertNotIn("private", str(logs.output))
        self.worker.get_code.assert_not_awaited()


class CooldownTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("retry.time"))
        self.clock.monotonic.return_value = 100
        self.enterContext(patch("watchdog.POST_REAUTH_SETTLE_S", 0))
        self.clock.time.return_value = 1000
        settings = SimpleNamespace(data_dir=self.enterContext(TemporaryDirectory()), reauth_cooldown_hours=12,
                                   email="test", password="test", dry_run=False, reload_probe=False)
        self.ha = AsyncMock()
        self.ha.list_flows.return_value = []
        self.ha.get_entry.return_value = {"state": "loaded"}
        self.status = Mock()
        self.watch = Watchdog(settings, self.ha, self.status)
        self.watch._reauth = AsyncMock()
        self.entry = {"entry_id": "one", "state": "setup_error", "reason": "invalid_grant"}

    async def test_failure_blocks_shared_account_until_expiry(self):
        self.watch._reauth.side_effect = [ReauthError("failed"), None]
        with self.assertLogs("watchdog", level="ERROR"):
            self.assertFalse((await self.watch._check_entry(self.entry))[0])
        self.clock.monotonic.return_value += 12 * 3600 - 1
        ok, message = await self.watch._check_entry(dict(self.entry, entry_id="two"))
        self.assertFalse(ok)
        self.assertIn("paused", message)
        self.watch._reauth.assert_awaited_once()
        self.status.reauth_result.assert_called_once_with(False, "failed")
        self.clock.monotonic.return_value += 1
        self.assertTrue((await self.watch._check_entry(self.entry))[0])
        self.assertEqual(self.watch._reauth.await_count, 2)

    async def test_unloaded_entry_starts_pause(self):
        self.ha.get_entry.return_value = self.entry
        await self.watch._check_entry(self.entry)
        self.assertIn("paused", (await self.watch._check_entry(self.entry))[1])

    async def test_verification_error_starts_pause(self):
        self.ha.get_entry.side_effect = HaApiError("unavailable")
        with self.assertLogs("watchdog", level="ERROR"):
            await self.watch._check_entry(self.entry)
        self.assertIn("paused", (await self.watch._check_entry(self.entry))[1])

    async def test_success_does_not_block_next_entry(self):
        for key in ("one", "two"):
            self.assertTrue((await self.watch._check_entry(dict(self.entry, entry_id=key)))[0])
        self.assertEqual(self.watch._reauth.await_count, 2)
