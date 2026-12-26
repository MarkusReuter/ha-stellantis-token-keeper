## 0.1.6

- Add MQTT discovery buttons for an immediate check, a browser login test and forced re-authentication.
- Show the latest action result via MQTT and the status API. Provide English, Dutch and German button names.
- Serialize actions with watchdog checks and ignore replayed commands. Login actions respect the cooldown and worker limits.

## 0.1.5

- Make host port 3000 optional and check the worker through Docker HEALTHCHECK.
- Validate Stellantis login URLs and callbacks, limit requests and remove wildcard CORS.
- Disable sensitive browser captures by default and reduce login logging.
- Persist retry timing and expose worker and retry diagnostics via MQTT.
- Add Dutch settings, localized notification guidance and automated build checks.
- Install libatomic1 before Playwright starts so its bundled Node runtime can load libatomic.so.1.

## 0.1.4

- Clear error when the integration is too old for the 'Login service URL' field (< 2026.9.1)

## 0.1.3

- Supervisor watchdog URL (`/health`), so a hung worker is restarted, not only a dead container

## 0.1.2

- Status reports the real add-on version
- Docs list the actual entity ids

## 0.1.1

- `email` and `password` options may be empty, so the add-on starts as a plain login
  worker before credentials are entered

## 0.1.0

First version.

- Login worker on port 3000, API-compatible with the upstream Render.com service
  (`POST /` → `{"code"}`), full Chromium in the new headless mode
- Watchdog: periodic reload probe, detection of `setup_error` / pending reauth flow,
  automatic completion of the integration's reauth flow via the Home Assistant API
- Status as MQTT discovery entities (problem, last check, last reauth, last login, message)
  and persistent notification on failure
- Browser login derived from taubenhorst/StellantisHAAddon (MIT)
