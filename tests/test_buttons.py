"""MQTT command routing and simulated Home Assistant config flows."""
import asyncio
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, call, patch

from settings import Settings
from status_mqtt import MqttPublisher, PREFIX, Status, TOPICS
from watchdog import Watchdog
from worker import LoginWorker

URL = "https://idpcvs.opel.com/am/oauth2/authorize?redirect_uri=mymopsdk://oauth2redirect/nl"


def form(step, **fields):
    return dict(flow_id="own", type="form", step_id=step, **fields)


class ButtonTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings("user", "password", data_dir=self.enterContext(TemporaryDirectory()),
                                 reload_probe=False)
        self.status = Status("0.1.6")
        self.worker = LoginWorker(self.settings, self.status)
        self.worker.get_code = AsyncMock(return_value="private-code")
        self.ha = AsyncMock()
        self.entry = dict(entry_id="entry", state="loaded")
        self.ha.get_entries.return_value = [self.entry]
        self.ha.get_entry.return_value = self.entry
        self.ha.list_flows.return_value = []
        self.ha.start_reconfigure.return_value = form("reconfigure")
        self.forms = [form("oauth_mode"),
                      form("oauth_manual", description_placeholders={"oauth_link": f"[MyOpel]({URL})"}),
                      form("get_access_token", data_schema=[{"name": "remote_commands", "default": True}]),
                      dict(type="abort", reason="reconfigure_successful")]
        self.ha.post_flow.side_effect = self.forms
        self.watch = Watchdog(self.settings, self.ha, self.status, self.worker)
        self.enterContext(patch("watchdog.POST_REAUTH_SETTLE_S", 0))

    async def press(self, action):
        loop = asyncio.create_task(self.watch.run())
        try:
            self.watch.trigger(action)
            async with asyncio.timeout(2):
                while not self.status.last_action or self.status.last_action.endswith(": running"):
                    await asyncio.sleep(0.005)
            self.assertNotIn("private-code", json.dumps(self.status.as_dict()))
            return self.status.last_action
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)

    async def test_check_now(self):
        self.assertIn("ok (loaded)", await self.press("check_now"))
        self.ha.start_reconfigure.assert_not_called()
        self.worker.get_code.assert_not_called()

    async def test_login_discards_code(self):
        self.assertIn("code discarded", await self.press("test_login"))
        self.worker.get_code.assert_awaited_once_with(URL, "user", "password")
        self.assertEqual(self.ha.post_flow.await_count, 2)
        self.ha.delete_flow.assert_awaited_once_with("own")
        self.assertIsNone(self.status.last_reauth)

    async def test_force_preserves_remote_commands(self):
        self.assertIn("entry loaded", await self.press("force_reauth"))
        self.ha.start_reconfigure.assert_awaited_once_with("stellantis_vehicles", "entry")
        self.assertEqual(self.ha.post_flow.await_args_list, [
            call("own", {"reconfigure": "oauth"}), call("own", {"oauth_manual_mode": True}),
            call("own", {"oauth_code": "private-code"}), call("own", {"remote_commands": True})])
        self.assertTrue(self.status.last_reauth_ok)
        self.ha.delete_flow.assert_not_called()

    async def test_bad_destination_closes_form(self):
        self.forms[1]["description_placeholders"]["oauth_link"] = "[x](https://example.org/)"
        self.assertIn("failed", await self.press("test_login"))
        self.worker.get_code.assert_not_called()
        self.ha.delete_flow.assert_awaited_once_with("own")

    async def test_failed_verification_starts_cooldown(self):
        self.ha.get_entry.return_value = {"state": "setup_error"}
        self.assertIn("did not load", await self.press("force_reauth"))
        self.assertIn("paused", await self.watch._manual_login("test_login"))
        self.assertFalse(self.status.last_reauth_ok)

    async def test_no_ambiguous_or_dry_run_login(self):
        self.ha.get_entries.return_value = [self.entry, self.entry]
        self.assertIn("exactly one", await self.watch._manual_login("force_reauth"))
        self.settings.dry_run = True
        self.assertIn("disabled", await self.watch._manual_login("test_login"))
        self.ha.start_reconfigure.assert_not_called()

    async def test_pending_login_not_replaced(self):
        self.ha.list_flows.return_value = [dict(handler="stellantis_vehicles",
                                               context=dict(source="reauth", entry_id="entry"))]
        self.watch._reauth = AsyncMock()
        self.assertIn("entry loaded", await self.press("force_reauth"))
        self.watch._reauth.assert_awaited_once()
        self.ha.start_reconfigure.assert_not_called()
        self.ha.delete_flow.assert_not_called()

    async def test_mqtt_discovery_and_filtering(self):
        cb = Mock()
        with patch("paho.mqtt.client.Client") as client:
            pub = MqttPublisher("broker", 1883, None, None, "0.1.6", cb, "nl")
            mqtt = client.return_value
            pub._on_connect(mqtt, None, None, 0)
            configs = [json.loads(c.args[1]) for c in mqtt.publish.call_args_list
                       if c.args[0].startswith(f"homeassistant/button/{PREFIX}/")]
            self.assertEqual(len(configs), 3)
            self.assertEqual({c["command_topic"] for c in configs}, set(TOPICS))
            self.assertTrue(all("state_topic" not in c and not c["retain"] for c in configs))
            for topic in TOPICS:
                for retained, dup, payload in [(True, False, b"PRESS"), (False, True, b"PRESS"),
                                                (False, False, b"press"), (False, False, b"PRESS")]:
                    pub._on_message(mqtt, None, SimpleNamespace(topic=topic, retain=retained,
                                                                dup=dup, payload=payload))
            await asyncio.sleep(0)
            self.assertEqual(cb.call_args_list, [call(key) for key in TOPICS.values()])

    async def test_no_second_action_while_busy_or_queued(self):
        self.watch.trigger("test_login")
        self.watch.trigger("force_reauth")
        self.assertEqual(self.watch._action, "test_login")
        self.watch._wake.clear()
        self.watch._busy = True
        self.watch.trigger("force_reauth")
        self.assertFalse(self.watch._wake.is_set())
        self.watch._busy = False
        self.watch.trigger("test_login")
        self.assertFalse(self.watch._wake.is_set())
        self.assertIn("one minute", self.status.last_action)

    async def test_unknown_remote_setting_stops_before_save(self):
        self.forms[2]["data_schema"] = []
        self.assertIn("cannot determine", await self.press("force_reauth"))
        self.assertEqual(self.ha.post_flow.await_count, 3)
        self.ha.delete_flow.assert_awaited_once_with("own")

    async def test_reconfigure_request(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from ha_api import HaApi

        received = []

        async def start(request):
            received.append(await request.json())
            return web.json_response(form("reconfigure"))

        app = web.Application()
        app.router.add_post("/api/config/config_entries/flow", start)
        async with TestClient(TestServer(app)) as client:
            ha = HaApi(str(client.make_url("/")), "dummy", client.session)
            result = await ha.start_reconfigure("stellantis_vehicles", "entry")
        self.assertEqual(received, [{"handler": "stellantis_vehicles", "entry_id": "entry"}])
        self.assertEqual(result["step_id"], "reconfigure")
