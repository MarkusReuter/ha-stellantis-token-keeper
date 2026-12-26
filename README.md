# Stellantis Token Keeper

Home Assistant add-on for users of the HACS integration
[homeassistant-stellantis-vehicles](https://github.com/andreadegiovine/homeassistant-stellantis-vehicles)
(Peugeot, Citroën, DS, Opel, Vauxhall). It provides three features:

1. **Self-hosted login worker.** The integration's "automatic" OAuth mode posts your
   e-mail and password to a login service that drives the Stellantis web login in a
   headless browser and returns the OAuth code. The public service runs on a free
   Render.com instance and is frequently unavailable. This add-on provides the same
   HTTP API inside Home Assistant. Automatic re-authentication uses the internal
   network. Host access is disabled by default. See [network settings](stellantis_token_keeper/DOCS.md#network-settings)
   for manual setup.

2. **Watchdog with automatic re-authentication.** Stellantis invalidates the refresh
   token roughly every week. The integration then silently keeps showing stale data
   until it is reloaded. The add-on reloads the config entry periodically, detects a
   failed token, and completes the integration's re-authentication flow on its own,
   using the credentials from the add-on options. The result is published as MQTT
   sensors, so you can build notifications on top.

3. **MQTT buttons (0.1.6).** Run a check, test the browser login without
   saving a new token, or explicitly renew the session. See the
   [button guide](stellantis_token_keeper/DOCS.md#mqtt-buttons) for prerequisites,
   test steps and the **Last action** sensor.

## Upgrading from 0.1.4

- Host port 3000 is now opt-in. If the integration uses the host IP, review
  [network settings](stellantis_token_keeper/DOCS.md#network-settings) before updating.
- Automatic login failures pause retries across restarts. Check the
  [retry policy](stellantis_token_keeper/DOCS.md#retry-timing) before changing credentials.
- Diagnostic screenshots and HTML are off by default. Existing captures in
  `/data/oauth_debug/` are not deleted. Treat those files as sensitive.
- Set `language` to `nl` or `de` for Dutch or German notification guidance.

## Installation

Settings → Add-ons → Add-on Store → ⋮ → Repositories →
`https://github.com/rroethof/ha-stellantis-token-keeper`

Then install *Stellantis Token Keeper*, fill in e-mail and password, start it.
The first build downloads Chromium and takes a few minutes.

See `stellantis_token_keeper/DOCS.md` for options, the MQTT entities and how the
re-authentication flow is driven.

## Disclaimer

Unofficial community project, not affiliated with or endorsed by Stellantis.
Uses the same non-public login pages as the upstream integration, which may change
at any time. MIT licensed; the browser login is derived from
[taubenhorst/StellantisHAAddon](https://github.com/taubenhorst/StellantisHAAddon) (MIT).
