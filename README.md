<img src="custom_components/findhub_presence/brand/icon.png" alt="" width="96" align="right">

# Find Hub BLE Presence

A local Home Assistant integration that detects Google Find Hub Network (FMDN)
trackers through BLE advertisements. It uses the EID resolver supplied by
GoogleFindMy-HA; it does not use Bermuda, trilateration, cloud location polling,
or Bluetooth MAC addresses as identity.

## Requirements

- Home Assistant 2024.11 or newer.
- Home Assistant Bluetooth integration and at least one working BLE scanner/proxy.
- GoogleFindMy-HA 1.7.0-3 or newer, configured and loaded.
- Trackers enrolled in Find Hub and advertising FMDN frames.

## Install

### HACS (recommended)

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=fedus&repository=hass_findhub_presence&category=integration)

Or manually in HACS:

1. HACS → ⋮ (top right) → **Custom repositories**.
2. Repository `https://github.com/fedus/hass_findhub_presence`, type **Integration** → **Add**.
3. Search for **Find Hub BLE Presence**, open it and click **Download**.
4. Restart Home Assistant.

### Manual

Copy `custom_components/findhub_presence` from this repository into `config/custom_components/` (so you end up with `config/custom_components/findhub_presence/manifest.json`) and restart Home Assistant.

## Configure

1. Add **Find Hub BLE Presence** under Settings → Devices & services → Add integration.
2. Select one or more GoogleFindMy `device_tracker` entities. The integration reads each entity's `google_device_id` attribute and stores that canonical ID for matching.
3. Set the default timeout for newly selected trackers (90 seconds by default).

The integration creates one `binary_sensor` per selected tracker. `on` means
recently heard locally (home); `off` means no matching BLE advertisement was
heard within that tracker's timeout. The entity is grouped under a device named
after the selected GoogleFindMy tracker.

Use the integration's **Configure** action to add or remove trackers. The timeout in the options form is applied to all selected trackers. Entities and devices of removed trackers are deleted.

If GoogleFindMy-HA or its EID resolver is not ready yet when this integration starts, setup is retried automatically. A reload of GoogleFindMy-HA is picked up without reloading this integration.

## Architecture

There is one config entry, one shared passive Bluetooth callback, one resolver
pipeline, and one coordinator. Each resolved EID is matched against the configured
canonical Google device IDs once. Presence timestamps and sensors are maintained
independently per tracker.

Home Assistant's normal Bluetooth callback fires only when an advertisement's data
changes, and its discovery cache keeps only the copy from the one scanner that
currently "owns" an address. An FMDN frame stays identical for a whole EID rotation
(about 17 minutes), so on those two paths alone a tracker is only seen when the owning
scanner's cache entry is refreshed. Once a tracker has been resolved, its current BLE
address is therefore also watched packet by packet
(`bluetooth.async_register_advertisement_callback`, used when your Home Assistant
provides it; `packet_watch_supported` shows whether it does). That callback fires for
every packet from every scanner, including copies Home Assistant discards. Packets
identical to the last resolved frame are matched without calling the resolver again.
Watches are dropped after 5 minutes of silence, which covers address rotation.

The integration also checks Home Assistant's Bluetooth discovery cache at startup
and every 10 seconds, as a fallback.
Cached advertisements retain their original observation timestamps: replaying an
old cached frame cannot refresh `last_seen` or extend the presence timeout. Duplicate
observations are suppressed. The listener only receives advertisements carrying FEAA
service data and is passive because FMDN EIDs are carried in the advertisement
itself; scan responses are not needed.

State is written on every HOME/AWAY transition and, while a tracker stays HOME, at
most every 5 minutes to refresh its attributes. Diagnostic attributes are excluded
from the recorder.

## Diagnostics

Each presence sensor shows its own values: `last_seen`, `last_rssi`,
`last_scanner` (the proxy that delivered the latest sighting), `last_source`
(`live`, `packet` or `HA cache`), `target_match_count` and `watched_addresses`.

Counters shared by all trackers are on a separate diagnostic sensor,
**Resolved FMDN frames**, on the *Find Hub BLE Presence* device. Its state is
the number of FMDN frames resolved to any device; its attributes include
`advertisements`, `feaa_service_data_blocks`, `valid_fmdn_frames`,
`resolver_no_match`, `resolver_matches`, `resolver_errors`, `resolver_unavailable`,
`cache_recovery_entries`, `cache_recovery_matches`,
`duplicate_advertisements_skipped`, `stale_cache_entries_skipped`,
`packet_callbacks`, `packet_matches`, `address_watches` and
`packet_watch_supported`.

All of these refresh on every HOME/AWAY change and at least every 5 minutes, so
they can lag the latest advertisement. They are excluded from the recorder.
No raw EIDs or Bluetooth addresses are exposed or logged.

For debug logs, merge this into the existing `logger:` section in
`configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.findhub_presence: debug
```

## FMDN parsing

FMDN advertisements use service UUID FEAA. Home Assistant exposes service data
after removing the AD header and UUID: byte 0 is frame type (`0x40`/`0x41`),
followed by the EID and optional hashed-flags byte. The whole block, frame byte
included, is passed to GoogleFindMy-HA's `resolve_eid()` so the resolver can
locate the EID and flags byte exactly. When the resolver supports it, the
advertisement's observation time is passed as `observed_at`.

