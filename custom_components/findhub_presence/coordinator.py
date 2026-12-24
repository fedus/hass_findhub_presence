"""Shared BLE listener and per-tracker presence state."""
from __future__ import annotations

import inspect
import logging
import time
from datetime import datetime, timedelta, timezone

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothCallbackMatcher,
    BluetoothScanningMode,
)
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval

from .const import FMDN_SERVICE_UUID, GOOGLEFINDMY_DOMAIN
from .fmdn import is_feaa_uuid, normalize_service_uuid, parse_fmdn_service_data

_LOGGER = logging.getLogger(__name__)
_DIAGNOSTIC_LOG_INTERVAL = 60
_CACHE_RECOVERY_INTERVAL = 10
_EXPIRY_CHECK_INTERVAL = 5
_SEEN_ADVERTISEMENT_TTL = 600
_SEEN_ADVERTISEMENT_MAX = 2000
# While a tracker stays HOME, its attributes (last_seen, RSSI, counters) are
# refreshed at most this often. HOME/AWAY transitions are always written
# immediately. Every write is a recorder row, so this bounds recorder load to
# one row per tracker per interval instead of one per advertisement.
_ATTRIBUTE_REFRESH_INTERVAL = 300
# Addresses of resolved trackers are watched packet by packet (see
# _watch_address). FMDN trackers rotate their address with the EID (about
# every 17 minutes), so a watch is dropped once its address has been silent
# this long, and each tracker keeps at most a few.
_ADDRESS_WATCH_TTL = 300
_ADDRESS_WATCHES_PER_TRACKER = 4
# Scanners that delivered a tracker within this window are that tracker's
# "known scanners". If all of them are disconnected from Home Assistant, the
# tracker is reported unavailable instead of AWAY: silence from a scanner that
# is offline says nothing about where the tracker is.
_SOURCE_MEMORY = 1800

_COUNTER_KEYS = (
    "advertisements",
    "service_data_blocks",
    "feaa_service_data_blocks",
    "valid_fmdn_frames",
    "invalid_or_unrecognised_frames",
    "resolver_no_match",
    "resolver_matches",
    "resolver_errors",
    "resolver_unavailable",
    "cache_recovery_entries",
    "cache_recovery_matches",
    "duplicate_advertisements_skipped",
    "stale_cache_entries_skipped",
    "packet_callbacks",
    "packet_matches",
    "address_watches",
)
DIAGNOSTIC_KEYS = frozenset(_COUNTER_KEYS) | {
    "last_event",
    "last_frame_type",
    "last_payload_length",
    "packet_watch_supported",
    "connected_scanners",
}


def _advertisement_timestamp(service_info) -> float:
    """Return the observation time on the monotonic clock.

    Home Assistant's BluetoothServiceInfoBleak.time is a monotonic timestamp
    (time.monotonic() domain), NOT Unix time. Every timestamp in this module
    is kept in the monotonic domain so that ages can be computed safely.
    """
    observed = getattr(service_info, "time", None)
    if isinstance(observed, datetime):
        # Defensive: convert a wall-clock datetime to the monotonic domain.
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        return time.monotonic() - (time.time() - observed.timestamp())
    if isinstance(observed, (int, float)):
        return float(observed)
    return time.monotonic()


def monotonic_to_wall(monotonic_ts: float) -> float:
    """Convert a monotonic timestamp to Unix time (for display only)."""
    return time.time() - (time.monotonic() - monotonic_ts)


def _accepts_observed_at(resolver) -> bool:
    try:
        params = inspect.signature(resolver.resolve_eid).parameters
    except (TypeError, ValueError, AttributeError):
        return False
    return "observed_at" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


