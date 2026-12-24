"""Per-tracker local Home/Away binary sensors."""
from __future__ import annotations

from datetime import datetime, timezone

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)

from .const import DOMAIN
from .coordinator import monotonic_to_wall

# Diagnostic attributes change on almost every write. Keep them visible in the
# UI but out of the recorder database.
_DIAGNOSTIC_ATTRIBUTES = frozenset({
    "last_seen",
    "last_rssi",
    "last_scanner",
    "last_source",
    "packet_callbacks",
    "packet_matches",
    "address_watches",
    "packet_watch_supported",
    "target_match_count",
    "target_matches",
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
    "last_event",
    "last_frame_type",
    "last_payload_length",
})


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []
    for tracker in coordinator.trackers.values():
        entity = FindHubPresenceSensor(coordinator, tracker)
        coordinator.add_entity(entity)
        entities.append(entity)
    async_add_entities(entities)


class FindHubPresenceSensor(BinarySensorEntity):
    """Local BLE presence for one Google Find Hub tracker."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.PRESENCE
    _unrecorded_attributes = _DIAGNOSTIC_ATTRIBUTES

    def __init__(self, coordinator, tracker):
        self.coordinator = coordinator
        self.google_device_id = tracker["google_device_id"]
        self.tracker = tracker
        self._attr_name = "Local presence"
        self._attr_unique_id = tracker.get("legacy_unique_id") or f"{self.google_device_id}_local_presence"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, self.google_device_id)},
            "name": tracker["name"],
            "manufacturer": "Google Find Hub",
            "model": "FMDN-compatible tracker",
        }

    @property
    def is_on(self):
        return bool(self.tracker["presence_state"])

    @property
    def extra_state_attributes(self):
        seen = self.tracker["last_seen"]
        return {
            "google_device_id": self.google_device_id,
            "googlefindmy_entity_id": self.tracker["entity_id"],
            "timeout_seconds": self.tracker["timeout"],
            "source": "local_ble",
            # Refreshed on HOME/AWAY changes and at most every 5 minutes while
            # HOME, so it can lag the latest advertisement by up to 5 minutes.
            "last_seen": datetime.fromtimestamp(monotonic_to_wall(seen), timezone.utc).isoformat() if seen is not None else None,
            "last_rssi": self.tracker.get("last_rssi"),
            "last_scanner": self.tracker.get("last_scanner"),
            "last_source": self.tracker.get("last_source_kind"),
            "target_match_count": self.tracker["counts"]["target_matches"],
            **self.coordinator.diagnostics,
            **self.tracker["counts"],
        }