## Migration

Existing v0.5.x single-tracker entries are migrated automatically when their
GoogleFindMy entity can be found by matching its `google_device_id` attribute.
If you had several v0.5.x entries, the first becomes the single entry and the
others are merged into it (their entities are moved over, keeping their entity IDs)
and then removed. A timeout set in the v0.5.x options is kept.
If the entity is missing, migration stops with an error; remove and re-add the
integration and select the tracker entity. Existing entity unique IDs are
preserved during migration where possible.

## Limitations

- This is an experimental custom integration, not yet validated against every
  Home Assistant release or every GoogleFindMy-HA version.
- BLE silence is not proof that a tracker has physically left; range, shielding,
  advertising intervals, and proxy availability affect detection.
- The resolver API is coupled to GoogleFindMy-HA internals and may need updates
  if that integration changes.


### v0.6.2
- Do not restore previous presence timestamps across reloads or Home Assistant restarts. Trackers start away and become home only after a fresh, successfully resolved BLE advertisement.

### v0.6.3
- Use passive BLE scanning for FMDN advertisements (scan responses are unnecessary).
- Recover missed callback deliveries by replaying recent observations from Home Assistant's Bluetooth discovery cache at startup and every 30 seconds.
- Preserve the original HA observation timestamp when processing cached advertisements, so cache replay cannot make an old tracker sighting appear fresh or extend HOME state.
- Deduplicate live and cached observations and expose recovery counters.

### v0.6.4
- Fix clock-domain bug introduced in v0.6.3: Home Assistant's Bluetooth observation time is a monotonic timestamp, but it was compared with Unix wall-clock time. This caused instant false AWAY transitions (with absurd "last matched ~1.79 billion seconds ago" ages) and made cache recovery skip every cached entry as stale.
- All presence timestamps, timeouts, cache-freshness checks and advertisement de-duplication now use `time.monotonic()` consistently. The `last_seen` attribute is converted to a wall-clock ISO timestamp for display only.

### v0.6.5
- Changing the timeout in Configure now applies to all trackers (previously existing trackers silently kept their old value).
- Stop polling and stop rewriting entity state every 5 s; state is written only on real HOME/AWAY transitions and new matches. This removes constant recorder churn.
- Do not write state for entities that are not yet added to Home Assistant (could raise inside the BLE callback at startup/reload).
- Declare the `bluetooth` dependency in the manifest.

### v0.6.6
- Pass the full FEAA service data (frame byte included) to the resolver. Stripping the frame byte made the resolver guess the EID position; EIDs starting with 0x40/0x41 (about 1 rotation window in 128) were sliced wrongly and never matched, causing false AWAY states.
- Pass the advertisement's monotonic observation time to `resolve_eid(observed_at=...)` when the resolver supports it.
- Actually reduce recorder load: state is written on HOME/AWAY transitions and at most every 5 minutes while HOME (v0.6.5 still wrote on every advertisement). Diagnostic attributes are excluded from the recorder; `last_seen_age_seconds` was removed (it was always stale).
- Retry setup (`ConfigEntryNotReady`) when GoogleFindMy-HA or its resolver is not ready yet, and look up the resolver on every use so a GoogleFindMy-HA reload is picked up.
- Only receive advertisements carrying FEAA service data (much less work on the event loop).
- Presence state is a single flag driving both the entity and the HOME/AWAY logs; a late cached sighting can no longer cause a spurious second AWAY.
- Remove entities and devices of trackers removed in Configure.
- Migration: merge several v0.5.x entries into one instead of creating duplicate unique IDs; keep a timeout set in v0.5.x options.
- Options form text now says the timeout applies to all trackers; declare `single_config_entry`; minimum Home Assistant 2024.11 documented.

### v0.6.7
- Fix flapping HOME/AWAY with trackers in steady range. An unchanged FMDN frame never re-fires Home Assistant's normal Bluetooth callback, so presence was in practice kept alive only by the 30 s cache check, which only sees the copy from the scanner that currently owns the address. When that scanner missed the tag for 90 s, the tracker went AWAY even if other proxies heard it. Resolved addresses are now watched packet by packet from every scanner (when Home Assistant provides `async_register_advertisement_callback`).
- Cache fallback interval lowered from 30 s to 10 s.
- New diagnostics: `last_scanner`, `last_source`, packet counters. The HOME/AWAY log lines now name the scanner, the source and how long the tracker had been silent.

### v0.6.8
- Integration icon, shipped in the integration's `brand` folder.
- Counters shared by all trackers move to a separate diagnostic sensor (*Resolved FMDN frames*); presence sensors only show per-tracker values.
- Presence sensors refresh their attributes at least every 5 minutes, AWAY ones included (previously an AWAY sensor's attributes stayed frozen at the last state change).

## Releasing

Releases are created by the `Release` workflow. Bump `version` in
`custom_components/findhub_presence/manifest.json`, add a `### v<version>`
section to the changelog above, and push to `main`. The workflow creates the tag
and the GitHub release with that section as its notes, once per version.

## License

MIT, see [LICENSE](LICENSE).
