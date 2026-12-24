"""Integration-wide BLE diagnostics sensor."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType

from .const import DOMAIN
from .coordinator import DIAGNOSTIC_KEYS


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entity = FindHubDiagnosticsSensor(coordinator, entry)
    coordinator.add_diagnostic_entity(entity)
    async_add_entities([entity])


class FindHubDiagnosticsSensor(SensorEntity):
    """Counters shared by all trackers: one listener, one resolver pipeline.

    State: number of FMDN frames the resolver matched to any device.
    Disabled by default; once enabled it refreshes every 5 minutes. The
    counters are attributes and kept out of the recorder.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Debug entity: off unless the user enables it, and no long-term statistics.
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = "frames"
    _attr_icon = "mdi:radar"
    _unrecorded_attributes = DIAGNOSTIC_KEYS
    _attr_name = "Resolved FMDN frames"

    def __init__(self, coordinator, entry):
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_diagnostics"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Find Hub BLE Presence",
            "manufacturer": "Find Hub BLE Presence",
            "model": "BLE listener",
            "entry_type": DeviceEntryType.SERVICE,
        }

    @property
    def native_value(self):
        return self.coordinator.diagnostics["resolver_matches"]

    @property
    def extra_state_attributes(self):
        return self.coordinator.diagnostics
