"""SIEM for Home Assistant: a SIEM-style risk engine for a house."""

from __future__ import annotations

import copy
import logging

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

from . import const as c
from .config_flow import build_entity_meta
from .coordinator import SiemConfigEntry, SiemCoordinator
from .core import entities as ent
from .core.house_mode import MODE_AUTO
from .core.rules import DEFAULT_RULES, HOUSE_MODES, NIGHT, RuleConfigError
from .core.weights import LABELS
from .store import SiemStore

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(c.DOMAIN)

LABEL_SCHEMA = vol.Schema({vol.Required(c.ATTR_LABEL): vol.In(LABELS), vol.Optional(c.ATTR_INCIDENT_ID): cv.string})
MODE_SCHEMA = vol.Schema({vol.Required(c.ATTR_MODE): vol.In([MODE_AUTO, *HOUSE_MODES])})
DIGEST_SCHEMA = vol.Schema({vol.Optional(c.CONF_AI_TASK): cv.entity_domain("ai_task"), vol.Optional(c.ATTR_PREVIEW, default=False): cv.boolean})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services once; they act on the loaded entry."""

    def coordinator() -> SiemCoordinator:
        for entry in hass.config_entries.async_loaded_entries(c.DOMAIN):
            return entry.runtime_data
        raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="not_loaded")

    async def label_incident(call: ServiceCall) -> None:
        try:
            coordinator().label(call.data[c.ATTR_LABEL], call.data.get(c.ATTR_INCIDENT_ID))
        except LookupError as err:
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="no_incident") from err

    async def run_digest(call: ServiceCall) -> ServiceResponse:
        digest = coordinator().digest
        if digest.running:
            raise ServiceValidationError(translation_domain=c.DOMAIN, translation_key="digest_running")
        result = await digest.async_run(manual=True, ai_task=call.data.get(c.CONF_AI_TASK), preview=call.data[c.ATTR_PREVIEW])
        if result is None:
            raise HomeAssistantError(translation_domain=c.DOMAIN, translation_key="digest_failed")
        return result

    async def reset_weights(call: ServiceCall) -> None:
        await coordinator().async_reset_weights()

    async def set_house_mode(call: ServiceCall) -> None:
        coordinator().set_house_mode(call.data[c.ATTR_MODE], call.context)

    for name, handler, schema in (
        (c.SERVICE_LABEL_INCIDENT, label_incident, LABEL_SCHEMA),
        (c.SERVICE_RESET_WEIGHTS, reset_weights, None),
        (c.SERVICE_SET_HOUSE_MODE, set_house_mode, MODE_SCHEMA),
    ):
        hass.services.async_register(c.DOMAIN, name, handler, schema=schema)
    # The digest is also returned, for scripts and for comparing AI tasks from Developer tools.
    hass.services.async_register(c.DOMAIN, c.SERVICE_RUN_DIGEST, run_digest, schema=DIGEST_SCHEMA, supports_response=SupportsResponse.OPTIONAL)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SiemConfigEntry) -> bool:
    """Set up SIEM from a config entry."""
    store = SiemStore(hass)
    await store.async_load()
    try:
        coordinator = SiemCoordinator(hass, entry, store)
    except RuleConfigError as err:
        raise HomeAssistantError(f"Invalid SIEM options: {err}") from err
    entry.runtime_data = coordinator
    await coordinator.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, c.PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SiemConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, c.PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_stop()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: SiemConfigEntry) -> None:
    """Delete the store, and the repair listing entities SIEM no longer finds, when the entry is removed."""
    await SiemStore(hass).async_remove()
    ir.async_delete_issue(hass, c.DOMAIN, f"missing_entities_{entry.entry_id}")


async def _async_update_listener(hass: HomeAssistant, entry: SiemConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: SiemConfigEntry) -> bool:
    """Migrate older 1.x entries to 1.9.

    Renamed modes and rules, the settings and rules removed, outdoor rooms, night points and one water flow field;
    then the bedtime sensor, which night replaced; then a room's camera, which became a list. Every step is safe to
    run again, so one pass covers any older minor version.
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 7:
        data, options = copy.deepcopy(dict(entry.data)), copy.deepcopy(dict(entry.options))
        # The panel SIEM used to arm is now only read, for armed night.
        if panel := data.get(c.CONF_RESPONSES, {}).get(c.CONF_ALARM_PANEL):
            data.setdefault(c.CONF_HOUSE, {}).setdefault(c.CONF_ALARM_PANEL, panel)
        # The second, any-entity water flow field is gone; whatever was in it joins the first.
        house = data.setdefault(c.CONF_HOUSE, {})
        if extra := house.pop(c.CONF_WATER + c.ADDITIONAL, None):
            house[c.CONF_WATER] = list(dict.fromkeys([*(house.get(c.CONF_WATER) or []), *extra]))
        for section in (c.CONF_HOUSE, c.CONF_RESPONSES):
            for key in c.REMOVED_SETTINGS[section]:
                data.setdefault(section, {}).pop(key, None)
        for room in data.get(c.CONF_ROOMS, {}).values():
            for key in c.REMOVED_SETTINGS[c.CONF_ROOMS]:
                room.pop(key, None)
            room.setdefault(c.CONF_OUTDOORS, ent.is_exterior_area(room.get(c.CONF_NAME)))
        rules = {
            c.RENAMED_RULES.get(rule_id, rule_id): value for rule_id, value in (options.get(c.OPT_RULES) or {}).items() if rule_id not in c.REMOVED_RULES
        }
        for rule_id, value in rules.items():
            points = value.get("points") if isinstance(value, dict) else None
            if isinstance(points, dict):
                value["points"] = {c.RENAMED_MODES.get(mode, mode): pts for mode, pts in points.items()}
                # Overrides from before the night column take its default points.
                if rule_id in DEFAULT_RULES:
                    value["points"].setdefault(NIGHT, DEFAULT_RULES[rule_id].points[NIGHT])
        if rules:
            options[c.OPT_RULES] = rules
        else:
            options.pop(c.OPT_RULES, None)
        registry = er.async_get(hass)
        for key in c.REMOVED_SWITCHES:
            if entity_id := registry.async_get_entity_id("switch", c.DOMAIN, f"{entry.entry_id}_{key}"):
                registry.async_remove(entity_id)
        hass.config_entries.async_update_entry(entry, data=data, options=options, minor_version=7)
        _LOGGER.info("Migrated SIEM config entry to 1.7")
    if entry.minor_version < 8:
        # 0.0.4 showed night with someone home as a bedtime sensor of its own; binary_sensor.siem_night covers it now.
        registry = er.async_get(hass)
        if entity_id := registry.async_get_entity_id("binary_sensor", c.DOMAIN, f"{entry.entry_id}_bedtime"):
            registry.async_remove(entity_id)
        hass.config_entries.async_update_entry(entry, minor_version=8)
        _LOGGER.info("Migrated SIEM config entry to 1.8")
    if entry.minor_version < 9:
        # A room takes several cameras now, tried in turn for a snapshot.
        data = copy.deepcopy(dict(entry.data))
        for room in data.get(c.CONF_ROOMS, {}).values():
            if c.CONF_CAMERA in room:
                room[c.CONF_CAMERA] = ent.room_cameras(room)
        hass.config_entries.async_update_entry(entry, data=data, minor_version=9)
        _LOGGER.info("Migrated SIEM config entry to 1.9")
    if entry.minor_version < 10:
        # 1.7 moved the alarm panel into the house settings without rebuilding the entity list, so the panel went
        # unwatched until the house step was saved again. Rebuilding also picks up how gates and person detectors are
        # told apart now; strength overrides are kept.
        data = copy.deepcopy(dict(entry.data))
        data[c.CONF_ENTITIES] = build_entity_meta(hass, data, data.get(c.CONF_ENTITIES))
        hass.config_entries.async_update_entry(entry, data=data, minor_version=10)
        _LOGGER.info("Migrated SIEM config entry to 1.10")
    return True