class FindHubPresence:
    """Resolve each FMDN advertisement once and update matching trackers."""

    def __init__(self, hass, entry, resolver_key, trackers, default_timeout):
        self.hass, self.entry = hass, entry
        # The resolver is looked up in GoogleFindMy-HA's hass.data bucket on
        # every use, so a reload of GoogleFindMy-HA (which replaces the
        # resolver object) is picked up without reloading this integration.
        self._resolver_key = resolver_key
        self._resolver_ref = None
        self._resolver_observed_at = False
        self.trackers = {}
        for item in trackers:
            record = dict(item)
            record.setdefault("timeout", default_timeout)
            record["last_seen"] = None
            record["entities"] = []
            record["counts"] = {"target_matches": 0}
            record["last_rssi"] = None
            record["last_scanner"] = None
            record["last_source_kind"] = None
            record["last_match_log"] = 0.0
            record["last_write"] = 0.0
            # source -> monotonic time this scanner last delivered the tracker
            record["sources"] = {}
            record["available"] = True
            # False until a fresh, resolved advertisement is seen. The
            # entity's is_on reads this flag, so the published state and the
            # HOME/AWAY log lines can never disagree.
            record["presence_state"] = False
            self.trackers[record["google_device_id"]] = record
        self.default_timeout = default_timeout
        self._unsub_ble = None
        self._unsub_timer = None
        self._unsub_recovery = None
        self._counts = dict.fromkeys(_COUNTER_KEYS, 0)
        self._last_event = "waiting_for_advertisement"
        self._last_frame_type = None
        self._last_payload_length = None
        self._last_diagnostic_log = time.monotonic()
        # HA can expose the most recently discovered advertisement even when
        # a callback was missed. Remember observations so replaying that cache
        # does not make an old advertisement look newly received.
        self._seen_advertisements: dict[tuple, float] = {}
        # address -> {"canonical_id", "payload", "last", "unsub"}
        self._address_watches: dict[str, dict] = {}
        self._register_address_callback = getattr(
            bluetooth, "async_register_advertisement_callback", None
        )
        self._scanner_by_source = getattr(bluetooth, "async_scanner_by_source", None)
        # source -> monotonic time from which the scanner has been connected
        self._scanner_alive_since: dict[str, float] = {}
        self._diagnostic_entities = []
        self._last_diagnostic_write = 0.0

    # ------------------------------------------------------------------ setup

    def add_entity(self, entity):
        self.trackers[entity.google_device_id]["entities"].append(entity)

    def add_diagnostic_entity(self, entity):
        self._diagnostic_entities.append(entity)

    def tracker_available(self, tracker) -> bool:
        return tracker["available"]

    def start(self):
        """Register a passive listener and start cache-recovery/expiry timers."""
        _LOGGER.debug(
            "Starting shared passive BLE listener for %d Find Hub trackers",
            len(self.trackers),
        )
        # Only advertisements carrying FEAA service data reach the callback.
        # connectable=False means "connectable and non-connectable alike";
        # FMDN trackers usually advertise non-connectable frames.
        self._unsub_ble = bluetooth.async_register_callback(
            self.hass,
            self._handle_advertisement,
            BluetoothCallbackMatcher(
                service_data_uuid=FMDN_SERVICE_UUID, connectable=False
            ),
            BluetoothScanningMode.PASSIVE,
        )
        self._unsub_timer = async_track_time_interval(
            self.hass, self._refresh, timedelta(seconds=_EXPIRY_CHECK_INTERVAL)
        )
        self._unsub_recovery = async_track_time_interval(
            self.hass, self._recover_from_cache,
            timedelta(seconds=_CACHE_RECOVERY_INTERVAL),
        )
        # Catch up on recent observations at startup too. The timestamp in
        # HA's cache is retained, so this cannot extend a tracker's timeout.
        self._recover_from_cache()

    def stop(self):
        for attr in ("_unsub_ble", "_unsub_timer", "_unsub_recovery"):
            unsub = getattr(self, attr)
            if unsub:
                unsub()
                setattr(self, attr, None)
        for watch in self._address_watches.values():
            watch["unsub"]()
        self._address_watches.clear()
        self._counts["address_watches"] = 0

    # --------------------------------------------------------------- helpers

    def tracker(self, google_device_id):
        return self.trackers[google_device_id]

    @property
    def diagnostics(self):
        return {
            **self._counts,
            "last_event": self._last_event,
            "last_frame_type": self._last_frame_type,
            "last_payload_length": self._last_payload_length,
            "packet_watch_supported": self._register_address_callback is not None,
            "connected_scanners": len(self._scanner_alive_since),
        }

    def _resolver(self):
        bucket = self.hass.data.get(GOOGLEFINDMY_DOMAIN)
        resolver = bucket.get(self._resolver_key) if isinstance(bucket, dict) else None
        if resolver is not None and resolver is not self._resolver_ref:
            self._resolver_ref = resolver
            self._resolver_observed_at = _accepts_observed_at(resolver)
        return resolver

    def _resolve(self, resolver, payload, address, observed_at):
        if self._resolver_observed_at:
            return resolver.resolve_eid(
                payload, ble_address=address, observed_at=observed_at
            )
        return resolver.resolve_eid(payload, ble_address=address)

    def _write_tracker(self, tracker, current):
        """Write state only for entities already added to Home Assistant."""
        tracker["last_write"] = current
        for entity in tracker["entities"]:
            if getattr(entity, "hass", None) is not None:
                entity.async_write_ha_state()

    def _write_diagnostics(self, current):
        self._last_diagnostic_write = current
        for entity in self._diagnostic_entities:
            if getattr(entity, "hass", None) is not None:
                entity.async_write_ha_state()

    def _scanner_connected(self, source) -> bool:
        """Return True while the scanner for `source` is registered and scanning."""
        if self._scanner_by_source is None:
            return True  # cannot tell: never report trackers unavailable
        try:
            scanner = self._scanner_by_source(self.hass, source)
        except Exception:  # pragma: no cover - defensive
            return True
        return scanner is not None and getattr(scanner, "scanning", True) is not False

    def _update_scanner_liveness(self, current):
        known = set()
        for tracker in self.trackers.values():
            for source in [s for s, t in tracker["sources"].items() if current - t > _SOURCE_MEMORY]:
                del tracker["sources"][source]
            known.update(tracker["sources"])
        for source in list(self._scanner_alive_since):
            if source not in known:
                del self._scanner_alive_since[source]
        for source in known:
            if self._scanner_connected(source):
                self._scanner_alive_since.setdefault(source, current)
            else:
                self._scanner_alive_since.pop(source, None)

    def _compute_available(self, tracker, current) -> bool:
        """A tracker is judged only while one of its known scanners has been
        connected for at least the tracker's timeout."""
        if tracker["presence_state"] or not tracker["sources"]:
            return True
        timeout = tracker["timeout"]
        return any(
            (since := self._scanner_alive_since.get(source)) is not None
            and current - since >= timeout
            for source in tracker["sources"]
        )

    def _maximum_timeout(self):
        return max((tracker["timeout"] for tracker in self.trackers.values()), default=0)

    @staticmethod
    def _advertisement_key(service_info, service_uuid, service_data, observed_at):
        # Include the original observation time so a later advertisement from
        # the same rotating/randomized BLE address is not mistaken for a repeat.
        return (
            str(getattr(service_info, "address", "")),
            round(observed_at, 3),
            normalize_service_uuid(service_uuid),
            bytes(service_data),
        )

    # ------------------------------------------------------------ callbacks

    @callback
    def _handle_advertisement(self, service_info, change):
        self._process_advertisement(service_info, from_cache=False)

    @callback
    def _recover_from_cache(self, now=None):
        """Reprocess recent HA-cached advertisements to recover callback gaps."""
        try:
            discovered = bluetooth.async_discovered_service_info(
                self.hass, connectable=False
            )
        except Exception:
            _LOGGER.exception("Unable to read Home Assistant Bluetooth discovery cache")
            self._last_event = "bluetooth_cache_recovery_error"
            return

        current = time.monotonic()
        max_timeout = self._maximum_timeout()
        for service_info in discovered:
            service_data = getattr(service_info, "service_data", None) or {}
            if not any(is_feaa_uuid(uuid) for uuid in service_data):
                continue
            self._counts["cache_recovery_entries"] += 1
            observed_at = _advertisement_timestamp(service_info)
            # Only cache entries still capable of affecting presence are useful.
            # Crucially, use their original observation time, never recovery time.
            if observed_at > current + 5 or current - observed_at > max_timeout:
                self._counts["stale_cache_entries_skipped"] += 1
                continue
            if self._process_advertisement(service_info, from_cache=True):
                self._counts["cache_recovery_matches"] += 1

    @callback
    def _process_advertisement(self, service_info, from_cache: bool) -> bool:
        """Process one advertisement; return True if a configured tracker matched."""
        items = list((getattr(service_info, "service_data", None) or {}).items())
        if not from_cache:
            self._counts["advertisements"] += 1
            self._counts["service_data_blocks"] += len(items)

        observed_at = _advertisement_timestamp(service_info)
        current = time.monotonic()
        if observed_at > current + 5:
            observed_at = current

        matched_any = False
        for service_uuid, service_data in items:
            if not is_feaa_uuid(service_uuid):
                continue

            key = self._advertisement_key(
                service_info, service_uuid, service_data, observed_at
            )
            if key in self._seen_advertisements:
                self._counts["duplicate_advertisements_skipped"] += 1
                continue

            self._counts["feaa_service_data_blocks"] += 1
            parsed = parse_fmdn_service_data(service_uuid, service_data)
            if parsed is None:
                self._seen_advertisements[key] = current
                self._counts["invalid_or_unrecognised_frames"] += 1
                self._last_event = "feaa_service_data_not_recognised_as_fmdn"
                continue

            frame_type, payload = parsed
            self._last_frame_type = f"0x{frame_type:02x}"
            self._last_payload_length = len(payload)
            self._counts["valid_fmdn_frames"] += 1

            resolver = self._resolver()
            if resolver is None:
                # Not remembered as seen: once GoogleFindMy-HA is back, cache
                # recovery can still resolve this advertisement.
                self._counts["resolver_unavailable"] += 1
                self._last_event = "resolver_unavailable"
                continue
            self._seen_advertisements[key] = current

            try:
                match = self._resolve(
                    resolver, payload, service_info.address, observed_at
                )
            except Exception:
                self._counts["resolver_errors"] += 1
                self._last_event = "resolver_exception"
                _LOGGER.exception("GoogleFindMy-HA EID resolver raised an exception")
                continue

            if match is None:
                self._counts["resolver_no_match"] += 1
                self._last_event = "fmdn_frame_unresolved"
                continue

            self._counts["resolver_matches"] += 1
            tracker = self.trackers.get(match.canonical_id)
            if tracker is None:
                self._last_event = "resolved_to_unconfigured_device"
                continue

            # Never let a cached/late advertisement move last_seen backwards.
            if tracker["last_seen"] is not None and observed_at <= tracker["last_seen"]:
                continue

            matched_any = True
            self._watch_address(service_info.address, match.canonical_id, payload, current)
            self._apply_match(
                tracker, service_info, observed_at, current,
                "HA cache" if from_cache else "live",
            )

        # Bound memory use while retaining enough history to suppress repeats.
        if len(self._seen_advertisements) > _SEEN_ADVERTISEMENT_MAX:
            cutoff = current - _SEEN_ADVERTISEMENT_TTL
            self._seen_advertisements = {
                key: seen for key, seen in self._seen_advertisements.items()
                if seen >= cutoff
            }
        return matched_any

    def _scanner_name(self, service_info):
        source = getattr(service_info, "source", None)
        if source is None:
            return None
        if self._scanner_by_source is not None:
            try:
                scanner = self._scanner_by_source(self.hass, source)
            except Exception:  # pragma: no cover - defensive
                scanner = None
            if scanner is not None and getattr(scanner, "name", None):
                return scanner.name
        return str(source)

    def _apply_match(self, tracker, service_info, observed_at, current, source_kind):
        """Record a sighting of a configured tracker and update its state."""
        if tracker["last_seen"] is not None and observed_at <= tracker["last_seen"]:
            return
        previous_seen = tracker["last_seen"]
        tracker["last_seen"] = observed_at
        tracker["last_rssi"] = getattr(service_info, "rssi", None)
        tracker["last_scanner"] = self._scanner_name(service_info)
        tracker["last_source_kind"] = source_kind
        source = getattr(service_info, "source", None)
        if source is not None:
            source = str(source)
            tracker["sources"][source] = current
            # A scanner that just delivered a packet was connected when it heard it.
            if source not in self._scanner_alive_since:
                self._scanner_alive_since[source] = min(observed_at, current)
        tracker["counts"]["target_matches"] += 1
        self._last_event = {
            "HA cache": "configured_tracker_cache_match",
            "packet": "configured_tracker_packet_match",
        }.get(source_kind, "configured_tracker_matched")

        # An advertisement observed longer ago than the timeout is recorded
        # but cannot make the tracker HOME.
        if (current - observed_at) > tracker["timeout"]:
            return

        if not tracker["presence_state"]:
            tracker["presence_state"] = True
            tracker["available"] = True
            gap = (observed_at - previous_seen) if previous_seen is not None else None
            _LOGGER.info(
                "Find Hub BLE presence: %s is HOME (RSSI=%s dBm; scanner=%s; "
                "source=%s; heard %.1fs ago; silent before for %s; timeout=%ss)",
                tracker["name"], tracker["last_rssi"], tracker["last_scanner"],
                source_kind, current - observed_at,
                f"{gap:.1f}s" if gap is not None else "n/a", tracker["timeout"],
            )
            self._write_tracker(tracker, current)
            return

        if observed_at - tracker["last_match_log"] >= 30:
            gap = observed_at - previous_seen if previous_seen else 0.0
            _LOGGER.debug(
                "Find Hub BLE match: %s RSSI=%s dBm; scanner=%s; gap=%.1fs; "
                "matches=%d; source=%s",
                tracker["name"], tracker["last_rssi"], tracker["last_scanner"], gap,
                tracker["counts"]["target_matches"], source_kind,
            )
            tracker["last_match_log"] = observed_at

        if current - tracker["last_write"] >= _ATTRIBUTE_REFRESH_INTERVAL:
            self._write_tracker(tracker, current)

    def _watch_address(self, address, canonical_id, payload, current):
        """Receive every packet from a resolved tracker address.

        Home Assistant's normal Bluetooth callback only fires when the
        advertisement *data* changes, and its discovery cache only keeps the
        copy from the one scanner that currently "owns" the address. An FMDN
        frame is identical for a whole EID rotation, so without this the
        integration only learns of a tracker when the owning scanner's cache
        entry happens to be refreshed. The per-address callback fires for
        every packet from every scanner, including copies the manager
        discards in favour of the owner.
        """
        if self._register_address_callback is None or not address:
            return
        watch = self._address_watches.get(address)
        if watch is not None:
            watch["canonical_id"] = canonical_id
            watch["payload"] = payload
            watch["last"] = current
            return
        own = [a for a, w in self._address_watches.items() if w["canonical_id"] == canonical_id]
        if len(own) >= _ADDRESS_WATCHES_PER_TRACKER:
            oldest = min(own, key=lambda a: self._address_watches[a]["last"])
            self._address_watches.pop(oldest)["unsub"]()
        try:
            unsub = self._register_address_callback(
                self.hass, self._handle_address_packet, address
            )
        except Exception:
            _LOGGER.exception("Unable to register a per-address Bluetooth callback")
            self._register_address_callback = None
            return
        self._address_watches[address] = {
            "canonical_id": canonical_id,
            "payload": payload,
            "last": current,
            "unsub": unsub,
        }
        self._counts["address_watches"] = len(self._address_watches)

    @callback
    def _handle_address_packet(self, service_info):
        """Handle one packet from a watched address (any scanner)."""
        self._counts["packet_callbacks"] += 1
        watch = self._address_watches.get(getattr(service_info, "address", None))
        if watch is None:
            return
        current = time.monotonic()
        observed_at = _advertisement_timestamp(service_info)
        if observed_at > current + 5:
            observed_at = current
        for service_uuid, service_data in (getattr(service_info, "service_data", None) or {}).items():
            if not is_feaa_uuid(service_uuid):
                continue
            parsed = parse_fmdn_service_data(service_uuid, service_data)
            if parsed is None:
                continue
            _frame_type, payload = parsed
            if payload != watch["payload"]:
                # The address now carries a different frame (flags byte or
                # EID changed): resolve it the normal way.
                self._process_advertisement(service_info, from_cache=False)
                return
            tracker = self.trackers.get(watch["canonical_id"])
            if tracker is None:
                return
            watch["last"] = current
            self._counts["packet_matches"] += 1
            self._apply_match(tracker, service_info, observed_at, current, "packet")
            return

    def _expire_address_watches(self, current):
        for address in [
            a for a, w in self._address_watches.items()
            if current - w["last"] > _ADDRESS_WATCH_TTL
        ]:
            self._address_watches.pop(address)["unsub"]()
        self._counts["address_watches"] = len(self._address_watches)

    @callback
    def _refresh(self, now=None):
        current = time.monotonic()
        if current - self._last_diagnostic_log >= _DIAGNOSTIC_LOG_INTERVAL:
            _LOGGER.debug(
                "Find Hub BLE diagnostics: callbacks=%d service_data=%d feaa=%d "
                "valid=%d unresolved=%d resolver_errors=%d resolver_unavailable=%d "
                "trackers=%d cache_entries=%d cache_matches=%d duplicates_skipped=%d "
                "stale_cache_skipped=%d packets=%d packet_matches=%d watches=%d last_event=%s",
                self._counts["advertisements"],
                self._counts["service_data_blocks"],
                self._counts["feaa_service_data_blocks"],
                self._counts["valid_fmdn_frames"],
                self._counts["resolver_no_match"],
                self._counts["resolver_errors"],
                self._counts["resolver_unavailable"],
                len(self.trackers),
                self._counts["cache_recovery_entries"],
                self._counts["cache_recovery_matches"],
                self._counts["duplicate_advertisements_skipped"],
                self._counts["stale_cache_entries_skipped"],
                self._counts["packet_callbacks"],
                self._counts["packet_matches"],
                self._counts["address_watches"],
                self._last_event,
            )
            self._last_diagnostic_log = current

        self._expire_address_watches(current)
        self._update_scanner_liveness(current)

        for tracker in self.trackers.values():
            changed = False
            seen = tracker["last_seen"]
            if tracker["presence_state"] and not (
                seen is not None and (current - seen) <= tracker["timeout"]
            ):
                tracker["presence_state"] = False
                changed = True
                _LOGGER.warning(
                    "Find Hub BLE presence: %s is now AWAY (last matched %.1fs ago; "
                    "timeout=%ss; total matches=%d; last RSSI=%s dBm; last scanner=%s; "
                    "last source=%s; watched addresses=%d)",
                    tracker["name"], current - seen if seen is not None else 0.0,
                    tracker["timeout"], tracker["counts"]["target_matches"],
                    tracker["last_rssi"], tracker["last_scanner"],
                    tracker["last_source_kind"],
                    sum(1 for w in self._address_watches.values()
                        if w["canonical_id"] == tracker["google_device_id"]),
                )

            available = self._compute_available(tracker, current)
            if available != tracker["available"]:
                tracker["available"] = available
                changed = True
                if available:
                    _LOGGER.info(
                        "Find Hub BLE presence: %s can be judged again (a scanner "
                        "that heard it has been connected for %ss)",
                        tracker["name"], tracker["timeout"],
                    )
                else:
                    _LOGGER.warning(
                        "Find Hub BLE presence: %s is UNAVAILABLE: every scanner "
                        "that heard it recently is disconnected from Home Assistant",
                        tracker["name"],
                    )

            # Also refresh attributes of AWAY/unavailable trackers now and then.
            if changed or current - tracker["last_write"] >= _ATTRIBUTE_REFRESH_INTERVAL:
                self._write_tracker(tracker, current)

        if current - self._last_diagnostic_write >= _ATTRIBUTE_REFRESH_INTERVAL:
            self._write_diagnostics(current)

    def tracker_diagnostics(self, tracker):
        return {
            "watched_addresses": sum(
                1 for w in self._address_watches.values()
                if w["canonical_id"] == tracker["google_device_id"]
            ),
            "recent_scanners": len(tracker["sources"]),
        }
