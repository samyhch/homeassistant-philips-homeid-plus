# Changelog

## 0.1.8 — 2026-11-29

- Correct the silence policy from 0.1.6: some Philips firmware only pushes on
  value changes, so even a quiet Observe registration is not proof of an
  unreachable appliance. After a quiet interval, test the existing client with
  a bounded CoAP sync exchange and renew Observe on the same client/socket.
  Preserve availability if that exchange succeeds; hard recovery is reserved
  for actual connection/probe errors. No appliance setting is written by a
  liveness check.
- Serialize the sync probe with control commands to protect the client's
  encryption counter, without adding command replays.
- Separate successful transport checks from fresh status packets. Cached or
  quiet values are marked assumed; only a real packet advances the successful
  status-update timestamp. Diagnostic attributes expose both timestamps and
  freshness. Cached entries start after the initial successful sync without
  requiring a change-only notification before loading their controls.
- Abort a manual duplicate-host setup before opening another observation, and
  preserve the normal already-configured result for duplicate device IDs.

This follows the quiet-device behavior measured in the original integration:
https://github.com/kongo09/philips-airpurifier-coap/pull/388 .

Back up HA, install this release and restart Home Assistant. Keep existing
entries. Model profiles, entity IDs and feeder commands are retained.

## 0.1.7 — 2026-11-29

- Fix an inherited transport unload callback which returned its removed
  diagnostic dictionary. Home Assistant treats a non-None result as an
  awaitable, leaving a reloaded entry in `failed_unload`. Cleanup now explicitly
  returns None and uses event-loop callback annotations.
- Exercise the actual Home Assistant config-entry unload-callback dispatcher
  in the isolated compatibility smoke test, as well as the callback return
  contract in unit tests. CoAP recovery and model support remain as in 0.1.6.

Restart Home Assistant after installation, including when an entry is already
in `failed_unload`. Keep existing entries and entity IDs.

## 0.1.6 — 2026-11-29

- Bootstrap local CoAP devices from the first fresh packet of their single
  observation instead of opening another status observation or trusting cached
  configuration data as proof of connectivity.
- Recover from ended, failed and stale observations with bounded connection and
  response waits, one owned recovery worker, and capped retry backoff. Finish
  the old observation before replacing its client context.
- Use the advertised CoAP Max-Age for the missing-update watchdog. Preserve
  availability during a requested reconnect until a real failure occurs;
  stale or failed updates still make entities unavailable.
- Show a connectivity Repair after five minutes of continuous runtime failure,
  or repeated setup failures lasting at least five minutes. Clear it on a fresh
  successful update. Brief recovery does not create a Repair.
- Make observer/listener cleanup safe on repeated removal and entry reload.
  Keep existing model support, entity IDs, cloud feeders and command semantics.

Back up HA before upgrading and restart Home Assistant after installation.
Do not delete or recreate device entries. To roll back, reinstall the previous
integration build and restart HA; restore the matching configuration backup only
if configuration or registry data also need recovery. No registry migration is
introduced by this release.

## 0.1.5

- View added, new and not-currently-listed devices from HomeID account Options.
  Add devices using the saved account session. No device is removed automatically.
- See connection health and the time of the last successful update in Home Assistant.
- Hide camera motion entities on PAW3320 without deleting existing registry records.
- Keep feeding commands and schedules unchanged. Supervised portion verification
  remains a separate step.

## 0.1.4 — 2026-10-30

Feeder telemetry and camera-bridge reliability maintenance. The broader
improvement roadmap remains open.

- Read feeder schedules and history from the current HomeID production service,
  accepting the current meal fields and translating backend device ownership
  without changing established Home Assistant entity identities.
- Discover account homes before generating fallback devices, keep each feeder
  with its actual home, and retain errors instead of inventing replacement
  devices when discovery is incomplete.
- Keep feeder entries, calendars and sessions loaded when only the saved refresh
  token rotates; real configuration and option changes still reload the entry.
- Allocate distinct camera-bridge ports across entries, enforce camera capability
  checks at stream/start entry points, and preserve retry backoff across failed
  child processes. Stop retry/monitor tasks and owned HTTP sessions on unload.
- Keep feeder setup available when an always-on camera bridge cannot start.
  Skip legacy settings resources only after a confirmed HTTP 400/404 for a
  synthetic Tuya-only device; authentication, network and server failures remain
  visible.

### Verification and limits

Runtime read checks on PAW3320/PAW5320 restored existing meal calendars and
dispensing history while retaining established entity IDs through restart and
refresh. Regression coverage exercises identity selection, production API
adapters, token-only updates and bridge lifecycle behavior.

No physical feeding command, schedule write or successful live video frame was
verified for this release. Existing portion-control behavior remains unchanged;
no automatic retries of feeding commands or firmware installation are enabled.
This is not certification of every model, firmware or remaining roadmap item.

Back up Home Assistant before updating. Do not delete and recreate entries for
a normal upgrade. To roll back, restore the previous integration version and
the matching pre-update HA backup if configuration or registry data also need
restoring.

## 0.1.3 — 2026-10-20

Maintenance and account-session improvements; this is not the completion of the
full improvement roadmap.

- Reuse saved HomeID sessions, serialize token rotation, keep Air+ sessions
  separate, and provide an optional account inventory manager with refresh and
  inventory interval options. Existing device entries and identities remain.
- Redact credentials/identifiers/URLs recursively in diagnostics, including
  failed setup; add transport health and actionable setup/connectivity Repairs.
- Translate common feeder and CoAP command errors into English/Bulgarian and
  reject invalid numeric values before issuing commands. Never retry feeding.
- Do not create camera-only entities for the camera-less PAW3320. Read feeder
  status even when optional definition metadata cannot be fetched.
- Correct CoAP offline availability, cancel observer/reconnect/timer tasks on
  unload, and retain the runtime if platform unload fails.
- Add optional disabled-by-default observed-feeding-event counts. These are not
  authoritative daily portion totals and do not infer `mealAmount` units.
- Add 83 regression tests, Python 3.13/3.14 CI, real HA 2026.10.2 fixture smoke,
  coverage reports, correctness lint/type baselines, translation/YAML checks,
  release archives, notification blueprints, dashboard example and device matrix.

### Explicitly excluded or unchanged

- The existing **Dispense portions now** command register is unchanged. The
  proposed PAW3320 N-portions remapping is withheld pending supervised testing;
  the physical feeder button is unaffected.
- No automatic account/subentry migration, editable meal calendar, general
  local/cloud failover or unattended emergency feeding.
- Unit coverage is approximately 6% of the full inherited code, not 95%.
  Compatibility smoke uses fixtures/mocked commands, not physical appliances.
- Firmware installation remains disabled; use the official app.

Back up HA before updating. Do not run a legacy CoAP integration against the same
appliance simultaneously. HACS default-catalog inclusion is not claimed.
