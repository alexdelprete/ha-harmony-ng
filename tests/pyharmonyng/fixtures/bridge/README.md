# Bridge fixtures

The example frames of harmony-ng `docs/API.md` section 12 (upstream main, the Home Assistant
bridge), copied as written there: `catalog.json` (12.2), `catalog_ack.json` (12.2, the answer),
`ha_command.ndjson` (12.4), `ha_command_result.ndjson` (12.4), `ws_ha_bridge.ndjson` (12.6).
The fake Hub of the bridge tests and the library tests both check these shapes, so a fake bridge
on the Hub side can be checked against the same messages.
