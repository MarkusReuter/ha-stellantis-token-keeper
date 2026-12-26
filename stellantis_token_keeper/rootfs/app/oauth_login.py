"""Headless-browser login to obtain the Stellantis OAuth authorization code.

Derived from taubenhorst/StellantisHAAddon, app/oauth_browser/login.py
(Copyright (c) 2026 Kilian Taubmann, MIT License). Clean-room implementation,
no code from the unlicensed upstream worker repositories.

Flow: open the OAuth authorize URL, fill the Gigya login form, confirm the
consent form, then catch the redirect to the app scheme (mym*://...?code=...)
which the browser cannot follow. Depending on the Chromium build that shows
up as a failed request, as a plain request event, as a 30x response with a
Location header or as a frame navigation - all four are watched.

Chromium is launched per call and closed afterwards to keep the memory
footprint low. Every step has a timeout and the browser teardown is bounded
too, so a stuck Chromium cannot hang the caller.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from urllib.parse import parse_qs, urlsplit

_LOGGER = logging.getLogger(__name__)

# Selectors of the Stellantis/Gigya login page. Kept in one place because
# they are the part most likely to break on upstream UI changes.
SEL_EMAIL = "#gigya-login-form input[name='username']"
SEL_PASSWORD = "#gigya-login-form input[name='password']"
SEL_SUBMIT = "#gigya-login-form input[type='submit']"
SEL_AUTHORIZE = "#cvs_from input[type='submit']"
# Inline error of the Gigya login form (wrong password, locked account, ...).
SEL_FORM_ERROR = "#gigya-login-form .gigya-error-msg-active, #gigya-login-form .gigya-error-display-active"

_SCHEMES = {
    "idpcvs.peugeot.com": "mymap",
    "idpcvs.citroen.com": "mymacsdk",
    "idpcvs.driveds.com": "mymdssdk",
    "idpcvs.opel.com": "mymopsdk",
    "idpcvs.vauxhall.co.uk": "mymvxsdk",
}
CLOSE_TIMEOUT_S = 10.0

CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--no-first-run",
    "--no-zygote",
]


class OauthBrowserError(RuntimeError):
    def __init__(self, message, status=None, retry_after=None, *, network=False):
        self.network = network
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _trusted_page(url: str, host: str) -> bool:
    if not url.isprintable() or "\\" in url or " " in url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc.isascii()
            and parts.netloc.lower() in (host, host + ":443") and host in _SCHEMES)


def _url_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        if not _trusted_page(url, parts.hostname or "") or "#" in url or parts.path != "/am/oauth2/authorize":
            return False
        redirects = parse_qs(parts.query, keep_blank_values=True).get("redirect_uri", [])
        if not redirects:
            return True
        target = urlsplit(redirects[0])
        return (len(redirects) == 1 and target.scheme == _SCHEMES[parts.hostname]
                and target.netloc == "oauth2redirect" and not target.query and not target.fragment
                and target.path.startswith("/") and target.path[1:].isascii()
                and target.path[1:].isalpha() and len(target.path) == 3)
    except ValueError:
        return False


def _code_from_url(url: str, scheme: str, expected: str | None) -> str | None:
    try:
        parts = urlsplit(url)
        if parts.scheme != scheme or parts.netloc != "oauth2redirect":
            return None
        if expected and parts.path != urlsplit(expected).path:
            return None
        return parse_qs(parts.query).get("code", [None])[0]
    except ValueError:
        return None


def redact(url: str) -> str:
    """Keep only the host for diagnostics."""
    try:
        return urlsplit(url).hostname or "<no host>"
    except ValueError:
        return "<invalid URL>"


async def _bounded(coro, timeout: float, what: str) -> None:
    try:
        await asyncio.wait_for(coro, timeout)
    except asyncio.TimeoutError:
        _LOGGER.warning("%s did not finish within %.0fs, giving up on it", what, timeout)
    except Exception as err:  # noqa: BLE001 - teardown must never mask the real error
        _LOGGER.debug("%s failed: %s", what, err)


async def fetch_oauth_code(oauth_url: str, email: str, password: str,
                           timeout_s: float = 60.0, debug_dir: str | None = None,
                           on_event=None, locale: str | None = None) -> str:
    """Return the OAuth authorization code for the given credentials.

    ``locale``: browser locale (e.g. ``de-DE``). ``debug_dir``: if set, a
    screenshot and page source are written there when no code could be
    captured. ``on_event(source, url)`` is called for every URL seen.
    """
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright
    except ImportError as err:  # pragma: no cover
        raise OauthBrowserError("playwright is not installed") from err

    if not _url_allowed(oauth_url):
        raise OauthBrowserError("Untrusted authorization URL")
    origin = urlsplit(oauth_url)
    host = origin.hostname
    callback = parse_qs(origin.query).get("redirect_uri", [None])[0]
    loop = asyncio.get_running_loop()
    code_future: asyncio.Future[str] = loop.create_future()
    started = time.monotonic()

    def seen(source: str, url: str) -> None:
        if not url:
            return
        _LOGGER.debug("[%5.1fs] %-16s %s", time.monotonic() - started, source, redact(url))
        if on_event:
            on_event(source, url)
        code = _code_from_url(url, _SCHEMES[host], callback)
        if code and not code_future.done():
            code_future.set_result(code)

    failure_future: asyncio.Future[str] = loop.create_future()

    def on_response(response) -> None:
        if 300 <= response.status < 400:
            seen("response-location", response.headers.get("location", ""))

    def on_navigated(frame) -> None:
        seen("framenavigated", frame.url)
        if "failedlogin" in frame.url.lower() and not failure_future.done():
            failure_future.set_result(frame.url)

    pw = await async_playwright().start()
    browser = None
    page = None
    try:
        # Only retry a crash before any credentials can have been submitted.
        for attempt in range(2):
            try:
                browser = await _launch(pw)
                break
            except Exception:
                if attempt:
                    raise
        context = await browser.new_context(viewport={"width": 1280, "height": 720},
                                            locale=locale or "en-US")
        page = await context.new_page()
        async def guard(route):
            request = route.request
            if (request.is_navigation_request() and request.frame == page.main_frame
                    and not _trusted_page(request.url, host)):
                await route.abort()
                return
            await route.continue_()

        await page.route("**/*", guard)

        def require_origin():
            # Playwright routing sees only the first request of an HTTP redirect chain.
            if not _trusted_page(page.url, host):
                raise OauthBrowserError("Untrusted login redirect")

        page.on("request", lambda r: seen("request", r.url))
        page.on("requestfailed", lambda r: seen("requestfailed", r.url))
        page.on("response", on_response)
        page.on("framenavigated", on_navigated)

        ms = int(timeout_s * 1000)
        _LOGGER.debug("Opening OAuth page")
        try:
            response = await page.goto(oauth_url, wait_until="domcontentloaded", timeout=ms)
        except Exception as err:
            if "net::ERR_" in str(err) or isinstance(err, (TimeoutError, PlaywrightTimeout)):
                raise OauthBrowserError("Identity provider connection failed", network=True) from err
            raise
        require_origin()
        if response and response.status >= 400:
            raise OauthBrowserError("Identity provider unavailable", response.status,
                                    response.headers.get("retry-after"))
        await page.wait_for_selector(SEL_EMAIL, timeout=ms)
        require_origin()
        await page.fill(SEL_EMAIL, email)
        require_origin()
        await page.fill(SEL_PASSWORD, password)
        require_origin()
        await page.click(SEL_SUBMIT)
        _LOGGER.debug("Credentials submitted, waiting for consent form or app redirect")

        async def wait_consent() -> None:
            await page.wait_for_selector(SEL_AUTHORIZE, timeout=ms)
            require_origin()
            await page.click(SEL_AUTHORIZE)
            _LOGGER.debug("Consent submitted, waiting for app redirect")

        async def wait_form_error() -> str:
            # Gigya shows wrong credentials as an inline error on the same page;
            # catch it early instead of waiting for the consent-form timeout.
            el = await page.wait_for_selector(SEL_FORM_ERROR, state="visible", timeout=ms)
            text = " ".join(((await el.inner_text()) or "").split())
            return text or "login form reported an error"

        consent_task = loop.create_task(wait_consent())
        error_task = loop.create_task(wait_form_error())
        # Wrappers so asyncio.wait() never cancels the shared futures; they are
        # cancelled below, otherwise they linger as pending tasks.
        code_wait = asyncio.ensure_future(asyncio.shield(code_future))
        failure_wait = asyncio.ensure_future(asyncio.shield(failure_future))
        try:
            # Whatever comes first: the code, the IdP's failure page, an inline
            # form error, or the consent form (after which the code follows).
            done, _ = await asyncio.wait(
                [code_wait, failure_wait, consent_task, error_task],
                timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
            if failure_future.done():
                await _dump_debug(page, debug_dir)
                raise OauthBrowserError("Stellantis IdP rejected the login")
            if error_task in done and not error_task.exception() and not code_future.done():
                await _dump_debug(page, debug_dir)
                raise OauthBrowserError("Login form error")
            if not code_future.done():
                if not done:
                    await _dump_debug(page, debug_dir)
                    raise OauthBrowserError("Neither consent form nor redirect appeared (timeout)")
                if consent_task in done and consent_task.exception():
                    await _dump_debug(page, debug_dir)
                    raise OauthBrowserError("Login or consent form not found")
                # Consent clicked: give the redirect the remaining time (at least a few seconds).
                remaining = max(10.0, timeout_s - (time.monotonic() - started))
                try:
                    await asyncio.wait_for(asyncio.shield(code_future), timeout=remaining)
                except asyncio.TimeoutError as err:
                    await _dump_debug(page, debug_dir)
                    if failure_future.done():
                        raise OauthBrowserError("Stellantis IdP rejected the login") from err
                    raise OauthBrowserError("No authorization code captured (timeout)") from err
            return code_future.result()
        finally:
            for task in (consent_task, error_task, code_wait, failure_wait):
                if not task.done():
                    task.cancel()
    finally:
        if browser is not None:
            await _bounded(browser.close(), CLOSE_TIMEOUT_S, "browser.close()")
        await _bounded(pw.stop(), CLOSE_TIMEOUT_S, "playwright.stop()")


async def _launch(pw):
    """Real Chromium in the new headless mode (same UA and fingerprint as a
    normal Chrome) - the headless shell is rejected by the Stellantis IdP.
    Falls back to the shell when the full browser is not installed."""
    try:
        browser = await pw.chromium.launch(channel="chromium", headless=True, args=CHROMIUM_ARGS)
        _LOGGER.debug("Chromium (new headless) %s", browser.version)
        return browser
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Full Chromium not available (%s), using headless shell",
                        (str(err).splitlines() or [repr(err)])[0])
        browser = await pw.chromium.launch(headless=True, args=CHROMIUM_ARGS)
        _LOGGER.debug("Chromium headless shell %s", browser.version)
        return browser


async def _dump_debug(page, debug_dir: str | None) -> None:
    if not page:
        return
    try:
        final_url = page.url
        _LOGGER.warning("Stuck on %s", redact(final_url))
        if debug_dir:
            os.makedirs(debug_dir, exist_ok=True)
            await asyncio.wait_for(page.screenshot(path=os.path.join(debug_dir, "oauth_last_page.png")), 10)
            with open(os.path.join(debug_dir, "oauth_last_page.txt"), "w", encoding="utf-8") as f:
                f.write(redact(final_url) + "\n")
                f.write(await asyncio.wait_for(page.content(), 10))
            _LOGGER.warning("Screenshot and page source written to %s", debug_dir)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not write debug output: %s", err)


def _cli() -> None:  # pragma: no cover - manual diagnostics
    import argparse
    import getpass
    import sys

    parser = argparse.ArgumentParser(description="Diagnose the headless Stellantis login")
    parser.add_argument("--url", required=True, help="OAuth authorize URL (as shown in the integration's manual step)")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", default=None, help="Asked interactively when omitted")
    parser.add_argument("--locale", default="de-DE")
    parser.add_argument("--timeout", type=float, default=90.0)
    parser.add_argument("--debug-dir", default=None)
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("asyncio").setLevel(logging.INFO)
    password = args.password or getpass.getpass("Passwort: ")

    async def run() -> int:
        events: list[tuple[str, str]] = []
        try:
            code = await fetch_oauth_code(args.url, args.email, password, args.timeout, args.debug_dir,
                                          on_event=lambda s, u: events.append((s, u)), locale=args.locale)
        except OauthBrowserError as err:
            print("FEHLER:", err)
            code = None
        print("\nGesehene Hosts:")
        for source, seen_url in events:
            print(f"  {source:16s} {redact(seen_url)}")
        print("\nErgebnis:", "Code erhalten (%d Zeichen)" % len(code) if code else "kein Code")
        return 0 if code else 1

    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    _cli()
