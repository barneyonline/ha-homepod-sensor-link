# Changelog

All notable changes to this project will be documented in this file.

## Unreleased

### 🚧 Breaking changes

- Removed the bundled macOS keychain extractor. The wizard can still restore settings and convert existing dumps.

### ✨ New features

- HomePods with generic names can now pick up their AirPlay names across VLANs when a Bonjour relay publishes both services. The integration verifies the saved HomePod connection before accepting a relayed name.

### 🐛 Bug fixes

- HomePod alerts now appear only in Repairs. Connection losses lasting at least 15 minutes share one warning. Access failures identify the affected HomePod, and rejected recovery credentials still prompt reauthentication.

### 🔧 Improvements

- Home Assistant 2027.1 and later redact HomePod names when including Repairs placeholders in downloaded diagnostics.

### 🔄 Other changes

- None

## v1.6.0 - 2026-12-26

### 🚧 Breaking changes

- Temperature and humidity now require HomeKit event support. A lost subscription makes measurements unavailable until reconnection. There is no polling fallback (#68).

### ✨ New features

- HomePod Sensor Link subscribes to local temperature and humidity changes. Quiet sensors stay available while the subscription is healthy. **Sensor access** shows `event_connected` and `last_event`. Five-minute pairing checks continue independently (#68).
- HomePod device information now shows reported firmware and hardware revisions when available. The existing Sensor access entity reports `temperature_active` and `humidity_active` as attributes. Missing or expired activity readings appear as unknown and do not affect access status or pairing recovery (#66).
- The local irestore reducer now accepts `--validate` to check controller key pairs and accessory records before writing a reduced export for new devices. This optional check requires Python’s `cryptography` package. Home Assistant still verifies device access and administrator permissions (#63).

### 🐛 Bug fixes

- Startup and retry checks now save confirmed identity failures and mark readings unavailable even if a connection stalls or is cancelled during cleanup. Completed retry diagnostics are saved when the final retry window is missed (#67).

### 🔧 Improvements

- Missed sensor reads now update only the affected HomePods during retries and batch routine diagnostic writes. Safety blocks are saved immediately, even while another HomePod is still responding (#64).
- Failed reads now record the error location without opening source files on Home Assistant’s event loop (#64).
- Friendly-name discovery retries start at five minutes and gradually slow to once an hour when the unresolved devices and address hints stay the same. Changes to either reset the delay (#64).

### 🔄 Other changes

- Added offline coverage for HomeKit event delivery and isolated authentication checks (#68).

## v1.5.2 - 2026-12-18

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- With automatic recovery enabled, a regular poll can now clear “Sensor publication pending” during cooldown once both temperature and humidity reports are fresh. Pairing repairs still require separate verification (#57, #60).

### 🔧 Improvements

- None

### 🔄 Other changes

- Added a Swift package so CodeQL can build the macOS helper automatically (#61).

## v1.5.1 - 2026-12-13

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Retry unreachable active HomePods at 10, 30 and 60 seconds after the initial poll or a missed poll while readings are fresh. Skip missed retries and busy checks to avoid back-to-back attempts. If every HomePod is unreachable during preflight, Home Assistant retries setup. Read retries verify sensor publication without starting pairing repair or delaying the next five-minute poll. (#56)
- Allow up to 250 ms for a sensor’s first sample before reporting it unavailable. Sensors with readings publish immediately. (#56)

### 🔧 Improvements

- Include anonymous per-device read counts, timings, connection route and the most recent failure stage and exception type in downloaded diagnostics. Counters, the last successful read duration and the last failure survive reloads. Startup timings include unsuccessful setup attempts through the first verified report. (#56)
- Recover accessory-only irestore exports by using `--controller-from` with a second authorised export from the same Apple Home. The local reducer also flags deleted controller labels and empty records when it cannot find a controller. (#57, #58)

### 🔄 Other changes

- None

## v1.5.0 - 2026-12-12

### 🚧 Breaking changes

- HomePod Sensor Link now requires Home Assistant 2026.12.0 or newer. Upgrade Home Assistant before updating the integration.

### ✨ New features

- None

### 🐛 Bug fixes

- Keep paused and unfinished HomePods from starting pairing changes during reauthentication or automatic recovery. Resume and automatic recovery now share the same hourly and daily limits.
- Preserve working sensors when administrator verification fails, select the pinned administrator regardless of export order, and report failed recovery changes accurately.
- Finish interrupted device removals without blocking other HomePods on restart. Allow reachable devices to complete setup when an existing HomePod is offline.
- Keep recovery settings consistent after a failed save. Explain when an outstanding pairing check must finish before disabling recovery.
- Mark stale readings unavailable even when polling stalls, and recognise only standard HomeKit temperature and humidity characteristics.
- Prompt for reauthentication on administrator permission denial, update diagnostics after manual checks, clear obsolete alerts and exclude expired attempts from the daily count. (#53)
- Release completed discovery requests when a HomePod remains offline.

### 🔧 Improvements

- Save verified HomePod name updates together to reduce storage writes during discovery. (#52)

### 🔄 Other changes

- Consolidate discovery, pairing and recovery journal checks and update validation for Home Assistant 2026.12.0. (#54)

## v1.4.5 - 2026-12-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Finish startup after the first authenticated HomePod reading. The remaining HomePods are checked in the background, and Home Assistant retries setup when all HomePods are unreachable. (#50)

### 🔄 Other changes

- Set the integration manifest and project version to `1.4.5`.

## v1.4.4 - 2026-12-06

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Start the first sensor check immediately after adding a HomePod to an existing integration, removing the wait for the five-minute poll. (#48)
- Retry AirPlay name discovery every five minutes in the background for HomePods with a generic `HomePodSensor` name. (#48)

### 🔄 Other changes

- Set the integration manifest and project version to `1.4.4`.

## v1.4.3 - 2026-12-05

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Batch activation checkpoints for HomePods that finish setup at different times, reducing protected storage writes while publishing each device’s sensors as soon as its readings arrive. (#46)
- Skip discovery when every HomePod in a credential export already matches the configured inventory. (#46)

### 🔄 Other changes

- Simplify the README and make the installation and setup links easier to find. (#45)
- Set the integration manifest and project version to `1.4.3`.

## v1.4.2 - 2026-12-02

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Try the next controller in an import when a HomePod denies the current controller permission to list pairings. (#42)

### 🔧 Improvements

- None

### 🔄 Other changes

- Set the integration manifest and project version to `1.4.2`.

## v1.4.1 - 2026-11-29

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Import usable HomeKit pairing credentials from irestore exports that also contain unsupported records. (#40)
- Add selected HomePods whose identity and administrator credentials pass verification, even when other devices in the same import cannot be verified. (#40)
- Skip HomePods that are already managed when their saved identity matches, and keep Search again available for unresolved devices. (#40)

### 🔧 Improvements

- None

### 🔄 Other changes

- Set the integration manifest and project version to `1.4.1`.

## v1.4.0 - 2026-11-28

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Import HomeKit controller keys and accessory identity keys stored as hexadecimal text in irestore exports. The local export reducer also recognises these records. (#36)
- Discard stale credential and device setup results when a flow changes or the integration unloads, while preserving completed pairing work. (#38)

### 🔧 Improvements

- Keep Home Assistant responsive while large credential exports are parsed and validated. (#38)
- Reduce protected storage writes when several HomePods activate together, while retaining each device's verified and active checkpoints. (#38)

### 🔄 Other changes

- Validate against Home Assistant 2026.12.0b2 alongside the existing 2026.11.0 minimum. (#37)
- Set the integration manifest and project version to `1.4.0`.

## v1.3.1 - 2026-11-27

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Accept irestore keychain exports up to 6 MiB and provide a local tool to reduce larger exports to HomeKit pairing records before import.

### 🔧 Improvements

- None

### 🔄 Other changes

- Set the integration manifest and project version to `1.3.1`.

## v1.3.0 - 2026-11-27

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Import irestore exports with empty records or Bluetooth identifier metadata alongside HomeKit keys, and skip Bluetooth identifier metadata in selected CSV exports.
- Explain credential import failures caused by oversized exports, CSV placeholders, invalid irestore pairing records or missing controller identities and accessory records.

### 🔧 Improvements

- None

### 🔄 Other changes

- Add GitHub issue forms for documentation feedback and support questions, and apply labels based on the issue type and selected area.
- Set the integration manifest and project version to `1.3.0`.

## v1.2.1 - 2026-11-22

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Report measurements from reachable HomePods while other HomePods are still connecting at startup.
- Reduce repeated sensor reads and credential copying when paired HomePods finish setup.

### 🔄 Other changes

- Update the installation guide for the default Home Assistant Marketplace listing.
- Set the integration manifest and project version to `1.2.1`.

## v1.2.0 - 2026-11-14

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Keep active HomePod sensor reads running while another HomePod is still being set up.
- Avoid rewriting unchanged onboarding failures after a fresh authentication check, and reuse the accessory lookup across device selections.
- Successful automatic recovery silently clears any outstanding recovery alert. Failed recovery still raises an alert.

### 🔄 Other changes

- Set the integration manifest and project version to `1.2.0`.

## v1.1.1 - 2026-11-13

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Keep credential updates and native-device transitions tied to the selected HomePod record. Ignore duplicate setup records for configured devices and prevent an in-progress credential update from recreating a removed device.

### 🔧 Improvements

- Reduce monitoring overhead by updating heartbeat progress one HomePod at a time and checking for stalled devices across the inventory once per poll, alongside the independent watchdog timer.
- Copy only the matching credential record during provisioning, and avoid rewriting the setup journal when repeated checks find the same HomePod still unreachable.

### 🔄 Other changes

- Set the integration manifest and project version to `1.1.1`.

## v1.1.0 - 2026-11-11

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Start sensor monitoring before refreshing HomePod names in the background. Reuse a matching authenticated startup reading once if it is less than 30 seconds old. Later polls authenticate and read the sensors afresh.
- Try each HomePod's last known address first. If the address is unreachable or belongs to another accessory, try rediscovery and verify the HomePod's pinned identity before using a newly discovered address.
- Reduce polling overhead by avoiding copies of the credential inventory when saving monitoring state. Continue to write state durably.

### 🔄 Other changes

- Clarify the README's setup and recovery guidance for dedicated HomePod connections and devices transitioned from native HomeKit adoption.
- Set the integration manifest and project version to `1.1.0`.

## v1.0.1 - 2026-11-10

### 🚧 Breaking changes

- Remove adoption, credential access, authentication, pairing recovery and reloads for native Home Assistant `homekit_controller` entries. Every sensor connection now uses an integration-owned regular User controller. Upgrade configuration entries to version 3: existing dedicated connections retain their identities, entities and safety counters; previously adopted devices pause until an administrator explicitly confirms separate connections and imports an independently obtained export. Their native entries, pairings and history remain untouched. New temperature/humidity entities are created only after confirmation; automatic recovery starts disabled for these transitions.
- Replace native reload diagnostics with owned sensor publication diagnostics. Declare the aiohomekit dependency directly instead of loading `homekit_controller`.

### ✨ New features

- None

### 🐛 Bug fixes

- None

### 🔧 Improvements

- None

### 🔄 Other changes

- Set the integration manifest and project version to `1.0.1`.

## v1.0.0 - 2026-11-09

### 🚧 Breaking changes

- None

### ✨ New features

- Import irestore v0.4.0 `keychain.json` directly through the existing credential form on macOS or Windows. Decode typed text/Base64 HAP attributes, preserve complete controller/accessory keys and identifiers, and discard deleted records and unrelated credentials. Allow bounded 2 MiB irestore dumps while retaining existing normalized limits, validation and device selection. Verified with synthetic fixtures only; real backups and HomePods remain untested.

### 🐛 Bug fixes

- Preserve task cancellation when aiohomekit suppresses it during connector shutdown, after closing the HAP transport.
- Keep device removal retryable when protected credential deletion fails or is interrupted; remove credentials before discarding live device state.
- Durably save the macOS wizard's original-settings snapshot and phase changes before continuing. Reject FIFO inputs without blocking and files that grow beyond the private-read size limit.

### 🔧 Improvements

- Remove unused setup bookkeeping and its redundant full-inventory copies. Delete credentials and recovery history in one atomic commit when removing a device, avoiding a second unchanged journal write.
- Resolve HAP and AirPlay browser inventories with at most 32 concurrent workers per browser, retaining all results and draining workers on cancellation or failure.

### 🔄 Other changes

- Set the integration manifest and project version to `1.0.0`.
- Mark the project active and add theme-aware sensor and device-management screenshots to the README.
- Add repository agent guidance and simplify the README setup instructions.

## v0.2.0 - 2026-11-08

### 🚧 Breaking changes

- None

### ✨ New features

- Add a guided macOS Terminal wizard and bundled Swift helper for user-authorised HomeKit extraction, with private progress across reboots, saved restoration instructions, and automatic JSON generation after security settings are restored. Select records by menu number without copying keys; remove the temporary key dump after verifying the saved JSON, and advise deleting or securely storing the JSON after HA setup succeeds. The helper compiles against Apple frameworks without the unavailable CodeSignKit/FoundationKit/LoggerKit packages. Signing/export require confirmation; security changes and restarts remain manual. Hardware verification is still outstanding.
- Build heartbeat monitoring into the integration and remove the optional automation blueprint from the repository and installation package. An independent five-minute timer alerts through Repairs and a persistent notification after 15 minutes without a completed device check, clears alerts when checks resume and respects startup grace, pauses and removal. Existing imported blueprint automations can be deleted manually.
- Choose a HomePod before opening its native action menu, with descriptions, a recovery action matching its current setting and a review step before changes. Require explicit confirmation before deleting local credentials and recovery history.
- Use a HomePod's AirPlay name during discovery and refresh existing device names when the integration loads. Require a unique match to freshly discovered sensor addresses; keep the current name when discovery fails or matching is ambiguous, and preserve Home Assistant device and entity name overrides.

### 🐛 Bug fixes

- Allow a corrected pairing export after an empty or failed search without restarting setup; searching again keeps the existing import.
- Confirm proposed names with fresh HAP and AirPlay DNS replies before saving them, preventing stale zeroconf cache addresses from assigning another HomePod's name after an address reassignment.

### 🔧 Improvements

- Clarify the confirmation shown after adding HomePods to an existing setup.
- Replace the empty HomePod selector with a clear message, local discovery guidance and options to search again or import a pairing export. Show a separate message when discovery fails.
- Simplify the credential-import instructions by removing the warning about posting credentials in issues or chat.

### 🔄 Other changes

- Bump the integration manifest and project version to `0.2.0`.
- Apply the five-category changelog layout to all releases.

## v0.1.3 - 2026-11-08

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Receive directed HAP discovery replies on temporary unicast UDP ports when the shared mDNS return path misses devices. Bound the requests, close sockets after success, failure or cancellation, and parse fresh service records without changing Home Assistant’s shared cache.
- Reuse the existing verification task when credential submissions overlap, preventing duplicate device records and replacement of credentials during setup.

### 🔧 Improvements

- Replace the custom credential-import page with standard Home Assistant setup forms for pasting CSV/JSON exports or entering controller credentials, including a masked private-key field. Raw exports stay in memory; setup, reconfiguration and reauthentication no longer require a separate tab.
- Give the discovery card a readable “HomePod sensors” title and explain temperature, humidity and optional automatic recovery during setup.

### 🔄 Other changes

- None

## v0.1.2 - 2026-11-08

### 🚧 Breaking changes

- None

### ✨ New features

- Add a pairing-import option to Reconfigure and review newly discovered devices before pairing. Keep staged credentials tied to the importing administrator and preserve reauthentication selections.

### 🐛 Bug fixes

- Find HomePods missed by multicast browsing using bounded, directed HAP DNS-SD queries to literal address hints in an imported pairing dictionary. Exported ports remain unused; authentication still verifies pinned identities.

### 🔧 Improvements

- None

### 🔄 Other changes

- None

## v0.1.1 - 2026-11-08

### 🚧 Breaking changes

- None

### ✨ New features

- None

### 🐛 Bug fixes

- Import aiohomekit pairing dictionaries keyed by accessory ID, validating their controller and accessory identities while ignoring historical network endpoints.
- Actively browse for HomePod sensor services before listing setup candidates, allowing delayed mDNS responses and isolating stale or invalid services.

### 🔧 Improvements

- Select all discovered or resumable HomePods by default during setup and reconfiguration. Preserve the available submitted selection when correcting a validation error.

### 🔄 Other changes

- None

## v0.1.0 - 2026-11-08

First experimental release of **HomePod Sensor Link** for **Home Assistant 2026.11.0 or newer**.

### 🚧 Breaking changes

- None

### ✨ New features

- Discover and select HomePods, import authorised HomeKit controller credentials, and provision a dedicated User controller for new temperature/humidity sensors.
- Adopt existing native HomeKit sensors while preserving their entity IDs, history and Apple Home pairings.
- Monitor fresh sensor readings and authentication every five minutes, with diagnostics, administrator-access audits and actionable Repairs issues.
- Enable optional pairing recovery by default per device, with pinned identities, add-only pairing preservation, startup grace, persisted repair limits and pending reload retries.
- Resume partial setup, retry or cancel onboarding, reauthenticate without resetting recovery history, and automatically delete owned credentials and local history on removal.

### 🐛 Bug fixes

- None

### 🔧 Improvements

- Protect imported credentials with owner-bound upload grants, serialized uploads, private atomic storage, cancellation-safe cleanup and sanitised diagnostics.
- Reduce duplicate journal writes, per-sample entity updates and unrelated credential copies; clean up notifications/listeners when devices are removed or re-added.

### 🔄 Other changes

- Include light/dark branding, Marketplace installation links, Wiki guides, an optional heartbeat automation blueprint and deterministic installation packages.
- Validate with 216 offline tests, exact 100% Python statement/branch and credential-panel JavaScript coverage, strict typing, hassfest, security/performance reviews and hosted CI.

Controller-key extraction and real-device setup/recovery still require verification. See the [known limitations](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Known-Limitations) and [credential prerequisites](https://github.com/barneyonline/ha-homepod-sensor-link/wiki/Credential-Extraction) before installing. This release does not include a legacy migration or claim an official Home Assistant quality tier or HACS listing.
