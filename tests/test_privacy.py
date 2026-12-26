import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from oauth_login import _dump_debug, redact
from settings import load


class PrivacyTests(IsolatedAsyncioTestCase):
    async def test_explicit_opt_in(self):
        with TemporaryDirectory() as root:
            options = Path(root) / "options.json"
            page = AsyncMock(url="https://example.org/path?token=secret#fragment")
            page.content.return_value = "<html></html>"
            for enabled in (None, False, "false", True):
                options.write_text(json.dumps(dict(data_dir=root, debug_enabled=enabled, log_level="debug")))
                with self.assertLogs("oauth_login") as logs:
                    await _dump_debug(page, load(options).debug_dir)
                self.assertNotIn("secret", str(logs.output))
                self.assertEqual((Path(root) / "oauth_debug").exists(), enabled is True)
            page.screenshot.assert_awaited_once()
            self.assertEqual(redact(page.url), "example.org")
