import json
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from oauth_login import _code_from_url, _trusted_page, _url_allowed
from retry import Cooldown, retry_delay
from settings import Settings, load
from status_mqtt import MqttPublisher, Status
from worker import LoginWorker

URL = "https://idpcvs.opel.com/am/oauth2/authorize?redirect_uri=mymopsdk://oauth2redirect/nl"


class PolicyTests(TestCase):
    def test_return_to_same_brand_and_country(self):
        self.assertTrue(_url_allowed(URL))
        self.assertFalse(_url_allowed(URL.replace("mymopsdk", "mymap")))
        self.assertFalse(_url_allowed(URL + "&redirect_uri=https://example.org"))
        self.assertFalse(_trusted_page("https://example.org/login", "idpcvs.opel.com"))
        target = "mymopsdk://oauth2redirect/nl"
        for uri in (target.replace("/nl", "/be"), target.replace("mymopsdk", "mymap")):
            self.assertIsNone(_code_from_url(uri + "?code=abc", "mymopsdk", target))
        self.assertEqual(_code_from_url(target + "?code=abc", "mymopsdk", target), "abc")

    @patch("retry.time")
    def test_persistent_timer(self, clock):
        with TemporaryDirectory() as tmp:
            clock.time.return_value = 100
            clock.monotonic.return_value = 50
            timer = Cooldown(tmp)
            timer.record(3600)
            clock.time.return_value += 300
            clock.monotonic.return_value = 1
            restored = Cooldown(tmp)
            self.assertEqual(restored.remaining, 3300)
            self.assertEqual(restored.failures, 1)
            restored.record(0)
            self.assertEqual(Cooldown(tmp).remaining, 0)
            self.assertEqual(Cooldown(tmp).failures, 0)

    def test_retry_after(self):
        self.assertEqual(retry_delay(429, "120", 900), 120)
        self.assertEqual(retry_delay(429, "invalid", 900), 900)
        self.assertEqual(retry_delay(502, None, 900), 3600)
        with patch("retry.time.time", return_value=100):
            header = format_datetime(datetime.fromtimestamp(300, timezone.utc), usegmt=True)
            self.assertEqual(retry_delay(503, header, 900), 200)

    def test_mqtt(self):
        status = Status("test")
        publisher = MqttPublisher.__new__(MqttPublisher)
        publisher._client = Mock()
        publisher._state_topic = "test/state"
        publisher._version = "test"
        publisher._language = "en"
        publisher._connected = False
        status.attach(publisher)
        status.timer(2000000000, 3)
        status.available(True)
        status.reauth_result(False, "MFA required")
        publisher._on_connect(publisher._client, None, None, 0)
        calls = publisher._client.publish.call_args_list
        state = json.loads(next(c.args[1] for c in calls if c.args[0] == "test/state"))
        for key in ("worker_available", "cooldown_active", "consecutive_failures", "next_retry", "last_error"):
            self.assertTrue(any(c.args[0].endswith(f"/{key}/config") for c in calls))
            self.assertTrue(state[key])
        self.assertEqual(state["consecutive_failures"], 3)
        status.timer(0, 0)
        self.assertEqual(status.as_dict()["cooldown_active"], "OFF")

    def test_custom_options(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "options.json"
            path.write_text('{"reauth_cooldown_hours": 7, "language": "nl"}')
            self.assertEqual(load(path).reauth_cooldown_hours, 7)
            self.assertEqual(load(path).language, "nl")


class WorkerTests(IsolatedAsyncioTestCase):
    async def test_limit_and_recovery(self):
        worker = LoginWorker(Settings("", "", max_login_attempts=1), Status("test"))
        worker.get_code = AsyncMock(return_value="test")
        payload = dict(url=URL, email="a", password="b")
        async with TestClient(TestServer(worker.app)) as client:
            with patch("worker.time") as clock:
                clock.monotonic.return_value = 0
                first = await client.post("/", json=payload)
                self.assertEqual(first.status, 200)
                self.assertNotIn("Access-Control-Allow-Origin", first.headers)
                second = await client.post("/", json=payload)
                self.assertEqual(second.status, 429)
                self.assertEqual(second.headers["Retry-After"], "900")
                worker.get_code.assert_awaited_once()
                self.assertEqual((await client.get("/health")).status, 200)
                clock.monotonic.return_value = 900
                self.assertEqual((await client.post("/", json=payload)).status, 200)
