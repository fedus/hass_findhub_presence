"""Config and options flows for Find Hub BLE Presence."""
from __future__ import annotations

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import DOMAIN, CONF_TIMEOUT, DEFAULT_TIMEOUT, MIN_TIMEOUT, MAX_TIMEOUT


def _tracker_choices(hass, entity_ids, timeout=DEFAULT_TIMEOUT):
    """Resolve selected GoogleFindMy entities to stable canonical IDs."""
    trackers = []
    errors = {}
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        device_id = state.attributes.get("google_device_id") if state else None
        if not isinstance(device_id, str) or not device_id.strip():
            errors[entity_id] = "missing_google_device_id"
            continue
        trackers.append({
            "entity_id": entity_id,
            "google_device_id": device_id,
            "name": state.attributes.get("friendly_name") or entity_id,
            "timeout": timeout,
        })
    return trackers, errors


class FindHubPresenceConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2

    async def async_step_user(self, user_input=None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        errors = {}
        if user_input is not None:
            trackers, invalid = _tracker_choices(self.hass, user_input["entities"], user_input[CONF_TIMEOUT])
            if invalid:
                errors["base"] = "invalid_entities"
            elif not trackers:
                errors["base"] = "no_entities"
            else:
                ids = [t["google_device_id"] for t in trackers]
                if len(ids) != len(set(ids)):
                    errors["base"] = "duplicate_trackers"
                else:
                    return self.async_create_entry(
                        title="Find Hub BLE Presence",
                        data={"trackers": trackers, CONF_TIMEOUT: user_input[CONF_TIMEOUT]},
                    )
        schema = vol.Schema({
            vol.Required("entities"): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="device_tracker", integration="googlefindmy", multiple=True)
            ),
            vol.Optional(CONF_TIMEOUT, default=DEFAULT_TIMEOUT): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_TIMEOUT, max=MAX_TIMEOUT)
            ),
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        # Requires Home Assistant 2024.11+, which sets self.config_entry.
        return FindHubPresenceOptionsFlow()


class FindHubPresenceOptionsFlow(config_entries.OptionsFlow):
    def _current_timeout(self, current):
        entry = self.config_entry
        stored = entry.options.get(CONF_TIMEOUT, entry.data.get(CONF_TIMEOUT))
        if stored is None and current:
            stored = current[0].get(CONF_TIMEOUT)
        return stored if stored is not None else DEFAULT_TIMEOUT

    async def async_step_init(self, user_input=None):
        errors = {}
        current = self.config_entry.options.get("trackers", self.config_entry.data.get("trackers", []))
        if user_input is not None:
            trackers, invalid = _tracker_choices(self.hass, user_input["entities"], user_input[CONF_TIMEOUT])
            if invalid:
                errors["base"] = "invalid_entities"
            elif not trackers:
                errors["base"] = "no_entities"
            elif len({t["google_device_id"] for t in trackers}) != len(trackers):
                errors["base"] = "duplicate_trackers"
            else:
                old_by_id = {t["google_device_id"]: t for t in current}
                for tracker in trackers:
                    old = old_by_id.get(tracker["google_device_id"], {})
                    # The timeout in the form applies to every selected tracker
                    # (_tracker_choices already set it); keep legacy unique IDs.
                    if old.get("legacy_unique_id"):
                        tracker["legacy_unique_id"] = old["legacy_unique_id"]
                return self.async_create_entry(
                    title="", data={"trackers": trackers, CONF_TIMEOUT: user_input[CONF_TIMEOUT]}
                )

        schema = vol.Schema({
            vol.Required("entities", default=[t["entity_id"] for t in current]): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="device_tracker", integration="googlefindmy", multiple=True)
            ),
            vol.Optional(CONF_TIMEOUT, default=self._current_timeout(current)): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_TIMEOUT, max=MAX_TIMEOUT)
            ),
        })
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
