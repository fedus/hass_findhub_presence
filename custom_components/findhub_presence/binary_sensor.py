"""Per-tracker local Home/Away binary sensors."""
from __future__ import annotations

from datetime import datetime, timezone

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)

from .const import DOMAIN
from .coordinator import monotonic_to_wall


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = []
    for tracker in coordinator.trackers.values():
        entity = FindHubPresenceSensor(coordinator, tracker)
        coordinator.add_entity(entity)
        entities.append(entity)
    async_add_entities(entities)


class FindHubPresenceSensor(BinarySensorEntity):
    """Local BLE presence for one Google Find Hub tracker.

    State is written only on HOME/AWAY changes, so each recorder row is a
    real change. Live values are in the integration's diagnostics download.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.PRESENCE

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
            # As of the last HOME/AWAY change: when AWAY, this is when the
            # tracker was last heard before it went away.
            "last_seen": datetime.fromtimestamp(monotonic_to_wall(seen), timezone.utc).isoformat() if seen is not None else None,
        }
