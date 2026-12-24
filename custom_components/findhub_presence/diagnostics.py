"""Diagnostics download for Find Hub BLE Presence."""
from __future__ import annotations

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

# Identifiers and user-chosen names are redacted so the file can be attached to
# a public issue. Scanner names, counters and timings are kept.
TO_REDACT = {"google_device_id", "name", "entity_id", "legacy_unique_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict:
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    return {
        "entry": {
            "version": entry.version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "runtime": (
            async_redact_data(coordinator.diagnostics_snapshot(), TO_REDACT)
            if coordinator is not None else None
        ),
    }
