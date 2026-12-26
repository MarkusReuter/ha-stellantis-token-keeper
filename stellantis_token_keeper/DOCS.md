# Stellantis Token Keeper

Companion add-on for the HACS integration
[homeassistant-stellantis-vehicles](https://github.com/andreadegiovine/homeassistant-stellantis-vehicles).
It hosts the OAuth login worker on your own Home Assistant and keeps the integration
authenticated automatically.

## Background

Stellantis invalidates the integration's refresh token roughly once a week
(`invalid_grant`). The integration refreshes tokens in a timer job that does not handle
this error: the job dies silently, no re-authentication is requested, and all entities
keep their last values until the integration is reloaded. After a reload the entry goes
to `setup_error` and Home Assistant shows the re-authentication dialog. The dialog's
"automatic" mode posts your credentials to a login service (default: a shared free
Render.com instance that is often down); the "manual" mode requires fishing the OAuth
code out of the browser's developer tools.

## What the add-on does

**Login worker** (port 3000): `POST /` with `{"url", "email", "password"}` opens the
Stellantis login page in a headless Chromium, signs in, confirms the consent form and
returns `{"code": "…"}`, exactly like the upstream worker.

The worker accepts HTTPS authorization URLs on the integration's five identity
hosts (Peugeot, Citroën, DS, Opel and Vauxhall). It checks the page origin
before filling credentials or clicking submit and consent. The OAuth callback
must match the brand and, when supplied, the requested country path.
Cross-origin browser access is disabled. The API is intended for Home Assistant
Core, not for direct calls from a dashboard running in a web browser.

**Watchdog**: every `check_interval_hours`

1. reloads the config entry (`reload_probe`), which makes an invalid token visible
   immediately instead of hours later,
2. if the entry is in `setup_error` or a re-authentication flow is pending, completes
   that flow through the Home Assistant API: automatic mode, own worker URL,
   credentials from the options, remote commands as configured,
3. publishes the result as MQTT entities and, on failure, as a persistent notification.

### Retry timing

After a failed automatic login or unsuccessful verification, the watchdog waits
12 hours by default. It checks again at the end of the pause even if the normal
interval is longer. All entries use the same credentials and share the pause.
The deadline and consecutive failure count are stored in `/data/reauth.json`
across restarts. A successful automatic login resets both.

| Failure | Response |
|---|---|
| Credentials rejected or MFA needed | Check credentials or finish the pending flow in Home Assistant. The configured pause applies. |
| Connection failure during sign-in | Retry after 15 minutes. |
| HTTP 5xx from the authorization page or Home Assistant | Retry after one hour. |
| HTTP 429 or 503 with a valid Retry-After header | Wait for the specified interval or HTTP date. |
| Browser launch fails | Retry launch once, before entering credentials. |

Direct worker requests use a separate rolling limit. The limit covers all
clients together and resets on restart. A busy worker returns HTTP 429 with
`Retry-After` instead of queuing more passwords. Health checks remain available.

## Network settings

The worker listens on port 3000 inside the add-on. Automatic re-authentication
uses the internal network. Docker checks `/health` on loopback. Leave the host port
blank unless you need access through the Home Assistant host.

To use the host IP in the integration's *Login service URL*, open the add-on's
Network settings, assign a host port to `3000/tcp`, save and restart the add-on.
For example, if you choose 3000, enter `http://<ha-ip>:3000`. Use a trusted
network only. The API accepts credentials over plain HTTP.

If you previously saved a port mapping, check the Network settings after updating.
Clear the host port and restart to disable host access. If you set `worker_url`
to the host address, clear that option too so the internal URL is used.

## Options

| Option | Default | Meaning |
|---|---|---|
| `email`, `password` | | Stellantis account (MyPeugeot etc.). Used only for the browser login on this host. |
| `check_interval_hours` | 4 | Watchdog interval. |
| `reload_probe` | true | Reload the entry on every check to surface a dead token. Costs a few seconds of unavailability per check. |
| `remote_commands` | false | Value submitted in the "remote commands" step. `true` leads to the OTP step (SMS + PIN) which cannot be automated; the flow then stays open for you to finish in the UI. |
| `login_timeout_seconds` | 90 | Timeout for one browser login. |
| `reauth_cooldown_hours` | 12 | Default pause after failed automatic login (1–168 hours). |
| `max_login_attempts` | 3 | Maximum accepted requests per rolling window (1–100). |
| `login_rate_limit_minutes` | 15 | Length of the rolling window (1–1440 minutes). |
| `language` | en | Button names, notification heading and guidance (en, nl or de). Technical details remain in English. |
| `log_level` | info | `debug` logs browser hostnames. |
| `debug_enabled` | false | Save sensitive diagnostics on login failure. |
| `worker_url` | auto | URL Home Assistant Core uses to reach the worker. Defaults to the add-on's internal hostname. |
| `ha_url`, `ha_token` | Supervisor | Override for development outside the Supervisor. |
| `mqtt_*` | Supervisor | Override the broker; by default the Mosquitto add-on's credentials are used. |

## MQTT buttons

Set up a broker such as Mosquitto and the Home Assistant MQTT integration
with discovery enabled. Restart the add-on. In **Settings → Devices & services
→ MQTT → Devices**, open **Stellantis Token Keeper**. No host port is needed.
Set `language: nl` for the Dutch names below. English and German are also
available. Existing entity names customized in Home Assistant take precedence.

| Button | Dutch name | What happens |
|---|---|---|
| Check now | Controle nu uitvoeren | Run the usual watchdog check, including the configured reload probe. A healthy entry needs no new login. A failed entry may trigger automatic re-authentication. |
| Test login | Login testen | Start a temporary OAuth reconfiguration and use the configured credentials in Chromium. Discard the authorization code and close the form without submitting it. The integration's stored tokens are left alone. |
| Force re-authentication | Herauthenticatie forceren | Complete a pending re-authentication or start OAuth reconfiguration for a loaded entry. Submit the code, preserve the current remote command setting during reconfiguration and verify that the entry loads again. This changes the account session. |

### How to test

1. Press **Check now** once. Wait for **Last action** to change from `running`
   to the check result. If the reload probe is on, allow at least 45 seconds.
2. With a loaded entry and no pending re-authentication, press **Test login**.
   Expect `browser login succeeded; code discarded`. This is a real sign-in
   with Stellantis. It verifies browser access, not token exchange.
3. Only if you want to replace the current tokens, press **Force re-authentication**.
   Wait for `re-authenticated, entry loaded` and check the last re-authentication
   timestamp and vehicle updates. The entry may briefly be unavailable.
   Finish any required MFA in Home Assistant.

**Last action** is also available as `last_action` in the MQTT state and
`GET /status`. A successful test does not update the last re-authentication
timestamp. A failed force attempt can start the normal retry pause.

### Requirements and limits

- Both login buttons require one Stellantis Vehicles entry, matching credentials,
  no active cooldown and a compatible integration. The OAuth reconfiguration
  path targets Stellantis Vehicles 2026.12.1 and requires its manual OAuth link.
  Unsupported forms stop the operation. In dry-run mode both login actions are blocked.
- A pending sign-in uses the regular watchdog flow and its `remote_commands`
  option. Complete any existing manual setup before using these buttons.
- The worker's login limit applies. Presses during an action are ignored, and
  each button accepts at most one press per minute. Allow the running action
  to finish before pressing another button.
- Restrict write access to `stellantis_token_keeper/command/+` to trusted
  clients. The three topic suffixes are `check_now`, `test_login` and
  `force_reauth`. Each expects the exact payload `PRESS`, without retain.
  Stored commands replayed by the broker at subscription time are ignored.
  Credentials and OAuth codes are never part of these commands.

## Entities (MQTT discovery)

Device *Stellantis Token Keeper*:

| Entity (IDs follow the German names) | Content |
|---|---|
| `binary_sensor.stellantis_token_keeper_problem` | `on` when the last check failed or re-authentication did not succeed |
| `sensor.stellantis_token_keeper_letzte_prufung` | time of the last watchdog check |
| `sensor.stellantis_token_keeper_letzte_neuanmeldung` | time of the last successful automatic re-authentication |
| `sensor.stellantis_token_keeper_letzter_browser_login` | time of the last successful browser login |
| `sensor.stellantis_token_keeper_letzte_meldung` | last result as text, full status as attributes |

Additional diagnostics use these keys in MQTT state and `GET /status`:

| Key | Meaning |
|---|---|
| `last_action` | Most recent button or manual check result |
| `worker_available` | HTTP worker started and listening |
| `consecutive_failures` | Failed automatic attempts since the last success |
| `cooldown_active` | Automatic retries paused |
| `next_retry` | Earliest permitted retry in UTC, empty when idle |
| `last_error` | Last automatic re-authentication error since startup |

Build your notification automation on the `problem` binary sensor.

## HTTP API

| Route | Purpose |
|---|---|
| `POST /` | login worker, upstream-compatible |
| `GET /health` | liveness |
| `GET /status` | status JSON (same content as the MQTT state) |
| `POST /check` | run a watchdog check now |

## Troubleshooting

- **Login fails with "IdP rejected the login"**: wrong credentials, or Stellantis asks
  for something new on the login page. Only with `debug_enabled: true` a screenshot and the page
  source of the last page are written to `/data/oauth_debug/`. These files may
  contain secrets. Disable capture after troubleshooting and remove old files manually.
- **MFA required (otp)**: `remote_commands` is `true`.
  Finish the SMS step in Settings → Integrations, or set the option to `false`.
- **Watchdog reports "not an auth problem"**: the entry failed for another reason
  (Stellantis backend down, network). Nothing is changed; check the integration's log.
- **Entities missing**: the Mosquitto add-on and the MQTT integration must be set up;
  otherwise the add-on logs a warning and runs without status entities.
