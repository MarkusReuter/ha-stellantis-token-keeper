"""HTTP login worker, API-compatible with the integration's remote OAuth mode.

    POST /            {"url": <oauth authorize url>, "email": ..., "password": ...}
                      -> 200 {"code": "<oauth code>"}
                      -> 4xx/5xx {"message": "<reason>", "code": <status>}
    GET  /health      {"status": "ok"}
    GET  /status      watchdog and worker status as JSON
"""
from __future__ import annotations

import asyncio
import math
from collections import deque
import logging
import time
from urllib.parse import parse_qs, urlsplit

from aiohttp import web

from retry import retry_delay
from oauth_login import _url_allowed, OauthBrowserError, fetch_oauth_code

_LOGGER = logging.getLogger(__name__)


def _locale_from_url(url: str) -> str | None:
    try:
        return parse_qs(urlsplit(url).query).get("locale", [None])[0]
    except Exception:  # noqa: BLE001
        return None


class LoginWorker:
    def __init__(self, settings, status):
        self._settings = settings
        self._status = status
        self._lock = asyncio.Lock()
        self._attempts: deque[float] = deque()
        self.app = web.Application(client_max_size=64 * 1024)
        self.app.add_routes([
            web.post("/", self.handle_login),
            web.get("/health", self.handle_health),
            web.get("/status", self.handle_status),
        ])
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "0.0.0.0", self._settings.worker_port)
        await site.start()
        _LOGGER.info("Login worker listening on port %s", self._settings.worker_port)

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def get_code(self, url: str, email: str, password: str) -> str:
        """Run one browser login. Serialised: one Chromium at a time."""
        async with self._lock:
            started = time.monotonic()
            try:
                code = await fetch_oauth_code(
                    url, email, password,
                    timeout_s=self._settings.login_timeout_seconds,
                    debug_dir=self._settings.debug_dir,
                    locale=_locale_from_url(url),
                )
            except OauthBrowserError as err:
                if err.network:
                    self._status.worker_retry = 900
                elif err.status:
                    self._status.worker_retry = retry_delay(
                        err.status, err.retry_after, self._settings.reauth_cooldown_hours * 3600)
                self._status.worker_result(False, time.monotonic() - started)
                raise
            except Exception as err:  # noqa: BLE001
                self._status.worker_result(False, time.monotonic() - started)
                raise OauthBrowserError("Unexpected browser error") from err
            self._status.worker_result(True, time.monotonic() - started)
            return code

    async def login(self, url: str, email: str, password: str) -> str:
        if not isinstance(url, str) or not _url_allowed(url):
            _LOGGER.warning("Rejected login request: URL not allowed")
            raise OauthBrowserError("URL not allowed")
        # No await between checking the limit and reserving a slot.
        now = time.monotonic()
        window = self._settings.login_rate_limit_minutes * 60
        while self._attempts and self._attempts[0] + window <= now:
            self._attempts.popleft()
        if len(self._attempts) >= self._settings.max_login_attempts:
            seconds = math.ceil(self._attempts[0] + window - now)
            self._status.worker_retry = seconds
            raise OauthBrowserError("Too many login requests", 429, str(seconds))
        if self._lock.locked():
            self._status.worker_retry = 30
            raise OauthBrowserError("Login already in progress", 429, "30")
        self._attempts.append(now)
        _LOGGER.info("Login request at %s", urlsplit(url).hostname)
        return await self.get_code(url, email, password)

    async def handle_login(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            return self._error("Invalid JSON body", 400)
        if not isinstance(payload, dict):
            return self._error("Expected a JSON object", 400)
        url = payload.get("url")
        email = payload.get("email")
        password = payload.get("password")
        if not all(isinstance(value, str) and value for value in (url, email, password)):
            return self._error("Missing required params (url, email, password)", 400)
        try:
            code = await self.login(url, email, password)
        except OauthBrowserError as err:
            _LOGGER.warning("Login failed: %s", err)
            if err.status == 429:
                return self._error(str(err), 429, self._status.worker_retry)
            return self._error(str(err), 400)
        _LOGGER.info("Login succeeded, code captured (%d chars)", len(code))
        return web.json_response({"code": code})

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def handle_status(self, request: web.Request) -> web.Response:
        return web.json_response(self._status.as_dict())

    @staticmethod
    def _error(message: str, status: int, retry_after: int | None = None) -> web.Response:
        headers = {"Retry-After": str(retry_after)} if retry_after else {}
        return web.json_response({"message": message, "code": status}, status=status, headers=headers)
