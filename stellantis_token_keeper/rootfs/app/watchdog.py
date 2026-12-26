"""Watchdog: keeps the Stellantis Vehicles config entry authenticated.

Every check_interval:
  1. Optionally reload the config entry ("reload probe"). The integration only
     notices an invalid refresh token during setup - at runtime the failed
     refresh is swallowed and stale data is kept. A reload turns the silent
     failure into setup_error plus a pending reauth flow.
  2. If the entry is in setup_error (invalid_grant) or a reauth flow is
     pending, drive the integration's reauth flow through the REST API:
       reauth_confirm -> oauth_mode (automatic) -> oauth_remote (own worker URL,
       credentials from the options) -> get_access_token (remote commands) ->
       options -> abort: reauth_successful.
  3. Publish the outcome (status object -> MQTT sensors).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from oauth_login import OauthBrowserError
from retry import Cooldown, retry_delay
from ha_api import HaApi, HaApiError

_LOGGER = logging.getLogger(__name__)

DOMAIN = "stellantis_vehicles"
NOTIFICATION_ID = "stellantis_token_keeper"
RELOAD_SETTLE_S = 45
POST_REAUTH_SETTLE_S = 30
MAX_FLOW_STEPS = 12
NOTIFICATIONS = {
    "en": ("Automatic sign-in failed", "Check credentials or complete the login in Home Assistant."),
    "nl": ("Automatisch aanmelden mislukt", "Controleer je inloggegevens of rond de aanmelding af in Home Assistant."),
    "de": ("Automatische Neuanmeldung fehlgeschlagen", "Zugangsdaten prüfen oder Anmeldung in Home Assistant abschließen."),
}


class ReauthError(RuntimeError):
    pass


class Watchdog:
    def __init__(self, settings, ha: HaApi, status, worker=None):
        self._settings = settings
        self._ha = ha
        self._status = status
        self._wake = asyncio.Event()
        self._last_trigger = {}
        self._worker = worker
        self._action = None
        self._busy = False
        # All entries share the same configured credentials.
        self._cooldown = Cooldown(settings.data_dir)
        self._update_timer()

    def _update_timer(self):
        self._status.timer(self._cooldown.until if self._cooldown.remaining else 0,
                           self._cooldown.failures)

    def _failed(self, message: str, delay: int | None = None):
        self._cooldown.record(delay or self._settings.reauth_cooldown_hours * 3600)
        self._update_timer()
        self._status.reauth_result(False, message)

    def trigger(self, action: str = "check_now") -> None:
        """Receive a button press on the event loop. Never queue a second login."""
        if self._busy or self._wake.is_set():
            return
        now = time.monotonic()
        if now - self._last_trigger.get(action, -60.0) < 60:
            self._status.action_result(action, "wait one minute between presses")
            return
        self._last_trigger[action] = now
        self._action = action
        self._wake.set()

    async def run(self) -> None:
        due = time.monotonic() + 20
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), max(0, due - time.monotonic()))
            except asyncio.TimeoutError:
                pass
            action = self._action
            self._action = None
            self._wake.clear()
            self._busy = True
            try:
                if action:
                    self._status.action_result(action, "running")
                if action in ("test_login", "force_reauth"):
                    result = await self._manual_login(action)
                else:
                    await self.check()
                    result = self._status.last_message
                if action:
                    self._status.action_result(action, result)
            except Exception as err:  # Never include credentials or flow responses in status.
                _LOGGER.error("Watchdog action failed (%s)", type(err).__name__)
                if action:
                    self._status.action_result(action, "failed; check Home Assistant")
                if action in (None, "check_now"):
                    self._status.check_result(False, "watchdog check failed")
            finally:
                self._busy = False
            now = time.monotonic()
            if action in (None, "check_now"):
                due = now + self._settings.check_interval_seconds
            if remaining := self._cooldown.remaining:
                due = min(due, now + remaining)

    async def _manual_login(self, action: str) -> str:
        s = self._settings
        if s.dry_run or not (s.email and s.password):
            return "disabled in dry-run or without credentials"
        if self._cooldown.remaining:
            return "paused; check next_retry"
        entries = await self._ha.get_entries(DOMAIN)
        if len(entries) != 1:
            return "requires exactly one Stellantis entry"
        entry = entries[0]
        entry_id = entry["entry_id"]
        force = action == "force_reauth"
        pending = await self._find_reauth_flow(entry_id)
        if pending or entry.get("state") != "loaded":
            if force and (pending or entry.get("state") in ("setup_error", "setup_retry")):
                _, message = await self._check_entry(entry, probe=False)
                return message
            return "requires a loaded entry without pending re-authentication"
        self._status.worker_retry = None
        try:
            await self._oauth_reconfigure(entry_id, force)
            if not force:
                return "browser login succeeded; code discarded"
            await asyncio.sleep(POST_REAUTH_SETTLE_S)
            updated = await self._ha.get_entry(DOMAIN, entry_id)
            if not updated or updated.get("state") != "loaded":
                raise ReauthError("entry did not load after sign-in")
        except (ReauthError, HaApiError, OauthBrowserError) as err:
            message = str(err) if isinstance(err, ReauthError) else "login or Home Assistant request failed"
            if force:
                self._failed(message, self._status.worker_retry)
            return message
        self._cooldown.record(0)
        self._update_timer()
        self._status.reauth_result(True, "re-authenticated")
        return "re-authenticated, entry loaded"

    async def _oauth_reconfigure(self, entry_id: str, force: bool) -> None:
        """Use only the OAuth reconfigure flow we opened, never a user's open form."""
        form = await self._ha.start_reconfigure(DOMAIN, entry_id)
        flow_id = form.get("flow_id")
        if not flow_id or form.get("type") != "form":
            raise ReauthError("reconfiguration unavailable")

        def require_step(step):
            if (form.get("type") != "form" or form.get("step_id") != step
                    or form.get("errors") or form.get("flow_id") != flow_id):
                raise ReauthError(f"expected {step}; check integration compatibility")

        try:
            require_step("reconfigure")
            form = await self._ha.post_flow(flow_id, {"reconfigure": "oauth"})
            require_step("oauth_mode")
            form = await self._ha.post_flow(flow_id, {"oauth_manual_mode": True})
            require_step("oauth_manual")
            link = (form.get("description_placeholders") or {}).get("oauth_link", "")
            match = re.fullmatch(r"\[[^\]]+\]\((https://[^\s]+)\)", link)
            if not match:
                raise ReauthError("missing OAuth link")
            code = await self._worker.login(match[1], self._settings.email, self._settings.password)
            if not force:
                return
            form = await self._ha.post_flow(flow_id, {"oauth_code": code})
            require_step("get_access_token")
            # Preserve the entry's remote command setting, including an explicit False.
            remote = next((f.get("default") for f in form.get("data_schema", [])
                           if f.get("name") == "remote_commands"), None)
            if not isinstance(remote, bool):
                raise ReauthError("cannot determine remote command setting")
            form = await self._ha.post_flow(flow_id, {"remote_commands": remote})
            if form.get("type") != "abort" or form.get("reason") != "reconfigure_successful":
                raise ReauthError("OAuth reconfiguration did not finish")
        finally:
            if form.get("type") == "form":
                try:
                    await self._ha.delete_flow(flow_id)
                except HaApiError as err:
                    if err.status != 404:
                        _LOGGER.warning("Could not close the temporary OAuth flow")

    async def check(self) -> None:
        _LOGGER.info("Watchdog check started")
        self._update_timer()
        entries = await self._ha.get_entries(DOMAIN)
        if not entries:
            self._status.check_result(False, "no stellantis_vehicles config entry found")
            _LOGGER.warning("No %s config entry found", DOMAIN)
            return

        all_ok = True
        messages = []
        for entry in entries:
            ok, message = await self._check_entry(entry)
            all_ok = all_ok and ok
            messages.append(f"{entry.get('title')}: {message}")
        summary = "; ".join(messages)
        self._status.check_result(all_ok, summary)
        _LOGGER.info("Watchdog check finished: %s", summary)

        if self._settings.dry_run:
            return
        try:
            if all_ok:
                await self._ha.dismiss_notification(NOTIFICATION_ID)
            else:
                title, advice = NOTIFICATIONS[self._settings.language]
                await self._ha.persistent_notification(
                    NOTIFICATION_ID, "Stellantis Token Keeper",
                    f"{title}. {advice}\n\n{summary}")
        except HaApiError as err:
            _LOGGER.debug("Notification update failed: %s", err)

    async def _check_entry(self, entry: dict, *, probe=True) -> tuple[bool, str]:
        entry_id = entry["entry_id"]
        state = entry.get("state")
        _LOGGER.info("Entry %s (%s): state=%s reason=%s", entry.get("title"), entry_id, state, entry.get("reason"))

        if probe and state == "loaded" and self._settings.reload_probe:
            if self._settings.dry_run:
                _LOGGER.info("[dry-run] would reload entry %s", entry_id)
            else:
                _LOGGER.info("Reload probe: reloading entry %s", entry_id)
                await self._ha.reload_entry(entry_id)
                await asyncio.sleep(RELOAD_SETTLE_S)
                entry = await self._ha.get_entry(DOMAIN, entry_id) or entry
                state = entry.get("state")
                _LOGGER.info("After reload: state=%s reason=%s", state, entry.get("reason"))

        flow = await self._find_reauth_flow(entry_id)
        needs_reauth = flow is not None or state in ("setup_error", "setup_retry")
        if not needs_reauth:
            return True, f"ok ({state})"

        if state == "loaded" and flow is not None:
            # Entry is loaded but a stale reauth flow lingers: complete it anyway,
            # it refreshes the tokens.
            _LOGGER.info("Entry loaded but reauth flow pending, completing it")

        reason = str(entry.get("reason") or "")
        if flow is None and "invalid_grant" not in reason and state != "setup_retry":
            return False, f"{state}: {reason or 'unknown reason'} (not an auth problem, nothing to do)"

        if not self._settings.email or not self._settings.password:
            return False, "re-authentication needed but no credentials configured"
        if self._settings.dry_run:
            return False, f"[dry-run] would re-authenticate (state={state}, flow={'yes' if flow else 'no'})"

        remaining = self._cooldown.remaining
        if remaining > 0:
            return False, f"re-authentication paused for {remaining / 3600:.1f} h after a failed attempt"

        try:
            self._status.worker_retry = None
            await self._reauth(entry_id, flow)
            await asyncio.sleep(POST_REAUTH_SETTLE_S)
            entry = await self._ha.get_entry(DOMAIN, entry_id) or {}
        except (ReauthError, HaApiError) as err:
            _LOGGER.error("Re-authentication failed: %s", err)
            delay = self._status.worker_retry
            if isinstance(err, HaApiError):
                if isinstance(err.__cause__, (TimeoutError, OSError)) or err.status is None:
                    delay = 900
                else:
                    delay = retry_delay(err.status, err.retry_after, self._settings.reauth_cooldown_hours * 3600)
            self._failed(str(err), delay)
            return False, f"re-authentication failed: {err}"

        state = entry.get("state")
        if state == "loaded":
            self._cooldown.record(0)
            self._update_timer()
            self._status.reauth_result(True, "re-authenticated")
            return True, "re-authenticated, entry loaded"
        self._failed(f"entry state after reauth: {state}", self._status.worker_retry)
        return False, f"re-authentication done but entry is {state}: {entry.get('reason')}"

    # ------------------------------------------------------------------

    async def _find_reauth_flow(self, entry_id: str) -> dict | None:
        for flow in await self._ha.list_flows():
            ctx = flow.get("context") or {}
            if flow.get("handler") == DOMAIN and ctx.get("source") == "reauth" and ctx.get("entry_id") == entry_id:
                return flow
        return None

    async def _reauth(self, entry_id: str, flow: dict | None) -> None:
        if flow is None:
            # A failed setup starts the reauth flow; make sure one exists.
            _LOGGER.info("No reauth flow pending, reloading entry to trigger one")
            await self._ha.reload_entry(entry_id)
            for _ in range(6):
                await asyncio.sleep(5)
                flow = await self._find_reauth_flow(entry_id)
                if flow:
                    break
            if flow is None:
                raise ReauthError("integration did not start a reauth flow after reload")

        flow_id = flow["flow_id"]
        _LOGGER.info("Driving reauth flow %s (current step: %s)", flow_id, flow.get("step_id"))
        # Do not GET the flow: Home Assistant re-renders the current step for a GET,
        # which for get_access_token would exchange the code a second time. The
        # progress list carries the step id, and the forms we answer without
        # looking at their schema; later steps come back as POST results.
        current = {"type": "form", "step_id": flow.get("step_id") or "reauth_confirm"}
        started = time.monotonic()
        for _ in range(MAX_FLOW_STEPS):
            kind = current.get("type")
            if kind == "abort":
                reason = current.get("reason")
                if reason == "reauth_successful":
                    _LOGGER.info("Reauth flow finished successfully in %.0fs", time.monotonic() - started)
                    return
                raise ReauthError(f"flow aborted: {reason}")
            if kind == "create_entry":
                _LOGGER.info("Reauth flow created entry")
                return
            if kind != "form":
                raise ReauthError(f"unexpected flow result type {kind}")

            errors = current.get("errors") or {}
            step = current.get("step_id")
            if errors:
                raise ReauthError(f"step {step} returned errors: {errors}")

            user_input = self._answer(step, current)
            if user_input is None:
                raise ReauthError(f"step {step} cannot be completed automatically")
            _LOGGER.info("Submitting step %s", step)
            try:
                current = await self._ha.post_flow(flow_id, user_input)
            except HaApiError as err:
                if step == "oauth_remote" and "oauth_code_url" in str(err):
                    raise ReauthError(
                        "the installed Stellantis Vehicles integration has no 'Login service URL' field "
                        "(needs version 2026.9.1 or newer) - update it via HACS and restart Home Assistant") from err
                raise
        raise ReauthError("too many flow steps")

    def _answer(self, step: str, form: dict) -> dict | None:
        s = self._settings
        if step == "reauth_confirm":
            return {}
        if step == "oauth_mode":
            return {"oauth_manual_mode": False}
        if step == "oauth_remote":
            if not s.worker_url:
                raise ReauthError("worker_url is not set")
            return {"email": s.email, "password": s.password, "oauth_code_url": s.worker_url}
        if step == "get_access_token":
            return {"remote_commands": bool(s.remote_commands)}
        if step == "otp":
            raise ReauthError("MFA required (otp). Complete the SMS and PIN step in Home Assistant.")
        if step == "options":
            return self._defaults(form)
        if step == "oauth_manual":
            return None
        # Unknown step: try the schema defaults, fail if a required field has none.
        return self._defaults(form, strict=True)

    @staticmethod
    def _defaults(form: dict, strict: bool = False) -> dict | None:
        result = {}
        for field in form.get("data_schema") or []:
            name = field.get("name")
            if "default" in field:
                result[name] = field["default"]
            elif field.get("required"):
                if strict:
                    return None
        return result
