"""Coordinator: watches configured entities and events and drives the engine."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import date, datetime, time, timedelta
import functools
import logging
import math
from typing import Any

from homeassistant.components import webhook
from homeassistant.components.lock import LockState
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_DEVICE_ID,
    ATTR_DOMAIN,
    ATTR_ENTITY_ID,
    ATTR_FLOOR_ID,
    ATTR_LABEL_ID,
    ATTR_SERVICE,
    ATTR_SERVICE_DATA,
    ENTITY_MATCH_ALL,
    EVENT_CALL_SERVICE,
    STATE_HOME,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Context, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.target import TargetSelection, async_extract_referenced_entity_ids
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import const as c
from .alerts import Alerts
from .core import entities as ent
from .core.arm import recommend_arm_mode
from .core.house_mode import DOOR_ENTRY, DOOR_EXIT, GUEST_LEFT_S, HouseModeMachine
from .core.incident import EVENT_CLOSED, EVENT_LABELLED, Incident, IncidentEngine, IncidentEvent
from .core.locks import (
    KIND_KEYPAD_LOCKOUT,
    KIND_KEYPAD_UNLOCK,
    KIND_MANUAL_UNLOCK,
    LcmSlot,
    classify_lock_notification,
    lcm_slots_from_attributes,
    pin_disabled,
)
from .core.occupancy import STRENGTH_MEDIUM, STRENGTH_WEAK, RoomOccupancy
from .core.offline import OfflineTracker
from .core.origin import ContextLRU, is_physical
from .core.residual import LoadResidualDetector
from .core.rules import (
    CORROBORATING,
    INSIDE_EVIDENCE,
    MODE_VACANT,
    OCCUPIED,
    OFFLINE_MORE_SHARE,
    PROBING,
    SUPPRESSOR_FAMILY_ARRIVAL,
    SUPPRESSOR_LET_IN,
    TAG_EXTERIOR,
    TAG_INTERIOR,
    validate_rule_config,
    validate_settings,
)
from .core.scoring import TIER_ALARM, TIER_DETER, TIER_NONE, TIER_VERIFY, decay, tier_rank
from .core.suspicion import DAMP_SHIELD, SUSPICION_MIN, Suspicion, kinds_of
from .core.weights import LABEL_REAL, LABELS, apply_label, damp_noise, effective_weight, heal, noisy_sources, reset_weights, top_sources
from .digest import DigestRunner
from .labels import async_handle_label
from .store import SiemStore

_LOGGER = logging.getLogger(__name__)

type SiemConfigEntry = ConfigEntry[SiemCoordinator]


def _known(state: State | None) -> bool:
    """Return True for a state that reflects the device rather than startup or an outage."""
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _turned_on(old: State | None, new: State) -> bool:
    # Only a real off-to-on transition counts. A missing or unavailable state before means HA started or the
    # integration reconnected, and the entity is reporting where it already was.
    return new.state == STATE_ON and _known(old) and old.state != STATE_ON


def _number(state: State | None) -> float | None:
    if state is None:
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def _crossed_up(old: State | None, new: State, threshold: float) -> bool:
    value, previous = _number(new), _number(old)
    return value is not None and previous is not None and previous < threshold <= value


def _ids(value: Any) -> list[str]:
    """Return a service call's entity, device or area target as a list."""
    if isinstance(value, str):
        return [value]
    return [v for v in value if isinstance(v, str)] if isinstance(value, (list, tuple, set)) else []


def _parse_time(value: str | None, default: str) -> time:
    return dt_util.parse_time(value or default) or dt_util.parse_time(default)


def _safe(func):
    """Log and swallow anything a listener raises; a bad entity must never take the component down.

    While the listener runs, its event's context is the cause of whatever SIEM publishes, so the logbook can say what
    happened: the door that opened, the person who came home, the action someone called.
    """

    @functools.wraps(func)
    def wrapper(self, event):
        previous, self.cause = self.cause, getattr(event, "context", None)
        try:
            func(self, event)
        except Exception:
            _LOGGER.exception("%s failed on %s", func.__name__, getattr(event, "data", event))
        finally:
            self.cause = previous

    return wrapper


def _stored_sources(stored: dict[str, Any]) -> dict[str, float]:
    """Return the points each sensor added to a stored incident; from its timeline for one stored before 0.0.7."""
    if isinstance(sources := stored.get("sources"), dict):
        return {str(k): float(v) for k, v in sources.items() if isinstance(v, (int, float))}
    points: dict[str, float] = {}
    for item in stored.get("timeline") or []:
        if isinstance(item, dict) and isinstance(p := item.get("points"), (int, float)) and p > 0:
            key = str(item.get("entity_id") or item.get("rule"))
            points[key] = points.get(key, 0.0) + float(p)
    return points


class SiemCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Own the engine, the subscriptions and the published state."""

    def __init__(self, hass: HomeAssistant, entry: SiemConfigEntry, store: SiemStore) -> None:
        """Build the engine from the entry's data, options and store."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=c.DOMAIN)
        self.entry = entry
        self.store = store
        self.rooms: dict[str, dict[str, Any]] = dict(entry.data.get(c.CONF_ROOMS, {}))
        self.house: dict[str, Any] = dict(entry.data.get(c.CONF_HOUSE, {}))
        self.responses: dict[str, Any] = dict(entry.data.get(c.CONF_RESPONSES, {}))
        self.meta: dict[str, dict[str, Any]] = dict(entry.data.get(c.CONF_ENTITIES, {}))
        self.rules = validate_rule_config(entry.options.get(c.OPT_RULES))
        self.settings = validate_settings(entry.options.get(c.OPT_ENGINE))
        self.engine = IncidentEngine(self.rules, self.settings, store.weights)
        # What the last few days add up to: the slow layer under the score. Before 0.0.8 only visits were kept.
        self.suspicion = Suspicion()
        if store.suspicion:
            self.suspicion.restore(store.suspicion)
        elif store.visits:
            self.suspicion.seed_from_visits(store.visits, self.now())
            store.suspicion, store.visits = self.suspicion.as_dict(), []
        self.occupancy = RoomOccupancy()
        self.outside = RoomOccupancy(window_s=c.OUTSIDE_WINDOW_S)
        self.outdoor_rooms = {r for r, room in self.rooms.items() if room.get(c.CONF_OUTDOORS, ent.is_exterior_area(room.get(c.CONF_NAME)))}
        # Indoor occupancy sources that say someone is up at night; weak ones may be the dog.
        self._inside_sources = [
            e for e, m in self.meta.items() if m.get("role") == ent.ROLE_OCCUPANCY and m.get("room") not in self.outdoor_rooms and ent.effective_strength(m) != STRENGTH_WEAK
        ]
        self.modes = HouseModeMachine(self.now())
        self.modes.restore(store.house_mode)
        self._saved_modes: dict[str, Any] | None = None
        try:
            self.modes.set_override(store.override)
        except ValueError:
            store.override = store.override_since = None
        # Contexts of recent service calls, and when Home Assistant last switched a configured entity or something in a room.
        self.caused = ContextLRU(size=4096, ttl_s=c.CAUSED_TTL_S)
        self._commanded: dict[str, float] = {}
        step, sustain = float(self.house.get(c.CONF_LOAD_STEP, c.DEFAULT_LOAD_STEP)), float(self.house.get(c.CONF_LOAD_SUSTAIN, c.DEFAULT_LOAD_SUSTAIN))
        self.residual = LoadResidualDetector(step, sustain) if self.house.get(c.CONF_LOAD) else None
        self.lcm_slots: dict[int, LcmSlot] = {}
        self.residents = ent.ResidentSet()
        self.score = 0.0
        self.tier = TIER_NONE
        self.top: list[dict[str, Any]] = []
        self.house_mode = MODE_VACANT
        # Night for this house, which scoring follows; and the clock's night window, which the recommended alarm mode
        # follows and which stands in for the bedtime sources.
        self.night = False
        self.night_window = False
        self.recommended_arm: str | None = None
        # The house mode and night _process last announced, which a change first noticed elsewhere is compared with.
        self._processed: tuple[str, bool, bool] | None = None
        # Why guests let in stopped counting, told with the house mode change it brings, if it brings one.
        self._mode_note: str | None = None
        # Whether the house mode change about to be announced happened while Home Assistant or SIEM was down.
        self._mode_while_down = False
        self.alarm_trigger = False
        # The context of what SIEM is reacting to, which its entities write their states under (as template and group
        # entities do), so the logbook's "What happened" names the door, the person or the action behind a change. The
        # alarm trigger, which turns on a minute later, keeps the context of what took the incident to the alarm tier.
        self.cause: Context | None = None
        self._alarm_cause: Context | None = None
        self._alarm_held = False
        self._alarm_timer: Callable[[], None] | None = None
        # When, and in which incident, the alarm tier was reached: the minute's grace runs from then.
        self._alarm_since = 0.0
        self._alarm_incident: str | None = None
        self._last_let_in = -1e12
        # Night: whether the panel and the bedtime sensor say the household is in bed, and the order of events then.
        self._panel_asleep: bool | None = None
        self._sensor_asleep: bool | None = None
        self._last_inside = -1e12
        self._family_out_until = -1e12
        self._family_out_since = -1e12
        self._entry_at = -1e12
        # Sensors that are unavailable, kept across restarts; when the house last emptied; and configured entities that
        # Home Assistant no longer has, which are left out of everything and listed in a repair.
        self.offline = OfflineTracker(c.OFFLINE_GRACE_S, c.OFFLINE_RESCORE_S, c.OFFLINE_TELL_S)
        self.offline.restore(store.offline)
        self._empty_since: float | None = store.empty_since
        self._starting = True
        self.missing: dict[str, str] = {}
        self._missing_checked = -1e12
        self._cooldown: dict[tuple[str, str], float] = {}
        self._last_arrival = 0.0
        # When each tracker or person last left home.
        self._left_home: dict[str, float] = {}
        self._contact_last_on: dict[str, float] = {}
        # The day each mailbox last had its free opening: the mail carrier's.
        self._mail_day: dict[str, date] = {}
        self._lock_devices: dict[str, str] = {}
        self._lock_seen: dict[tuple[str | None, str, int | None], float] = {}
        self._unsubs: list[Callable[[], None]] = []
        self._state_unsub: Callable[[], None] | None = None
        self.alerts = Alerts(hass, self)
        self.digest = DigestRunner(hass, self)

    @staticmethod
    def now() -> float:
        """Return the current time as epoch seconds."""
        return dt_util.utcnow().timestamp()

    @staticmethod
    def iso(timestamp: float | None) -> str | None:
        """Render epoch seconds as local ISO time."""
        return dt_util.as_local(dt_util.utc_from_timestamp(timestamp)).isoformat() if timestamp else None

    def room_name(self, room_id: str | None) -> str | None:
        """Return the friendly name of a room key."""
        return None if room_id is None else (self.rooms.get(room_id, {}).get("name") or room_id)

    def entity_name(self, entity_id: str | None) -> str:
        """Return an entity's friendly name, falling back to its id."""
        if entity_id is None:
            return "House"
        state = self.hass.states.get(entity_id)
        return state.name if state else entity_id

    @property
    def incident_id(self) -> str | None:
        """Return the open incident's id."""
        return self.engine.current.id if self.engine.current else None

    def house_list(self, field: str) -> list[str]:
        """Return a whole-house entity list merged with its additional twin."""
        return list(self.house.get(field) or []) + list(self.house.get(field + c.ADDITIONAL) or [])

    def create_task(self, target: Coroutine[Any, Any, Any], name: str) -> None:
        """Run alert work as an entry task: unload waits for it instead of cutting it off."""
        self.entry.async_create_task(self.hass, target, name)

    async def async_start(self) -> None:
        """Subscribe to everything configured and publish the initial state."""
        registry = er.async_get(self.hass)
        for lock in self.house.get(c.CONF_LOCKS) or []:
            if (entry := registry.async_get(lock)) and entry.device_id:
                self._lock_devices[entry.device_id] = lock
        self._refresh_residents()
        self._refresh_lcm_slots()
        self._subscribe()
        listeners = [
            (EVENT_CALL_SERVICE, self._on_call_service),
            (c.EVENT_ZWAVE_NOTIFICATION, self._on_zwave),
            (c.EVENT_LCM_LOCK, self._on_lcm_lock),
            (c.EVENT_MOBILE_ACTION, self._on_mobile_action),
        ]
        self._unsubs += [self.hass.bus.async_listen(name, handler) for name, handler in listeners]
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, timedelta(seconds=c.TICK_SECONDS)))
        # Chat buttons label incidents through SIEM's own webhook; its id is made once and kept.
        if not self.store.label_webhook:
            self.store.label_webhook = webhook.async_generate_id()
            self.store.async_schedule_save()
        # Chat servers reach it over the local network; nothing on the internet can label an incident.
        webhook.async_register(self.hass, c.DOMAIN, "SIEM labels", self.store.label_webhook, async_handle_label, allowed_methods=["POST"], local_only=True)
        self._unsubs.append(lambda: webhook.async_unregister(self.hass, self.store.label_webhook))
        if self.store.last_digest is None:
            self.store.last_digest = dt_util.now().isoformat()
            self.store.async_schedule_save()
        now = self.now()
        if calendar := self.house.get(c.CONF_CALENDAR):
            self._apply_calendar(self.hass.states.get(calendar))
        self._apply_mode_sensors(now)
        if panel := self.house.get(c.CONF_ALARM_PANEL):
            self._apply_panel(self.hass.states.get(panel))
        if sensor := self.house.get(c.CONF_ASLEEP_SENSOR):
            self._apply_asleep_sensor(self.hass.states.get(sensor))
        self._update_presence(now)
        self._refresh_mode(now)
        self._processed = (self.house_mode, self.night, self.night_window)
        self.recommended_arm = recommend_arm_mode(self.house_mode, self.night_window)
        # Carry on with the incident a restart or reload interrupted, if it was short; a long one has run its course, and
        # is closed now, announced.
        if self.engine.restore(self.store.engine, now, self.settings.tier_hold_min * 60):
            _LOGGER.debug("Carrying on with incident %s after a restart", self.engine.current.id)
        self.store.engine = {}
        self._process(now, force=True)
        # A sensor that died before a restart or reload never reports going offline; look once everything has loaded.
        self._unsubs.append(async_at_started(self.hass, self._seed_offline))
        self._unsubs.append(async_at_started(self.hass, self._announce_downtime_mode))

    @callback
    def _announce_downtime_mode(self, _hass: HomeAssistant) -> None:
        """Once Home Assistant has started, announce a house mode that changed while it or SIEM was down.

        Setup takes the mode it finds as already announced; waiting for the start lets the people and trackers load
        first, so a mode they are still settling isn't news. A first start has nothing to compare with.
        """
        now = self.now()
        self._refresh_mode(now)
        announced = self.store.announced_mode
        if announced is None or announced == self.house_mode:
            self._remember_announced()
            return
        _LOGGER.debug("House mode changed while SIEM was down: %s -> %s", announced, self.house_mode)
        _, night, window = self._processed or (announced, self.night, self.night_window)
        self._processed = (announced, night, window)
        self._mode_while_down = True
        self._process(now)

    def _remember_announced(self) -> None:
        if self.store.announced_mode != self.house_mode:
            self.store.announced_mode = self.house_mode
            self.store.async_schedule_save()

    @callback
    def _seed_offline(self, _hass: HomeAssistant) -> None:
        """Once Home Assistant has started, see which sensors are unavailable, and which configured entities are gone.

        A sensor already known to be offline before the restart keeps its outage, counted and told about as it was. One
        newly unavailable went when its state last changed: on a reload of SIEM, when it really went; after a restart,
        about when Home Assistant started. An entity Home Assistant no longer has is no outage at all: it is left out,
        and the repair it raises says to take it out of SIEM's settings.
        """
        now = self.now()
        self._check_missing(now)
        sensing = [e for e, m in self.meta.items() if m.get("role") in ent.SENSING_ROLES and e not in self.missing]
        self.offline.keep_only(sensing)
        for entity_id in sensing:
            state = self.hass.states.get(entity_id)
            if state is None:
                # Not there yet (its integration still starting, or reloading): an outage it had stays until it reports.
                continue
            if state.state != STATE_UNAVAILABLE:
                self.offline.back(entity_id)
            elif self.offline.went_offline(entity_id, min(now, state.last_changed.timestamp())):
                _LOGGER.debug("%s unavailable at start; counts as offline if it lasts %d minutes", entity_id, c.OFFLINE_GRACE_S // 60)
            else:
                _LOGGER.debug("%s still unavailable, as it was before the restart; not news again", entity_id)
        self._save_offline()

    def _gone(self, entity_id: str, now: float) -> str | None:
        """Return why a configured entity is no longer there to watch, or None while it is.

        Removed from Home Assistant, disabled, or left behind by an integration that is running but no longer provides
        it (Home Assistant keeps its last state, marked restored). An integration that failed to start is different:
        its entities are unavailable, which is an outage.
        """
        registry = er.async_get(self.hass).async_get(entity_id)
        state = self.hass.states.get(entity_id)
        if registry is not None and registry.disabled_by:
            return "disabled"
        if state is None:
            return "removed from Home Assistant" if registry is None else None
        if state.attributes.get("restored") and registry is not None and now - state.last_changed.timestamp() >= c.MISSING_GRACE_S:
            # A device that was unreachable when Home Assistant started looks the same at first: until it has had time
            # to come back, it is an outage, told after an hour in an empty house.
            config_entry = self.hass.config_entries.async_get_entry(registry.config_entry_id) if registry.config_entry_id else None
            if config_entry is None or config_entry.state == ConfigEntryState.LOADED:
                return "no longer provided by its integration"
        return None

    def _check_missing(self, now: float) -> None:
        """Find configured entities Home Assistant no longer has, forget their outages, and keep the repair up to date."""
        self._missing_checked = now
        missing = {e: why for e in self.meta if (why := self._gone(e, now))}
        for entity_id in missing:
            if self.offline.back(entity_id):
                self._save_offline()
        for entity_id in set(self.missing) - set(missing):
            # Back after all (an integration that set up late, MQTT discovery): watched again, offline if unavailable.
            state = self.hass.states.get(entity_id)
            if self.meta.get(entity_id, {}).get("role") in ent.SENSING_ROLES and state is not None and state.state == STATE_UNAVAILABLE:
                self.offline.went_offline(entity_id, now)
                self._save_offline()
        if missing != self.missing:
            if missing:
                _LOGGER.warning("SIEM's settings name entities Home Assistant no longer has; they are ignored: %s", ", ".join(f"{e} ({why})" for e, why in missing.items()))
            self.missing = missing
        issue_id = f"missing_entities_{self.entry.entry_id}"
        if missing:
            listing = "\n".join(f"- `{e}`: {why}" for e, why in sorted(missing.items()))
            ir.async_create_issue(
                self.hass, c.DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING, translation_key="missing_entities",
                translation_placeholders={"entities": listing},
            )
        else:
            ir.async_delete_issue(self.hass, c.DOMAIN, issue_id)

    def _save_offline(self) -> None:
        """Keep the outages across restarts."""
        state = self.offline.as_dict()
        if state != self.store.offline:
            self.store.offline = state
            self.store.async_schedule_save()

    def sensor_health(self) -> dict[str, list[str]]:
        """Return the sensors unavailable now, with when they went, and the configured entities that are gone; for the digest."""

        def when(since: float) -> str:
            local = dt_util.as_local(dt_util.utc_from_timestamp(since))
            return f"{local:%b} {local.day}, {local:%H:%M}"

        unavailable = [f"{self.entity_name(e)} (since {when(since)})" for e, since in self.offline.offline(self.now())]
        return {"unavailable": unavailable, "missing": sorted(self.missing)}

    async def async_stop(self) -> None:
        """Drop every subscription, keep an open incident to carry on with after the restart, and flush the store."""
        for unsub in filter(None, [*self._unsubs, self._state_unsub, self._alarm_timer]):
            unsub()
        self._unsubs, self._state_unsub, self._alarm_timer = [], None, None
        now = self.now()
        self._announce(self.engine.evaluate(now))
        self.store.engine = self.engine.snapshot(now)
        self.store.suspicion = self.suspicion.as_dict()
        self.store.house_mode = self.modes.as_dict()
        self.store.offline = self.offline.as_dict()
        await self.store.async_save()

    def _subscribe(self) -> None:
        # Cameras are only used for snapshots; their state churns with every token refresh.
        watched = {e for e, m in self.meta.items() if m.get("role") != ent.ROLE_CAMERA} | set(self.residents.trackers)
        if self._state_unsub:
            self._state_unsub()
        self._state_unsub = async_track_state_change_event(self.hass, sorted(watched), self._on_state) if watched else None

    def _refresh_residents(self) -> None:
        attrs = {p: state.attributes for p in self.house.get(c.CONF_RESIDENTS) or [] if (state := self.hass.states.get(p))}
        self.residents = ent.expand_residents(attrs)

    def _refresh_lcm_slots(self) -> None:
        attrs = {e: state.attributes for e in self.house_list(c.CONF_LCM_EVENTS) if (state := self.hass.states.get(e))}
        self.lcm_slots = lcm_slots_from_attributes(attrs)

    def _refresh_mode(self, now: float) -> None:
        local = dt_util.now().time()
        start = _parse_time(self.house.get(c.CONF_NIGHT_START), c.DEFAULT_NIGHT_START)
        end = _parse_time(self.house.get(c.CONF_NIGHT_END), c.DEFAULT_NIGHT_END)
        self.night_window = start <= local < end if start <= end else local >= start or local < end
        # The household is in bed while any bedtime source picked says so: the panel armed night, or the bedtime sensor
        # on. The night window stands in when neither is picked, or for a source that is unavailable; it never adds to
        # a source that can tell. Who is home decides how much that counts: see HouseModeMachine.night.
        sources = [(c.CONF_ALARM_PANEL, self._panel_asleep), (c.CONF_ASLEEP_SENSOR, self._sensor_asleep)]
        picked = [self.night_window if asleep is None else asleep for key, asleep in sources if self.house.get(key)]
        self.modes.set_in_bed(any(picked) if picked else self.night_window)
        self.modes.set_night_window(self.night_window)
        if self.modes.leaving and any((s := self.hass.states.get(e)) is not None and s.state == STATE_ON for e in self._inside_sources):
            # A presence sensor that is still on: someone is inside, asleep or sitting still.
            self._note_inside(now)
        self.house_mode = self.modes.mode(now)
        self.night = self.modes.night(now)
        if self.house_mode != MODE_VACANT:
            empty_since = None
        elif self._empty_since is not None:
            empty_since = self._empty_since
        elif self._starting:
            # Vacant at start with no time stored: it emptied while Home Assistant was down, or before SIEM kept the
            # time. Taking the start would leave out every sensor already dead at boot, whose outage began a little
            # earlier, as Home Assistant loaded it.
            empty_since = self.modes.emptied_at(now)
        else:
            empty_since = now
        self._starting = False
        if empty_since != self._empty_since:
            self._empty_since = self.store.empty_since = empty_since
            self.store.async_schedule_save()
        if note := self.modes.note:
            self.modes.note = None
            self._mode_note = note
            _LOGGER.debug("Guest mode from someone let in no longer held: %s", note)
        self._save_modes()

    def _save_modes(self) -> None:
        """Keep whoever was let in and the guest clock across restarts; activity and lingers ride along with them."""
        state = self.modes.as_dict()
        key = {k: v for k, v in state.items() if k not in ("last_activity", "last_home_seen", "last_guest_seen")}
        if key != self._saved_modes:
            self._saved_modes = key
            self.store.house_mode = state
            self.store.async_schedule_save()

    @property
    def asleep(self) -> bool:
        """Night with the family or guests home: they are in bed, and the order of events decides what counts."""
        return self.night and self.house_mode in OCCUPIED

    @property
    def house_text(self) -> str:
        """The house mode in words for alerts, and whether it is night."""
        return f"{self.house_mode} at night" if self.night else self.house_mode

    @property
    def scoring(self) -> str:
        """What decides the points, for the debug log: the house mode, by day or at night."""
        return f"{self.house_mode} mode at night" if self.night else f"{self.house_mode} mode"

    def _apply_panel(self, state: State | None) -> None:
        """Armed night means the household is in bed; pending or triggered keeps whatever it was; unavailable can't tell."""
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            self._panel_asleep = None
        elif state.state not in c.PANEL_KEEPS:
            self._panel_asleep = state.state == c.PANEL_ASLEEP

    def _apply_asleep_sensor(self, state: State | None) -> None:
        """On means the household is in bed, off that it is not; anything else can't tell."""
        self._sensor_asleep = state.state == STATE_ON if state is not None and state.state in (STATE_ON, STATE_OFF) else None

    def _update_presence(self, now: float) -> None:
        entities = list(self.house.get(c.CONF_RESIDENTS) or []) + self.residents.trackers + list(self.house.get(c.CONF_EXTRA_TRACKERS) or [])
        anyone = any((state := self.hass.states.get(e)) is not None and state.state == STATE_HOME for e in entities)
        self.modes.set_presence(anyone, now)
        guests = self.house.get(c.CONF_GUEST_TRACKERS) or []
        self.modes.set_guest_presence(any((state := self.hass.states.get(e)) is not None and state.state == STATE_HOME for e in guests), now)

    def _apply_calendar(self, state: State | None) -> None:
        if state is None or state.state != STATE_ON:
            self.modes.clear_calendar_event()
            return
        start = dt_util.parse_datetime(str(state.attributes.get("start_time", "")))
        end = dt_util.parse_datetime(str(state.attributes.get("end_time", "")))
        if start is None or end is None:
            return
        self.modes.set_calendar_event(state.attributes.get("message"), dt_util.as_utc(start).timestamp(), dt_util.as_utc(end).timestamp())

    def _apply_mode_sensors(self, now: float) -> None:
        """Any guest or service sensor on means that mode, the same as a Guest: or Service: event; anything else is off."""

        def any_on(field: str) -> bool:
            return any((state := self.hass.states.get(e)) is not None and state.state == STATE_ON for e in self.house_list(field))

        self.modes.set_mode_sensors(any_on(c.CONF_GUEST_SENSORS), any_on(c.CONF_SERVICE_SENSORS), now)

    def publish(self, now: float | None = None, force: bool = False) -> None:
        """Refresh the entities, subject to the rate limit unless forced."""
        now = self.now() if now is None else now
        score = self.engine.score(now)
        tier = self.engine.current.tier if self.engine.current else TIER_NONE
        if not force and not self.engine.should_publish(now, score, tier):
            return
        self.score, self.tier, self.top = score, tier, self.engine.top_contributors(now)
        self.async_set_updated_data(
            {
                "score": score,
                "tier": tier,
                "alarm_trigger": self.alarm_trigger,
                "mode": self.house_mode,
                "night": self.night,
                "night_window": self.night_window,
                "incident_id": self.incident_id,
            }
        )

    def _announce(self, events: list[IncidentEvent]) -> None:
        """Fire ``siem_incident`` for each lifecycle event, keeping closed incidents in the history."""
        for event in events:
            if event.kind == EVENT_CLOSED:
                self.store.add_incident(event.incident.as_dict())
                self._learn_from(event.incident)
            payload = {**self.alerts.incident_payload(event.incident), "kind": event.kind, "tier": event.tier, "previous_tier": event.previous_tier}
            self.hass.bus.async_fire(c.EVENT_INCIDENT, payload, context=self.alerts.context())
            light = {key: payload[key] for key in (c.ATTR_INCIDENT_ID, "tier", "previous_tier", "score", "room", "mode")}
            async_dispatcher_send(self.hass, c.SIGNAL_INCIDENT_EVENT, event.kind, light)

    def _learn_from(self, incident: Incident) -> None:
        """Remember a closed incident in the house suspicion, and turn down the chatty sensor that made it alone.

        Only an incident in an empty house or at night adds to the suspicion. Nobody has to label anything. An unlabelled incident that never reached alarm, mostly one sensor going off again
        and again, is that sensor being chatty: it adds nothing to the suspicion, and the sensor is turned down a little;
        weights drift back to 1.0 by themselves. Unless other kinds of sign in the last few days say it isn't alone: then
        it's someone coming back, and counts.
        """
        now = self.now()
        kinds = kinds_of(incident.rule_ids())
        watched = incident.mode == MODE_VACANT or incident.night
        sources = {k: v for k, v in incident.source_points().items() if "." in k}
        noisy = not incident.labels and incident.peak_tier != TIER_ALARM and bool(noisy_sources(sources, incident.source_counts()))
        shielded = watched and self.suspicion.level(now, exclude=kinds) >= DAMP_SHIELD
        explained = any(c.points < 0 for c in incident.contributions)
        dismissed = bool(set(incident.labels) - {LABEL_REAL})
        if watched and kinds and not explained and not dismissed and (shielded or not noisy):
            incident.suspicion_added = self.suspicion.add(kinds, now)
            self.store.suspicion = self.suspicion.as_dict()
            self.store.add_incident(incident.as_dict())
            _LOGGER.debug("Incident %s added to the house suspicion: %s, now %.0f", incident.id, incident.suspicion_added, self.suspicion.level(now))
        if not noisy or shielded:
            return
        if changes := damp_noise(self.engine.weights, sources, incident.source_counts()):
            _LOGGER.debug("Incident %s was mostly %s on its own; turned down: %s", incident.id, ", ".join(changes), changes)
            self.store.record_weight_changes(changes, self.now(), "noise", incident.id)

    def _process(self, now: float, force: bool = False, break_glass: str | None = None) -> None:
        """Advance the engine, publish, and announce transitions and alerts as events.

        A ``break_glass`` message goes out once the incident it escalated has been announced, ahead of its tier alerts.
        """
        self._refresh_mode(now)
        # Compared with what was last announced: a sensor report or a score may have refreshed the mode first.
        current = (self.house_mode, self.night, self.night_window)
        previous, self._processed = self._processed or current, current
        events = self.engine.evaluate(now)
        trigger = self._track_alarm(now)
        score = self.engine.score(now)
        self._announce(events)
        if break_glass:
            self.alerts.break_glass(break_glass)
        changed = previous != current
        if previous[0] != self.house_mode:
            _LOGGER.debug("House mode %s -> %s", previous[0], self.house_mode)
            self.alerts.house_mode_changed(previous[0], self._mode_note, while_down=self._mode_while_down)
            self._remember_announced()
        # Why someone let in stopped counting only explains the change it came with.
        self._mode_note, self._mode_while_down = None, False
        if previous[1] != self.night:
            _LOGGER.debug("Night %s (%s mode)", "starts" if self.night else "ends", self.house_mode)
        if changed:
            # Published as a sensor only; acting on it, or not, is up to the user's own automations.
            self.recommended_arm = recommend_arm_mode(self.house_mode, self.night_window)
        self.publish(now, force=force or bool(events) or changed or trigger)
        incident = self.engine.current
        renotify = incident is not None and incident.tier == TIER_VERIFY and incident.notified_score and score >= 2 * incident.notified_score
        if events or renotify:
            self.create_task(self.alerts.async_handle(events, incident if renotify else None), "siem alerts")

    def _track_alarm(self, now: float) -> bool:
        """Turn the alarm trigger on once an incident has held the alarm tier for ALARM_GRACE_S, and off once it calms down.

        The minute is for a resident whose phone reports home a little after they walk in: their arrival explains the
        incident and the trigger stays off. It is not for the score, which decays a little in that minute: a door and
        then someone inside, at 83, is still a break-in at 79. Once on, the trigger stays on until the score is back
        below deter, not the moment it dips under alarm. Returns True when the trigger changed.
        """
        incident = self.engine.current
        live = self.engine.live_tier(now)
        if self.alarm_trigger:
            on = incident is not None and tier_rank(live) >= tier_rank(TIER_DETER) and not incident.explained_since(self._alarm_since)
        elif self._alarm_held:
            # The minute is up: the incident must still be at the alarm tier, and nobody must have explained it.
            on = incident is not None and incident.id == self._alarm_incident and incident.tier == TIER_ALARM
            on = on and not incident.explained_since(self._alarm_since)
        else:
            on = False
        if not on:
            self._alarm_held = False
            if live == TIER_ALARM and self._alarm_timer is None and not self.alarm_trigger:
                self._alarm_cause = self.cause
                self._alarm_since = now
                self._alarm_incident = incident.id if incident is not None else None
                self._alarm_timer = async_call_later(self.hass, c.ALARM_GRACE_S, self._alarm_due)
        previous, self.alarm_trigger = self.alarm_trigger, on
        return previous != self.alarm_trigger

    @callback
    def _alarm_due(self, _now: datetime) -> None:
        self._alarm_timer, self._alarm_held = None, True
        previous, self.cause = self.cause, self._alarm_cause
        try:
            self._process(self.now())
        finally:
            self.cause = previous

    def _score(
        self,
        rule_id: str,
        now: float,
        entity_id: str | None,
        room: str | None,
        detail: str,
        points: float | None = None,
        allow_open: bool = True,
        gated: bool = False,
        break_glass: str | None = None,
    ) -> bool:
        """Add ``rule_id`` to the incident; return False when it counted for nothing (held, 0 points, or weak alone).

        ``break_glass`` is the message to send once the incident it escalated has been announced.
        """
        self._refresh_mode(now)
        if not gated and (held := self._night_hold(rule_id, now)):
            self._skip(entity_id, rule_id, held)
            return False
        if (needs := CORROBORATING.get(rule_id)) is not None and not self.engine.open_with(needs, now):
            self._skip(entity_id, rule_id, "on its own it says nothing; it only adds to an incident that already has stronger signs")
            return False
        if rule_id in PROBING:
            self._return_visit(rule_id, now, points)
        contribution = self.engine.add(
            rule_id, mode=self.house_mode, night=self.night, now=now, entity_id=entity_id, room=room, detail=detail, points=points, allow_open=allow_open
        )
        if contribution is None:
            base = self.rules[rule_id].points_for(self.house_mode, self.night) if points is None else points
            why = self.engine.skipped or (f"{self.scoring} gives it 0 points" if base <= 0 else "a weak source alone can't open an incident")
            self._skip(entity_id, rule_id, why)
            return False
        if rule_id == "exterior_door_opened":
            self._entry_at = now
        _LOGGER.debug("%s scored %s %+.1f (%s)", entity_id or "house", rule_id, contribution.points, detail)
        # An entity new to the incident is published now, not after the rate limit, so the incident's entities are current.
        earlier = self.engine.current.contributions[:-1] if self.engine.current else []
        self._process(now, force=entity_id is not None and all(c.entity_id != entity_id for c in earlier), break_glass=break_glass)
        return True

    def _return_visit(self, rule_id: str, now: float, points: float | None) -> None:
        """Score return_visit with ``rule_id`` when the last few days already had incidents in an empty house or at night.

        Each visit on its own may have been a verify or less; coming back is casing the house. It scores the house
        suspicion, up to the rule's points: the more, and the more varied, the visits, the more it adds.
        """
        base = self.rules[rule_id].points_for(self.house_mode, self.night) if points is None else points
        cap = self.rules["return_visit"].points_for(self.house_mode, self.night)
        if base <= 0 or cap <= 0 or (self.house_mode != MODE_VACANT and not self.night):
            return
        if self.engine.open_with(("return_visit",), now):
            return
        level = self.suspicion.level(now)
        if level < SUSPICION_MIN:
            return
        kinds = ", ".join(k for k, v in sorted(self.suspicion.levels(now).items(), key=lambda kv: -kv[1]) if v >= 1)
        detail = f"the last few days: {kinds} (suspicion {level:.0f})"
        self.engine.add("return_visit", mode=self.house_mode, night=self.night, now=now, detail=detail, points=min(cap, level))

    def _skip(self, entity_id: str | None, rule_id: str | None, why: str) -> None:
        """Say at debug level why something SIEM looked at scored nothing."""
        _LOGGER.debug("%s not scored%s: %s", entity_id or "house", f" as {rule_id}" if rule_id else "", why)

    def _night_hold(self, rule_id: str, now: float) -> str | None:
        """Return why ``rule_id`` doesn't count now, or None when it does; only night with someone home holds anything back.

        With whoever is home in bed (the family or guests) the order of events tells one of them from an intruder:
        one of them is up inside before a door opens, while an intruder is outside first, or nothing moves before
        it. A door or gate that opens soon after someone moved inside is someone going out, and the doors and the
        yard are theirs while they are out there; the same goes for a resident or guest who just arrived or
        someone just let in. Inside counts only right after an entry that counted: the intruder moving in.
        """
        if not self.asleep:
            return None
        tag = self.rules[rule_id].tag
        if tag == TAG_INTERIOR:
            return None if now - self._entry_at <= c.NIGHT_AFTER_ENTRY_S else "night, and the inside only counts right after an entry"
        if tag != TAG_EXTERIOR:
            return None
        expected = max(self._last_arrival, self._last_let_in) + c.NIGHT_EXPECTED_S
        if now < max(self._family_out_until, expected):
            if now >= self._family_out_until:
                # The doors are theirs because someone just came home or was let in: that is when it began.
                self._family_out_since = expected - c.NIGHT_EXPECTED_S
            # Their own signs out there keep the doors and yard theirs, but never longer than NIGHT_HOLD_MAX_S from when it
            # began: whatever keeps happening after that is counted, so an intruder can't hide behind one of them going out.
            self._family_out_until = max(self._family_out_until, min(now + c.NIGHT_FAMILY_OUTSIDE_S, self._family_out_since + c.NIGHT_HOLD_MAX_S))
            return "night, and the doors and yard are the household's: someone went out, came home or was let in"
        inside_first = self._someone_up(now)
        if inside_first and rule_id in ("exterior_door_opened", "gate_opened"):
            self._family_out_since = now
            self._family_out_until = now + c.NIGHT_FAMILY_OUTSIDE_S
            return "night, and someone was up inside first: someone going out"
        # A Wi-Fi motion sensor at a door also sees someone walking past it inside.
        if inside_first and rule_id == "door_csi_motion":
            return "night, and someone is up inside, which the sensor also sees"
        return None

    def _someone_up(self, now: float) -> bool:
        """Return True when someone was moving inside in the last two minutes, or still is."""
        if now - self._last_inside <= c.NIGHT_INSIDE_FIRST_S:
            return True
        states = (self.hass.states.get(e) for e in self._inside_sources)
        return any(s is not None and s.state == STATE_ON and now - s.last_changed.timestamp() <= c.NIGHT_UP_S for s in states)

    def _score_once(self, rule_id: str, key: str, now: float, entity_id: str, room: str | None, detail: str) -> None:
        """Let the same entity (or room) score a rule once per cooldown: contact bounce, groups of bulbs.

        Only a score that counted starts the cooldown: a door held at night or worth 0 in service mode leaves the next
        opening free to count.
        """
        if now - self._cooldown.get((rule_id, key), -1e12) < c.COOLDOWN_S:
            self._skip(entity_id, rule_id, f"already counted in the last {c.COOLDOWN_S // 60} minutes")
        elif self._score(rule_id, now, entity_id, room, detail):
            self._cooldown[(rule_id, key)] = now

    def _commanded_within(self, key: str | None, now: float, window_s: float) -> bool:
        return key is not None and now - self._commanded.get(key, -1e12) < window_s

    def _names(self, entity_id: str, state: State | None = None) -> list[str | None]:
        """Return every name an entity goes by: its id, its name and its device's, so "Kitchen Fridge" > "Power" reads."""
        names: list[str | None] = [entity_id, state.name if state else None]
        if (entry := er.async_get(self.hass).async_get(entity_id)) is not None:
            names += [entry.name, entry.original_name]
            if entry.device_id and (device := dr.async_get(self.hass).async_get(entry.device_id)):
                names += [device.name_by_user, device.name]
        return names

    def _device_of(self, entity_id: str) -> str | None:
        """Return the device an entity belongs to, if any."""
        entry = er.async_get(self.hass).async_get(entity_id)
        return entry.device_id if entry is not None else None

    def _room_of(self, entity_id: str) -> str | None:
        """Return the configured room (an area) an entity or its device sits in."""
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        area = entry.area_id
        if area is None and entry.device_id and (device := dr.async_get(self.hass).async_get(entry.device_id)):
            area = device.area_id
        return area if area in self.rooms else None

    @callback
    @_safe
    def _on_call_service(self, event: Event) -> None:
        """Remember what Home Assistant is about to change, so the change is not taken for a person.

        Every service call announces its context here before it runs: automations on any trigger, scripts, the app,
        voice assistants, HomeKit Bridge, other integrations and the API.
        """
        data = event.data
        domain, service = data.get(ATTR_DOMAIN), data.get(ATTR_SERVICE)
        if (domain, service) in c.READ_ONLY_SERVICES:
            return
        now = self.now()
        self.caused.add(event.context.id, now)
        target = data.get(ATTR_SERVICE_DATA) or {}
        entities, rooms = _ids(target.get(ATTR_ENTITY_ID)), set(_ids(target.get(ATTR_AREA_ID))) & set(self.rooms)
        touched = {e for e in entities if e != ENTITY_MATCH_ALL}
        if ENTITY_MATCH_ALL in entities:
            rooms |= set(self.rooms)
            touched |= set(self.meta)
        if any(target.get(key) for key in (ATTR_AREA_ID, ATTR_DEVICE_ID, ATTR_FLOOR_ID, ATTR_LABEL_ID)):
            # An area, device, floor or label names no entity, but a light it switches can still report late on its own.
            try:
                touched |= async_extract_referenced_entity_ids(self.hass, TargetSelection(target)).indirectly_referenced
            except Exception:  # A target Home Assistant itself would refuse must not cost the letting in below.
                _LOGGER.debug("Could not resolve the target of %s.%s: %s", domain, service, target, exc_info=True)
        # A light group or a scene names its members in its own entity_id attribute; they report with their own context.
        for entity_id in list(touched):
            if (state := self.hass.states.get(entity_id)) is not None and isinstance(members := state.attributes.get(ATTR_ENTITY_ID), (list, tuple)):
                touched |= {m for m in members if isinstance(m, str)}
        for entity_id in touched:
            if entity_id in self.meta:
                self._commanded[entity_id] = now
            if room := self._room_of(entity_id):
                rooms.add(room)
        devices = dr.async_get(self.hass)
        for device_id in _ids(target.get(ATTR_DEVICE_ID)):
            if (device := devices.async_get(device_id)) and device.area_id in self.rooms:
                rooms.add(device.area_id)
        for room in rooms:
            self._commanded[room] = now
            if domain == "cover":
                # Blinds moving set off motion sensors, and change the light a camera sees.
                self._commanded[f"cover:{room}"] = now
        if opened := self._opened_by(domain, service, entities):
            self._let_in(now, f"{self.entity_name(opened)} opened from Home Assistant", from_outside=opened in self.house_list(c.CONF_LOCKS))

    def _opened_by(self, domain: Any, service: Any, entities: list[str]) -> str | None:
        """Return the configured lock, or the garage door, gate or door cover, a service call is opening.

        Home Assistant unlocking the door or opening the garage (from the app, a voice assistant, Apple Home or an
        automation) is someone being let in, like a code at the keypad. The door's own contact sensor reports the
        opening with no trace of the command, so this is where it is recognised.
        """
        locks = self.house.get(c.CONF_LOCKS) or []
        for entity_id in entities:
            state = self.hass.states.get(entity_id)
            if domain == "lock" and service in ("unlock", "open") and entity_id in locks:
                return entity_id
            entry_cover = domain == "cover" and state is not None and state.attributes.get("device_class") in c.ENTRY_COVER_CLASSES
            if entry_cover and (service == "open_cover" or (service == "toggle" and state.state in ("closed", "closing"))):
                return entity_id
        return None

    @callback
    @_safe
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        entity_id, old, new = event.data["entity_id"], event.data["old_state"], event.data["new_state"]
        now = self.now()
        if new is None:
            # Removed for good, or its integration reloading: the missing check tells which. A removed entity is left
            # out at once; a sensor that was down through a reload is still down, and keeps its outage.
            if entity_id in self.meta:
                self._check_missing(now)
            return
        meta = self.meta.get(entity_id) or ({"role": ent.ROLE_TRACKER} if entity_id in self.residents.trackers else None)
        if meta is None:
            return
        role, room = meta.get("role"), meta.get("room")
        if role in (ent.ROLE_GUEST_SENSOR, ent.ROLE_SERVICE_SENSOR):
            # Read whatever their state: one that is unavailable stops counting, so the house is watched again.
            self._apply_mode_sensors(now)
            self._process(now)
            return
        if role in (ent.ROLE_PANEL, ent.ROLE_ASLEEP):
            # Bedtime sources, read whatever their state, unavailable included.
            (self._apply_panel if role == ent.ROLE_PANEL else self._apply_asleep_sensor)(new)
            self._process(now)
            return
        if new.state == STATE_UNAVAILABLE:
            # Scored from the tick once it has lasted OFFLINE_GRACE_S, so a reload or restart passes quietly.
            if entity_id in self.missing:
                # A restored placeholder replaced by the real entity, unavailable: no longer gone, but offline.
                self._check_missing(now)
            elif (old is None or old.state != STATE_UNAVAILABLE) and role in ent.SENSING_ROLES:
                # Going unavailable, or coming back unavailable after its integration reloaded.
                if self.offline.went_offline(entity_id, now):
                    self._save_offline()
                _LOGGER.debug("%s unavailable; counts as offline if it lasts %d minutes", entity_id, c.OFFLINE_GRACE_S // 60)
            return
        if self.offline.back(entity_id):
            self._save_offline()
        if entity_id in self.missing:
            # Back after all: an integration providing it again, or it was enabled.
            self._check_missing(now)
        if new.state == STATE_UNKNOWN:
            return
        if role == ent.ROLE_PERSON:
            attrs = ("device_trackers", "user_id")
            if old is None or any(old.attributes.get(a) != new.attributes.get(a) for a in attrs):
                self._refresh_residents()
                self._subscribe()
            self._on_arrival(old, new, now)
            return
        if role in (ent.ROLE_TRACKER, ent.ROLE_GUEST_TRACKER):
            self._on_arrival(old, new, now, guest=role == ent.ROLE_GUEST_TRACKER)
            return
        if role == ent.ROLE_CALENDAR:
            self._apply_calendar(new)
            self._process(now)
            return
        if role == ent.ROLE_LCM_EVENT:
            self._on_lcm_event(old, new, now)
            return
        if role in (ent.ROLE_LOAD, ent.ROLE_AUTOMATED_LOAD):
            if self.residual is not None:
                self._on_load(now)
            return
        ctx = event.context
        # Users only matter for this: anything Home Assistant did (an automation, a script, a person in the app, a voice
        # assistant, HomeKit Bridge, Presence Simulation) is not evidence. What is left physically happened.
        physical = is_physical(parent_id=ctx.parent_id, user_id=ctx.user_id, context_id=ctx.id, caused=self.caused, now=now)
        if role == ent.ROLE_LOCK:
            # Locking and unlocking by hand are scored from the lock's notifications. An unlock Home Assistant made
            # (through an area or device target the service call did not name) lets someone in.
            if not physical and new.state == LockState.UNLOCKED and _known(old) and old.state != LockState.UNLOCKED:
                self._let_in(now, f"{new.name} opened from Home Assistant", from_outside=True)
            return
        if not physical:
            if _turned_on(old, new):
                self._skip(entity_id, None, "Home Assistant made the change")
            return
        self._refresh_mode(now)
        outdoors = room in self.outdoor_rooms
        if role == ent.ROLE_OCCUPANCY and not outdoors and _turned_on(old, new) and self._commanded_within(f"cover:{room}", now, c.COMMANDED_COVER_S):
            self._skip(entity_id, "interior_occupied", "Home Assistant moved blinds or shades in the room moments ago")
            return
        if not outdoors and role in (ent.ROLE_INTERIOR_DOOR, ent.ROLE_LIGHT, ent.ROLE_OCCUPANCY) and _turned_on(old, new):
            # Someone up and about inside, for the night. A weak source may be the dog; a light may be a slow report
            # of something Home Assistant switched.
            weak = role == ent.ROLE_OCCUPANCY and ent.effective_strength(meta) == STRENGTH_WEAK
            if not weak and not (role == ent.ROLE_LIGHT and self._commanded_within(entity_id, now, c.COMMANDED_LIGHT_S)):
                self._last_inside = now
                self._note_inside(now)
        if role == ent.ROLE_OCCUPANCY and _turned_on(old, new):
            if outdoors:
                self._on_outside(entity_id, ent.effective_strength(meta), room, now, "seen" if meta.get("person_detector") else "motion")
            else:
                self._on_occupancy(entity_id, meta, room, now)
        elif role == ent.ROLE_PERIMETER and _turned_on(old, new):
            self.modes.note_activity(now)
            self._contact_last_on[entity_id] = now
            self._on_door_opened(entity_id, new, now)
            self._score_once("gate_opened" if meta.get("gate") else "exterior_door_opened", entity_id, now, entity_id, room, "opened")
        elif role == ent.ROLE_INTERIOR_DOOR and _turned_on(old, new):
            if outdoors:
                self._on_outdoor_contact(entity_id, new, room, now)
                return
            self.modes.note_activity(now)
            self._score_once("interior_door_opened", entity_id, now, entity_id, room, "opened")
        elif role == ent.ROLE_LIGHT and _turned_on(old, new):
            # A light Home Assistant was just told to switch can report after its command's context has expired.
            if self._commanded_within(entity_id, now, c.COMMANDED_LIGHT_S):
                self._skip(entity_id, "light_physical", "Home Assistant switched it moments ago")
                return
            # Outdoors, a light that turns itself on is a motion floodlight: someone is outside.
            if outdoors:
                self._on_outside(entity_id, STRENGTH_MEDIUM, room, now, "light on")
                return
            # One switch can turn on a whole group of bulbs, so lights count once per room.
            self.modes.note_activity(now)
            self._score_once("light_physical", room or entity_id, now, entity_id, room, "switched on")
        elif role == ent.ROLE_POWER and _crossed_up(old, new, float(meta.get("threshold", c.DEFAULT_POWER_THRESHOLD))):
            # A power reading has no context of its own: an appliance Home Assistant just switched on in the same
            # room (its smart plug, a TV through its integration) draws power a little later.
            if outdoors or self._commanded_within(room, now, c.COMMANDED_POWER_S):
                self._skip(entity_id, "appliance_on", "outdoor power isn't used" if outdoors else "Home Assistant switched something in the room moments ago")
                return
            # A fridge's compressor or a water heater keeping its tank hot: not a person, and not activity either.
            if ent.runs_on_its_own(*self._names(entity_id, new)):
                self._skip(entity_id, "appliance_on", "its name reads as something that switches itself on, like a fridge or a water heater")
                return
            self.modes.note_activity(now)
            self._note_inside(now)
            self._score_once("appliance_on", entity_id, now, entity_id, room, f"{new.state} W")
        elif role == ent.ROLE_WATER and _crossed_up(old, new, float(meta.get("threshold", c.DEFAULT_WATER_THRESHOLD))):
            self.modes.note_activity(now)
            self._note_inside(now)
            self._score_once("water_flow", entity_id, now, entity_id, room, f"flow {new.state}")
        elif role == ent.ROLE_CSI and _turned_on(old, new):
            contact = (self.house.get(c.CONF_CSI_MAP) or {}).get(entity_id)
            contact_state = self.hass.states.get(contact) if contact else None
            recently = contact and now - self._contact_last_on.get(contact, -1e12) <= c.CSI_CONTACT_WINDOW_S
            if not recently and not (contact_state and contact_state.state == STATE_ON):
                self._score_once("door_csi_motion", entity_id, now, entity_id, room, f"{self.entity_name(contact) if contact else 'no door'} stayed closed")
            else:
                self._skip(entity_id, "door_csi_motion", "its door is open or just opened")

    def _on_occupancy(self, entity_id: str, meta: dict[str, Any], room: str | None, now: float) -> None:
        base = self.rules["interior_occupied"].points_for(self.house_mode, self.night)
        if base <= 0:
            self._skip(entity_id, "interior_occupied", f"{self.scoring} gives it 0 points")
            return
        if held := self._night_hold("interior_occupied", now):
            self._skip(entity_id, "interior_occupied", held)
            return
        result = self.occupancy.observe(room or entity_id, entity_id, ent.effective_strength(meta), now, base, source=self._device_of(entity_id))
        if result.points <= 0:
            self._skip(entity_id, "interior_occupied", "the room already counted in the last 5 minutes")
            return
        if result.weak_alone and not self.engine.open_with(INSIDE_EVIDENCE, now):
            # The dog, or the dishwasher a sound sensor hears: it only adds to an incident a door or someone seen began.
            self.occupancy.withdraw(room or entity_id, result.points)
            self._skip(entity_id, "interior_occupied", "a weak source only adds to an incident where someone may already be inside")
            return
        source = "person detected" if meta.get("person_detector") else f"{result.strength} source"
        detail = source + (", corroborated" if result.corroborated else "")
        if not self._score("interior_occupied", now, entity_id, room, detail, points=result.points, gated=True):
            # Nothing counted (the dog alone, with no incident to add to): the room's credit is still there to give.
            self.occupancy.withdraw(room or entity_id, result.points)

    def _on_outside(self, entity_id: str, strength: str, room: str | None, now: float, what: str) -> None:
        """Credit "someone is outside" once per window for the whole outdoors, at its strongest source."""
        base = self.rules["exterior_occupied"].points_for(self.house_mode, self.night)
        if base <= 0:
            self._skip(entity_id, "exterior_occupied", f"{self.scoring} gives it 0 points")
            return
        if held := self._night_hold("exterior_occupied", now):
            self._skip(entity_id, "exterior_occupied", held)
            return
        result = self.outside.observe("outside", entity_id, strength, now, base, source=self._device_of(entity_id))
        if result.points <= 0:
            self._skip(entity_id, "exterior_occupied", f"outside already counted in the last {c.OUTSIDE_WINDOW_S // 60} minutes")
            return
        detail = what + (", corroborated" if result.corroborated else "")
        if not self._score("exterior_occupied", now, entity_id, room, detail, points=result.points, allow_open=not result.weak_alone, gated=True):
            self.outside.withdraw("outside", result.points)

    def _on_outdoor_contact(self, entity_id: str, state: State, room: str | None, now: float) -> None:
        """Something outside the house was opened: the mailbox is someone outside, a shed or storage box more than that.

        The mail carrier opens the mailbox once a day, so in an empty house its first opening of the day outside the night
        window counts for nothing; any other opening is someone outside, like a camera seeing them. A shed or storage
        box opening is someone in the yard going through your things.
        """
        if ent.is_mailbox(entity_id, state.name):
            today = dt_util.now().date()
            if self.house_mode == MODE_VACANT and not self.night_window and self._mail_day.get(entity_id) != today:
                self._mail_day[entity_id] = today
                self._skip(entity_id, "exterior_occupied", "the mailbox's first opening of the day: the mail carrier")
                return
            self._on_outside(entity_id, STRENGTH_MEDIUM, room, now, "mailbox opened")
            return
        self.modes.note_activity(now)
        self._score_once("outbuilding_opened", entity_id, now, entity_id, room, "opened")

    def _on_load(self, now: float) -> None:
        load = _number(self.hass.states.get(self.house[c.CONF_LOAD]))
        if load is None or self.residual is None:
            return
        automated = sum(_number(self.hass.states.get(e)) or 0.0 for e in self.house.get(c.CONF_AUTOMATED_LOADS) or [])
        if self.residual.update(load, automated, now):
            self._score("load_residual", now, self.house[c.CONF_LOAD], None, f"residual {self.residual.residual:.0f} W")

    def _on_arrival(self, old: State | None, new: State, now: float, guest: bool = False) -> None:
        if old is not None and old.state == STATE_HOME and new.state != STATE_HOME and _known(new):
            self._left_home[new.entity_id] = now
        self._update_presence(now)
        # A person and its tracker arrive together; the suppressor applies once per arrival. A phone can report home a
        # little after its owner walked in (a guest's Wi-Fi tracker usually does), so the arrival explains whatever was
        # scored in the minutes before it, a guest's as much as a resident's.
        if self._arrived(old, new, now, guest) and now - self._last_arrival >= 60:
            self._last_arrival = now
            rule = "guest_arrival" if guest else "family_arrival"
            _LOGGER.debug("%s arrived home (%s)", new.entity_id, rule)
            self.engine.suppress(rule, SUPPRESSOR_FAMILY_ARRIVAL, now=now, detail=f"{new.name} arrived home", explain_s=c.ARRIVAL_EXPLAINS_S)
        self._process(now)

    def _arrived(self, old: State | None, new: State, now: float, guest: bool) -> bool:
        """Return True for someone really coming home, not a phone that dropped off the Wi-Fi and rejoined.

        They must have been away a while: a tracker back from unavailable, or one that left moments ago, is a phone
        dropping out. So is a resident's tracker whose person never left (another of their trackers kept them home),
        and a guest's phone while someone let in is inside.
        """
        if new.state != STATE_HOME or not _known(old) or old.state == STATE_HOME:
            return False
        # Away since it last left home, not since its last zone change: a phone crossing a "Neighborhood" zone on the way
        # home was still away the whole drive.
        if now - self._left_home.get(new.entity_id, old.last_changed.timestamp()) < c.ARRIVAL_AWAY_S:
            why = f"back within {c.ARRIVAL_AWAY_S // 60} minutes of leaving, a tracker dropping out"
        elif guest and self.modes.guests_inside:
            why = "someone let in is already inside"
        elif (owner := self.residents.owners.get(new.entity_id)) and (person := self.hass.states.get(owner)) and person.state == STATE_HOME:
            why = f"{person.name} never left"
        else:
            return True
        _LOGGER.debug("%s home again, not an arrival: %s", new.entity_id, why)
        return False

    def _on_door_opened(self, entity_id: str, state: State, now: float) -> None:
        """An exterior door that opens while guests let in are inside: them coming in, or perhaps everyone leaving.

        Windows and gates aren't ways in or out of the house, and the garage door only when people leave through it.
        """
        if not self.modes.guests_inside:
            return
        kind = ent.opening_kind(state.attributes.get("device_class"), entity_id, state.name)
        if kind in (ent.OPENING_WINDOW, ent.OPENING_GATE) or (kind == ent.OPENING_GARAGE and not self.house.get(c.CONF_GARAGE_EXIT)):
            return
        what = self.modes.door_opened(now)
        if what == DOOR_ENTRY:
            _LOGGER.debug("%s opened: whoever was let in coming in", entity_id)
        elif what == DOOR_EXIT:
            _LOGGER.debug("%s opened: guest mode ends in %d minutes unless someone moves inside", entity_id, GUEST_LEFT_S // 60)

    def _note_inside(self, now: float) -> None:
        """Someone moved inside: after a door opened, not everyone left."""
        if self.modes.someone_inside(now):
            _LOGGER.debug("Someone is still inside after the door opened: guest mode holds")

    def _let_in(self, now: float, detail: str, person: str | None = None, from_outside: bool = False) -> None:
        """Someone was let in: a code the lock accepted, or an unlock or garage door from Home Assistant.

        A lock opened for someone outside, with the family away, means a guest is inside until a door opens; anything
        else starts the guest clock.
        """
        self.modes.let_in(now, from_outside=from_outside)
        if from_outside and self.modes.guests_inside:
            _LOGGER.debug("Someone was let in: %s; guest mode holds until someone goes out", detail)
        else:
            _LOGGER.debug("Someone was let in: %s", detail)
        if now - self._last_let_in >= c.LET_IN_DEDUPE_S:
            self._last_let_in = now
            self.engine.suppress("let_in", SUPPRESSOR_LET_IN, now=now, detail=detail, person=person)
        elif person and self.engine.current is not None:
            self.engine.current.person = person
        self._process(now)

    def _on_lcm_event(self, old: State | None, new: State, now: float) -> None:
        self._refresh_lcm_slots()
        # A never-fired event entity is unknown, so unknown to a timestamp is a real use; unavailable to a
        # timestamp is the entity coming back after a restart or reload with its old value.
        if old is None or old.state in (new.state, STATE_UNAVAILABLE):
            return
        if pin_disabled(new.attributes.get("code_slot"), self.lcm_slots):
            # The lock's own event scores it as pin_not_allowed; a code switched off lets nobody in.
            _LOGGER.debug("%s: a switched-off code, so nobody was let in", new.entity_id)
            return
        self.modes.note_activity(now)
        if new.attributes.get("operation") == "lock":
            return
        name = str(new.attributes.get("name") or "unknown user")
        self._let_in(now, f"code used by {name}", person=name, from_outside=True)

    @callback
    @_safe
    def _on_zwave(self, event: Event) -> None:
        data = event.data
        if data.get("command_class_name") == "Notification":
            self._lock_event(self._lock_devices.get(str(data.get("device_id"))), data.get("event_label"), (data.get("parameters") or {}).get("userId"))

    @callback
    @_safe
    def _on_lcm_lock(self, event: Event) -> None:
        self._lock_event(event.data.get("entity_id"), event.data.get("action_text"), event.data.get("code_slot"))

    def _lock_event(self, lock: str | None, label: Any, slot: Any) -> None:
        """Score a lock event from either source once, and only for a configured lock."""
        locks = self.house.get(c.CONF_LOCKS) or []
        if lock is None and len(locks) == 1 and not self._lock_devices:
            lock = locks[0]
        if lock not in locks:
            return
        kind, slot = classify_lock_notification(label, slot)
        now = self.now()
        if kind is None:
            self._skip(lock, None, f"lock event {label!r} is not a hand unlock, a code or a lockout")
            return
        if now - self._lock_seen.get((lock, kind, slot), -1e12) < c.LOCK_EVENT_DEDUPE_S:
            return
        self._lock_seen[(lock, kind, slot)] = now
        self._refresh_lcm_slots()
        label = str(label or kind)
        if kind == KIND_MANUAL_UNLOCK:
            self.modes.note_activity(now)
            self._hand_unlock(now, lock, label)
        elif kind == KIND_KEYPAD_UNLOCK and pin_disabled(slot, self.lcm_slots):
            self._score("pin_not_allowed", now, lock, None, f"{label}, slot {slot} ({self.lcm_slots[slot].name})")
        elif kind == KIND_KEYPAD_UNLOCK:
            # The lock accepted the code, so whoever typed it was given it.
            self.modes.note_activity(now)
            known = self.lcm_slots.get(slot) if slot is not None else None
            self._let_in(now, f"code at {self.entity_name(lock)}" + (f", slot {slot}" if slot is not None else ""), person=known.name if known else None, from_outside=True)
        elif kind == KIND_KEYPAD_LOCKOUT:
            self._score("keypad_lockout", now, lock, None, label)

    def _hand_unlock(self, now: float, lock: str, label: str) -> None:
        """Break glass: a door opened with a key escalates at once, whatever else the score holds.

        Most locks report a key and the inside thumb-turn the same way, as a hand unlock. Someone up inside just before
        is someone turning it on their way out, and a resident or guest whose phone just came home, or someone just
        let in, is opening the door they were expected at: neither scores. Otherwise it is a key from outside: the
        incident goes straight to alarm in an empty house or at night with everyone in bed, and to deter with the family
        home and awake. Guest and service modes expect someone with a key, so it scores nothing there. It holds at its
        tier through the alarm grace, so a resident whose phone reports home a moment later still brings it down
        before the alarm trigger turns on.
        """
        self._refresh_mode(now)
        if self._someone_up(now):
            if self.asleep:
                # One of them, up inside, on the way out: they are still up, and the door after it is theirs.
                self._last_inside = now
            self._skip(lock, "manual_unlock", "someone was up inside just before: the thumb-turn, on the way out")
            return
        if now < max(self._last_arrival, self._last_let_in) + c.NIGHT_EXPECTED_S:
            self._skip(lock, "manual_unlock", "someone just came home or was let in: their key")
            return
        base = self.rules["manual_unlock"].points_for(self.house_mode, self.night)
        if base <= 0:
            self._skip(lock, "manual_unlock", f"{self.scoring} gives it 0 points")
            return
        tier = TIER_ALARM if self.house_mode == MODE_VACANT or self.asleep else TIER_DETER
        # Enough that the score is still at the tier when the alarm grace ends, as everything in it decays.
        held = decay(1.0, c.ALARM_GRACE_S, self.settings.half_life_min) * effective_weight(self.engine.weights, "manual_unlock", lock)
        needed = (self.settings.thresholds[tier] - self.engine.score_joined(now, now + c.ALARM_GRACE_S)) / held if held > 0 else 0.0
        points = max(base, math.ceil(needed + 0.5))
        message = f"{self.entity_name(lock)}: unlocked by hand with nobody up inside, most likely with a key ({label})"
        self._score("manual_unlock", now, lock, None, label, points=points, break_glass=message)

    @callback
    @_safe
    def _on_mobile_action(self, event: Event) -> None:
        action = str(event.data.get("action") or "")
        if action.startswith(c.MOBILE_ACTION_PREFIX):
            label, incident_id = action[len(c.MOBILE_ACTION_PREFIX) :].lower().split("|", 1)
            # The phone's app is logged in as someone; their person entity names them.
            user_id = event.context.user_id
            person = next((s for s in self.hass.states.async_all("person") if user_id and s.attributes.get("user_id") == user_id), None)
            self.label(label, incident_id, by=person.name if person else None)

    def _check_offline(self, now: float) -> None:
        """Score sensors that stayed unavailable past the grace period, and tell someone about long outages in an empty house.

        One sensor dropping out is usually a battery or the Wi-Fi, and stays below verify. Several going in the same
        incident, at once or a minute apart as a hub dies, count two thirds as much again, once: a verify, never more.
        A flaky sensor counts at most once an hour. An outage that began while the house was empty is told after an
        hour, as an outage alert, once per outage, restarts included; one that began while people were home is in the digest.
        """
        due = self.offline.due(now)
        if due:
            # One that is due may be gone for good rather than offline: take it out instead.
            self._check_missing(now)
            due = [e for e in due if e not in self.missing]
            self._save_offline()
        hubs, covered = self.offline.hubs_down(self._hub_groups(), now, c.HUB_GRACE_S)
        for hub in hubs:
            self._save_offline()
            entry = self.hass.config_entries.async_get_entry(hub)
            name = entry.title if entry is not None else hub
            out = len([e for e in self._hub_groups().get(hub, ()) if e in self.offline.since])
            self._score("hub_offline", now, None, None, f"{name}: {out} sensors unavailable")
        # Sensors on a hub that is down are the hub's outage, already counted.
        due = [e for e in due if e not in covered]
        if due:
            names = ", ".join(self.entity_name(e) for e in due)
            current = self.engine.current
            earlier = [x for x in current.contributions if x.rule_id == "sensor_offline" and x.points > 0] if current is not None and self.engine.open_with(("sensor_offline",), now) else []
            base = self.rules["sensor_offline"].points_for(self.house_mode, self.night)
            single = len(due) == 1
            entity_id, room = (due[0], self.meta.get(due[0], {}).get("room")) if single else (None, None)
            if len(earlier) >= 2:
                self._skip(entity_id, "sensor_offline", f"the open incident already counts sensors going offline ({names})")
            elif earlier:
                self._score("sensor_offline", now, entity_id, room, f"more sensors unavailable: {names}", points=base * OFFLINE_MORE_SHARE)
            elif single:
                self._score("sensor_offline", now, entity_id, room, "unavailable")
            else:
                self._score("sensor_offline", now, None, None, f"{len(due)} sensors unavailable: {names}", points=base * (1 + OFFLINE_MORE_SHARE))
        if self.house_mode != MODE_VACANT:
            return
        if stale := self.offline.stale(now, self._empty_since):
            self._save_offline()
            names = ", ".join(self.entity_name(e) for e in stale)
            self.alerts.outage(f"{names} unavailable for over an hour while the house is vacant")

    def _hub_groups(self) -> dict[str, list[str]]:
        """Return the watched sensors by the integration entry that provides them: a Zigbee or Z-Wave stick, a bridge."""
        registry = er.async_get(self.hass)
        groups: dict[str, list[str]] = {}
        for entity_id, meta in self.meta.items():
            if meta.get("role") not in ent.SENSING_ROLES or entity_id in self.missing:
                continue
            if (entry := registry.async_get(entity_id)) is not None and entry.config_entry_id:
                groups.setdefault(entry.config_entry_id, []).append(entity_id)
        return groups

    async def _tick(self, _now: datetime) -> None:
        try:
            now = self.now()
            self._update_presence(now)
            if self.residual is not None:
                self._on_load(now)
            if now - self._missing_checked >= c.MISSING_RECHECK_S:
                self._check_missing(now)
            self._check_offline(now)
            self._heal_weights(now)
            self._process(now)
            if self.digest.due(dt_util.now()):
                await self.digest.async_run()
        except Exception:
            _LOGGER.exception("Error in SIEM tick")

    def _heal_weights(self, now: float) -> None:
        """Once a day, move every weight back towards 1.0."""
        last = self.store.weights_healed
        if last is None or now < last:
            self.store.weights_healed = now
            self.store.async_schedule_save()
        elif now - last >= c.HEAL_EVERY_S:
            heal(self.engine.weights, (now - last) / 86400)
            self.store.weights_healed = now
            self.store.async_schedule_save()

    @property
    def label_url(self) -> str | None:
        """Return the URL chat buttons post labels to, preferring the address Home Assistant has on the network."""
        try:
            return webhook.async_generate_url(self.hass, self.store.label_webhook, prefer_external=False)
        except NoURLAvailableError:
            return None

    def label(self, label: str, incident_id: str | None = None, by: str | None = None) -> tuple[str, bool]:
        """Label an incident; false_alarm and real adjust the weights of its rules.

        The incident is the open one, a recent one, or one from the stored history, so a button pressed after a
        restart still lands. A label the incident already has changes nothing, so a button pressed twice counts once.
        Returns the incident's id and whether the label was new; announces a new one as a ``labelled`` incident event.
        """
        if label not in LABELS:
            raise ValueError(f"unknown label {label!r}")
        incident, stored = self.engine.find(incident_id), None
        if incident is None:
            stored = next((i for i in reversed(self.store.incidents) if incident_id in (None, i.get("id"))), None)
            if stored is None:
                raise LookupError("no incident to label")
            incident = Incident.from_dict(stored)
        if label in incident.labels:
            return incident.id, False
        if stored is None:
            incident, changes = self.engine.label(label, incident.id)
        else:
            incident.labels.append(label)
            changes = apply_label(self.engine.weights, top_sources(_stored_sources(stored)), label)
        self.store.record_weight_changes(changes, self.now(), label, incident.id)
        if label != LABEL_REAL and incident.suspicion_added and incident.closed:
            # It was nothing, or someone expected: what it added to the house suspicion is taken back.
            self.suspicion.remove(incident.suspicion_added, incident.closed, self.now())
            incident.suspicion_added = {}
            self.store.suspicion = self.suspicion.as_dict()
        if stored is not None:
            self.store.add_incident({**stored, "labels": list(incident.labels), "suspicion_added": dict(incident.suspicion_added)})
        elif incident.closed:
            self.store.add_incident(incident.as_dict())
        _LOGGER.info("Incident %s labelled %s%s; weights changed: %s", incident.id, label, f" by {by}" if by else "", changes)
        payload = {**self.alerts.incident_payload(incident), "kind": EVENT_LABELLED, "previous_tier": incident.tier, "label": label, "by": by}
        if stored is not None:
            payload["entities"] = list(stored.get("entities") or [])
        self.hass.bus.async_fire(c.EVENT_INCIDENT, payload, context=self.alerts.context())
        light = {key: payload[key] for key in (c.ATTR_INCIDENT_ID, "tier", "previous_tier", "score", "room", "mode", "label")}
        async_dispatcher_send(self.hass, c.SIGNAL_INCIDENT_EVENT, EVENT_LABELLED, light)
        self.publish(self.now(), force=True)
        return incident.id, True

    def set_house_mode(self, mode: str, context: Context | None = None) -> None:
        """Force a house mode, or return to automatic; the choice survives restarts.

        ``context`` is the action or the select change that asked for it, which the house mode is then written under.
        """
        previous = self.modes.override
        self.modes.set_override(mode)
        if self.modes.override != previous:
            # When it was forced, for the digest's reminder.
            self.store.override_since = dt_util.now().isoformat() if self.modes.override else None
        self.store.override = self.modes.override
        self.store.async_schedule_save()
        previous_cause, self.cause = self.cause, context or self.cause
        try:
            self._process(self.now())
            self.publish(self.now(), force=True)
        finally:
            self.cause = previous_cause

    async def async_reset_weights(self) -> None:
        """Return every rule weight to 1.0."""
        reset_weights(self.store.weights)
        await self.store.async_save()
        self.publish(self.now(), force=True)
