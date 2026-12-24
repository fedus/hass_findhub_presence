"""Local Google Find Hub BLE presence integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .const import DEFAULT_TIMEOUT, DOMAIN, GOOGLEFINDMY_DOMAIN, PLATFORMS
from .coordinator import FindHubPresence

_LOGGER = logging.getLogger(__name__)


def _entry_trackers(entry: ConfigEntry) -> list[dict]:
    return entry.options.get("trackers", entry.data.get("trackers", []))


def _entry_timeout(entry: ConfigEntry) -> int:
    return entry.options.get("timeout", entry.data.get("timeout", DEFAULT_TIMEOUT))


def _tracker_unique_id(tracker: dict) -> str:
    return tracker.get("legacy_unique_id") or f"{tracker['google_device_id']}_local_presence"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one shared listener for all configured Find Hub trackers."""
    trackers = _entry_trackers(entry)
    if not trackers:
        _LOGGER.error("No Find Hub trackers are configured.")
        return False

    bucket = hass.data.get(GOOGLEFINDMY_DOMAIN)
    if not isinstance(bucket, dict):
        raise ConfigEntryNotReady("GoogleFindMy-HA is not loaded yet")

    try:
        from custom_components.googlefindmy.const import DATA_EID_RESOLVER
        from custom_components.googlefindmy.eid_resolver import GoogleFindMyEIDResolver
    except ImportError as err:
        _LOGGER.error(
            "GoogleFindMy-HA 1.7.0-3 or newer is required (EID resolver not found): %s", err
        )
        return False

    if not isinstance(bucket.get(DATA_EID_RESOLVER), GoogleFindMyEIDResolver):
        raise ConfigEntryNotReady("GoogleFindMy-HA EID resolver is not ready yet")

    _remove_orphans(hass, entry, trackers)

    coordinator = FindHubPresence(hass, entry, DATA_EID_RESOLVER, trackers, _entry_timeout(entry))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    coordinator.start()
    entry.async_on_unload(coordinator.stop)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _remove_orphans(hass: HomeAssistant, entry: ConfigEntry, trackers: list[dict]) -> None:
    """Remove entities and devices of trackers no longer configured."""
    wanted_unique_ids = {_tracker_unique_id(t) for t in trackers}
    wanted_unique_ids.add(f"{entry.entry_id}_diagnostics")
    wanted_devices = {(DOMAIN, t["google_device_id"]) for t in trackers}
    wanted_devices.add((DOMAIN, entry.entry_id))

    ent_reg = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if reg_entry.unique_id not in wanted_unique_ids:
            _LOGGER.debug("Removing orphaned entity %s", reg_entry.entity_id)
            ent_reg.async_remove(reg_entry.entity_id)

    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if device.identifiers & wanted_devices:
            continue
        if er.async_entries_for_device(ent_reg, device.id, include_disabled_entities=True):
            continue
        _LOGGER.debug("Removing orphaned device %s", device.name)
        dev_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if not hass.data.get(DOMAIN):
            hass.data.pop(DOMAIN, None)
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v0.5.x single-tracker entries to the shared multi-tracker format.

    v0.5.x created one config entry per tracker. The first one migrated becomes
    the single v2 entry; every further one is merged into it (its entity is
    moved over, keeping its entity_id and history) and then removed.
    """
    if entry.version >= 2:
        return True

    data = dict(entry.data)
    if "trackers" in data:
        tracker_list = data["trackers"]
    else:
        device_id = data.get("google_device_id")
        entity_id = None
        if device_id:
            entity_id = next(
                (state.entity_id for state in hass.states.async_all("device_tracker")
                 if state.attributes.get("google_device_id") == device_id),
                None,
            )
        if not device_id or not entity_id:
            _LOGGER.error(
                "Cannot migrate Find Hub BLE Presence: the old tracker entity could not "
                "be found. Remove and re-add the integration, selecting the tracker entity."
            )
            return False
        state = hass.states.get(entity_id)
        tracker_list = [{
            "entity_id": entity_id,
            "google_device_id": device_id,
            "name": state.attributes.get("friendly_name", entity_id),
            "timeout": entry.options.get("timeout", data.get("timeout", DEFAULT_TIMEOUT)),
            "legacy_unique_id": f"{entry.entry_id}_local_presence",
        }]

    target = next(
        (other for other in hass.config_entries.async_entries(DOMAIN)
         if other.entry_id != entry.entry_id and other.version >= 2),
        None,
    )
    if target is None:
        hass.config_entries.async_update_entry(
            entry, data={"trackers": tracker_list}, options={}, version=2, unique_id=DOMAIN
        )
        return True

    # Merge into the existing v2 entry.
    existing = list(_entry_trackers(target))
    known = {t["google_device_id"] for t in existing}
    added = [t for t in tracker_list if t["google_device_id"] not in known]
    if added:
        merged = existing + added
        if "trackers" in target.options:
            hass.config_entries.async_update_entry(
                target, options={**target.options, "trackers": merged}
            )
        else:
            hass.config_entries.async_update_entry(
                target, data={**target.data, "trackers": merged}
            )

    # Move the old entities to the target entry so removal keeps them.
    ent_reg = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        ent_reg.async_update_entity(reg_entry.entity_id, config_entry_id=target.entry_id)

    _LOGGER.info(
        "Merged legacy Find Hub BLE Presence entry %s into %s",
        entry.title, target.title,
    )

    async def _finish_merge() -> None:
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.config_entries.async_reload(target.entry_id)

    hass.async_create_task(_finish_merge())
    # Returning False stops this (now redundant) entry from being set up.
    return False
