# Device state fixtures

Copied unchanged from harmony-ng `tests/fixtures/ha/` at commit
`5a7df8b2d19945e60ea941d1d9b3500f276cd692` (branch `feat/device-state-reports`, firmware PR 436),
which records them from a Hub with the device state module (`docs/API.md` section 13):
`device_state.json` (`GET /api/device-state`), `ws_device_state.ndjson` (the `device_state` event),
`snapshot.json` (the snapshot with its `device_state` key), `inventory.json` (devices with
`stateSource`), `status.json` (the capabilities `device_state` and `device_state_reports`) and
`device_state_report.json` (a report over REST and over the WebSocket, its answers and a `409`).
