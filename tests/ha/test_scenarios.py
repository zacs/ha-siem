"""End-to-end scenarios: a whole house, real days, and what SIEM should make of them.

Each test tells a short story (a family evening, a mail carrier, a cleaner, a burglary) against a house built
the way Home Assistant would have it: areas, devices and entities in the registries, SIEM set up from them.
Changes come either physically (a device reporting, with a fresh context) or from Home Assistant (a service
call: an automation, the app, a voice assistant, HomeKit Bridge, Presence Simulation). The assertions are the
outcome a person would expect: no alert, a verify, a deter, an alarm, a break glass or an outage alert, and whether the
alarm trigger for the panel turned on.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, ServiceCall, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.siem.config_flow import build_entity_meta
from custom_components.siem.const import DOMAIN

from .conftest import RESIDENT, notifications, tick

INDOORS = {"living_room": "Living Room", "kitchen": "Kitchen", "bedroom": "Bedroom", "hallway": "Hallway", "garage": "Garage"}
OUTDOORS = {"front_porch": "Front Porch", "driveway": "Driveway", "backyard": "Backyard"}

# object id -> (area, device class, friendly name, initial state, SIEM room field)
ENTITIES: dict[str, tuple[str | None, str | None, str, str, str | None]] = {
    "binary_sensor.living_motion": ("living_room", "motion", "Living Room Motion", "off", "occupancy"),
    "light.living_ceiling": ("living_room", None, "Living Room Ceiling", "off", "lights"),
    "media_player.tv": ("living_room", None, "TV", "off", None),
    "sensor.tv_power": ("living_room", "power", "TV Power", "2", "power"),
    "binary_sensor.kitchen_presence": ("kitchen", "presence", "Kitchen Presence", "off", "occupancy"),
    # The same mmWave sensor's other radar: still targets, where the one above sees moving ones.
    "binary_sensor.kitchen_presence_still": ("kitchen", "presence", "Kitchen Presence Still", "off", "occupancy"),
    "binary_sensor.back_door": ("kitchen", "door", "Back Door", "off", "perimeter"),
    "binary_sensor.fridge_door": ("kitchen", "door", "Fridge Door", "off", "interior_doors"),
    "cover.kitchen_blinds": ("kitchen", "blind", "Kitchen Blinds", "open", None),
    "light.kitchen": ("kitchen", None, "Kitchen Light", "off", "lights"),
    "sensor.kettle_power": ("kitchen", "power", "Kettle Power", "0", "power"),
    "binary_sensor.bedroom_motion": ("bedroom", "motion", "Bedroom Motion", "off", "occupancy"),
    "binary_sensor.bedroom_window": ("bedroom", "window", "Bedroom Window", "off", "perimeter"),
    "binary_sensor.closet_door": ("bedroom", "door", "Closet Door", "off", "interior_doors"),
    "light.bedroom": ("bedroom", None, "Bedroom Light", "off", "lights"),
    "binary_sensor.hall_motion": ("hallway", "motion", "Hall Motion", "off", "occupancy"),
    "binary_sensor.front_door": ("hallway", "door", "Front Door", "off", "perimeter"),
    "light.hallway": ("hallway", None, "Hallway Light", "off", "lights"),
    "binary_sensor.garage_door": ("garage", "garage_door", "Garage Door", "off", "perimeter"),
    "binary_sensor.garage_motion": ("garage", "motion", "Garage Motion", "off", "occupancy"),
    "cover.garage": ("garage", "garage", "Garage Door Opener", "closed", None),
    "binary_sensor.porch_person": ("front_porch", "occupancy", "Doorbell Person", "off", "occupancy"),
    "binary_sensor.porch_motion": ("front_porch", "motion", "Doorbell Motion", "off", "occupancy"),
    "light.porch_flood": ("front_porch", None, "Porch Floodlight", "off", "lights"),
    "binary_sensor.mailbox": ("front_porch", "opening", "Mailbox", "off", "interior_doors"),
    "binary_sensor.stairs_storage": ("front_porch", "door", "Storage Box Under the Stairs", "off", "interior_doors"),
    "binary_sensor.driveway_motion": ("driveway", "motion", "Driveway Motion", "off", "occupancy"),
    "binary_sensor.backyard_motion": ("backyard", "motion", "Backyard Motion", "off", "occupancy"),
    "binary_sensor.backyard_person": ("backyard", "occupancy", "Backyard Camera Person", "off", "occupancy"),
    "binary_sensor.side_gate": ("backyard", "door", "Side Gate", "off", "perimeter"),
    # A lamp on a smart plug: the device sits in the living room, its entities inherit the area.
    "switch.lamp_plug": (None, None, "Lamp Plug", "off", None),
    "sensor.lamp_plug_power": (None, "power", "Lamp Plug Power", "0", "power"),
    "binary_sensor.front_door_csi": (None, None, "Front Door Wi-Fi Motion", "off", None),
    "sensor.water_flow": (None, "volume_flow_rate", "Water Flow", "0", None),
    "lock.front_door": ("hallway", None, "Front Door Lock", "locked", None),
}
# Two adults live here: you, who use Home Assistant, and your partner, who never opens it but has a person entity
# that follows their phone and watch. The kids have no trackers.
TRACKERS = {"resident": ["device_tracker.resident_phone"], "partner": ["device_tracker.partner_phone", "device_tracker.partner_watch"]}
PEOPLE: dict[str, tuple[str, dict[str, Any]]] = {
    "device_tracker.resident_phone": ("home", {"friendly_name": "Your Phone"}),
    "person.resident": ("home", {"device_trackers": TRACKERS["resident"], "user_id": RESIDENT, "friendly_name": "You"}),
    "device_tracker.partner_phone": ("home", {"friendly_name": "Partner Phone"}),
    "device_tracker.partner_watch": ("home", {"friendly_name": "Partner Watch"}),
    "person.partner": ("home", {"device_trackers": TRACKERS["partner"], "friendly_name": "Partner"}),
    "alarm_control_panel.house": ("disarmed", {"friendly_name": "House Alarm"}),
    # A template sensor of your own that works out when everyone is in bed.
    "binary_sensor.house_asleep": ("off", {"friendly_name": "House Asleep"}),
    "event.lcm_cleaner": ("unknown", {"code_slot": 5, "name": "Cleaner", "active": True, "friendly_name": "Cleaner code used"}),
    "event.lcm_old_sitter": ("unknown", {"code_slot": 6, "name": "Old sitter", "active": False, "friendly_name": "Old sitter code used"}),
    "calendar.house": ("off", {"friendly_name": "House"}),
    # The Workday integration, set to the cleaners' weekday: on all that day, off the rest of the week.
    "binary_sensor.cleaners_day": ("off", {"friendly_name": "Cleaners' day"}),
    # A helper you switch on while friends are staying.
    "input_boolean.guests_staying": ("off", {"friendly_name": "Guests staying"}),
    # A friend who stays over sometimes, without a person entity: the router sees their phone.
    "device_tracker.friend_phone": ("not_home", {"friendly_name": "Friend Phone"}),
}


class House:
    """A loaded SIEM in a registry-backed house, and the ways things can happen in it."""

    def __init__(self, hass, freezer, entry: MockConfigEntry, events: list) -> None:
        self.hass, self.freezer, self.entry, self.events = hass, freezer, entry, events
        self.trigger_seen = False

        @callback
        def watch_trigger(event) -> None:
            if event.data["entity_id"] == "binary_sensor.siem_alarm_trigger" and event.data["new_state"].state == "on":
                self.trigger_seen = True

        hass.bus.async_listen("state_changed", watch_trigger)

    @property
    def coordinator(self):
        return self.entry.runtime_data

    async def physical(self, entity_id: str, state: str = "on") -> None:
        """A device reporting a change nothing in Home Assistant asked for."""
        old = self.hass.states.get(entity_id)
        self.hass.states.async_set(entity_id, state, dict(old.attributes), context=Context())
        await self.hass.async_block_till_done()

    async def pulse(self, *entity_ids: str) -> None:
        """Motion or a door: on, then back off."""
        for entity_id in entity_ids:
            await self.physical(entity_id, "on")
            await self.physical(entity_id, "off")

    async def ha(self, entity_id: str, state: str = "on", context: Context | None = None) -> None:
        """Home Assistant changing something through a service call, under the given context."""
        await self.hass.services.async_call("scenario", "set", {"entity_id": entity_id, "state": state}, blocking=True, context=context or Context())
        await self.hass.async_block_till_done()

    async def wait(self, seconds: float) -> None:
        await tick(self.hass, self.freezer, seconds)

    async def lock_event(self, label: str, slot: int = 0) -> None:
        """What the lock reports, as Lock Code Manager (or Z-Wave JS) relays it."""
        self.hass.bus.async_fire("lock_code_manager_lock_state_changed", {"entity_id": "lock.front_door", "action_text": label, "code_slot": slot})
        await self.hass.async_block_till_done()

    async def code(self, slot: int) -> None:
        """Someone types a code the lock accepts; Lock Code Manager's event entity fires for the slots it manages."""
        await self.lock_event("Keypad unlock operation", slot)
        event_entity = {5: "event.lcm_cleaner", 6: "event.lcm_old_sitter"}.get(slot)
        if event_entity:
            old = self.hass.states.get(event_entity)
            self.hass.states.async_set(event_entity, dt_util.utcnow().isoformat(), {**old.attributes, "operation": "unlock"})
        await self.physical("lock.front_door", "unlocked")

    async def leave(self, *people: str) -> None:
        """``resident`` or ``partner`` leaves: their trackers, then their person entity."""
        for person in people:
            for tracker in TRACKERS[person]:
                await self.physical(tracker, "not_home")
            await self.physical(f"person.{person}", "not_home")

    async def arrive(self, *people: str) -> None:
        for person in people:
            for tracker in TRACKERS[person]:
                await self.physical(tracker, "home")
            await self.physical(f"person.{person}", "home")

    async def panel(self, state: str) -> None:
        """The alarm panel changing state; SIEM only reads it."""
        await self.physical("alarm_control_panel.house", state)

    async def calendar(self, message: str, start: str, end: str) -> None:
        self.hass.states.async_set("calendar.house", "on", {"message": message, "start_time": start, "end_time": end, "friendly_name": "House"})
        await self.hass.async_block_till_done()

    async def vacation(self) -> None:
        """Everyone leaves and the half hour of grace for a forgotten phone runs out."""
        await self.leave("resident", "partner")
        await self.wait(31 * 60)
        assert self.mode == "vacant"

    @property
    def mode(self) -> str:
        return self.hass.states.get("sensor.siem_house_mode").state

    @property
    def night(self) -> bool:
        """Night for this house: with someone home, they are in bed."""
        return self.hass.states.get("binary_sensor.siem_night").state == "on"

    @property
    def score(self) -> float:
        """The live score; the sensor is rate-limited to tier changes and moves of a point every 30 seconds."""
        return round(self.coordinator.engine.score(self.coordinator.now()), 1)

    @property
    def trigger(self) -> bool:
        return self.hass.states.get("binary_sensor.siem_alarm_trigger").state == "on"

    @property
    def alerts(self) -> list[str]:
        """The siem_notification categories so far, in order, digests and house mode changes aside."""
        return [n["category"] for n in notifications(self.events) if n["category"] not in ("digest", "house_mode")]

    def rules(self) -> list[str]:
        incident = self.coordinator.engine.current
        return [] if incident is None else [c.rule_id for c in incident.contributions]


@pytest.fixture
async def house(hass, freezer, siem_events):
    """Build the registries and states, then a factory that loads SIEM on them."""
    freezer.move_to("2026-10-19 12:00:00-07:00")
    owner = MockConfigEntry(domain="scenario")
    owner.add_to_hass(hass)
    areas = ar.async_get(hass)
    for area_id, name in {**INDOORS, **OUTDOORS}.items():
        areas.async_create(name)
        assert areas.async_get_area(area_id) is not None, area_id
    plug = dr.async_get(hass).async_get_or_create(config_entry_id=owner.entry_id, identifiers={("scenario", "lamp_plug")}, name="Lamp Plug")
    dr.async_get(hass).async_update_device(plug.id, area_id="living_room")
    registry = er.async_get(hass)
    for entity_id, (area, device_class, name, state, _) in ENTITIES.items():
        domain, object_id = entity_id.split(".")
        device = plug.id if object_id.startswith("lamp_plug") else None
        entry = registry.async_get_or_create(domain, "scenario", object_id, suggested_object_id=object_id, original_name=name, original_device_class=device_class, device_id=device, config_entry=owner)
        assert entry.entity_id == entity_id
        if area:
            registry.async_update_entity(entity_id, area_id=area)
        attributes = {"friendly_name": name, **({"device_class": device_class} if device_class else {})}
        hass.states.async_set(entity_id, state, attributes)
    for entity_id, (state, attributes) in PEOPLE.items():
        hass.states.async_set(entity_id, state, attributes)

    async def integration(call: ServiceCall) -> None:
        """Any integration acting on a service call: the state it writes carries the call's context."""
        old = hass.states.get(call.data["entity_id"])
        hass.states.async_set(call.data["entity_id"], call.data["state"], dict(old.attributes) if old else {}, context=call.context)

    async def area_on(call: ServiceCall) -> None:
        """A scene or an automation targeting an area: the lights it switches carry the call's context, unnamed."""
        for entity_id, (area, *_) in ENTITIES.items():
            if area == call.data["area_id"] and entity_id.startswith("light."):
                hass.states.async_set(entity_id, "on", dict(hass.states.get(entity_id).attributes), context=call.context)

    def device(entity_id: str, state: str):
        async def handler(call: ServiceCall) -> None:
            hass.states.async_set(entity_id, state, dict(hass.states.get(entity_id).attributes), context=call.context)

        return handler

    hass.services.async_register("scenario", "set", integration)
    hass.services.async_register("scenario", "area_on", area_on)
    hass.services.async_register("lock", "unlock", device("lock.front_door", "unlocked"))
    hass.services.async_register("cover", "open_cover", device("cover.garage", "open"))
    hass.services.async_register("cover", "close_cover", device("cover.kitchen_blinds", "closed"))

    async def load(
        *,
        residents: tuple[str, ...] = ("person.resident", "person.partner"),
        panel: bool = False,
        asleep_sensor: bool = False,
        weak: tuple[str, ...] = (),
        garage_exit: bool = False,
    ) -> House:
        rooms: dict[str, dict[str, Any]] = {}
        for area_id, name in {**INDOORS, **OUTDOORS}.items():
            rooms[area_id] = {"name": name, "outdoors": area_id in OUTDOORS, "power_threshold": 30}
        for entity_id, (area, _, _, _, field) in ENTITIES.items():
            if field:
                rooms[area or "living_room"].setdefault(field, []).append(entity_id)
        data = {
            "rooms": rooms,
            "house": {
                "residents": list(residents),
                "guest_trackers": ["device_tracker.friend_phone"],
                "csi_sensors": ["binary_sensor.front_door_csi"],
                "csi_map": {"binary_sensor.front_door_csi": "binary_sensor.front_door"},
                "water_flow": ["sensor.water_flow"],
                "water_threshold": 1,
                "locks": ["lock.front_door"],
                "lcm_events": ["event.lcm_cleaner", "event.lcm_old_sitter"],
                "calendar": "calendar.house",
                "guest_sensors": ["input_boolean.guests_staying"],
                "service_sensors": ["binary_sensor.cleaners_day"],
                "night_start": "22:00:00",
                "night_end": "06:00:00",
                **({"alarm_panel": "alarm_control_panel.house"} if panel else {}),
                **({"asleep_sensor": "binary_sensor.house_asleep"} if asleep_sensor else {}),
                **({"garage_is_exit": True} if garage_exit else {}),
            },
            "responses": {"digest_times": ["08:00"]},
        }
        data["entities"] = build_entity_meta(hass, data)
        for entity_id in weak:
            data["entities"][entity_id]["strength_override"] = "weak"
        entry = MockConfigEntry(domain=DOMAIN, title="SIEM", data=data, version=1, minor_version=6)
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        return House(hass, freezer, entry, siem_events)

    return load


# --- Somebody is home -------------------------------------------------------------------------------------------


async def test_a_family_evening_is_silent(house, freezer):
    """Everyone home: switches, the fridge, the kettle, the TV, the kids in and out of the back door."""
    freezer.move_to("2026-10-19 17:30:00-07:00")
    home = await house()
    assert home.mode == "family"
    for _ in range(6):
        await home.pulse("binary_sensor.kitchen_presence", "binary_sensor.fridge_door", "binary_sensor.back_door", "binary_sensor.backyard_motion")
        await home.physical("light.kitchen")
        await home.physical("sensor.kettle_power", "1800")
        await home.physical("sensor.tv_power", "120")
        await home.physical("sensor.water_flow", "6")
        await home.wait(600)
        for entity_id, idle in (("light.kitchen", "off"), ("sensor.kettle_power", "0"), ("sensor.tv_power", "2"), ("sensor.water_flow", "0")):
            await home.physical(entity_id, idle)
    assert home.alerts == [] and home.rules() == [] and not home.trigger_seen


async def test_a_business_trip_with_the_family_home_and_apple_home(house, freezer):
    """You leave for a week. Your partner and the kids stay; your partner never opens Home Assistant but uses Apple
    Home, which reaches the house through HomeKit Bridge. Their person entity follows their phone and watch, so the
    house stays family."""
    freezer.move_to("2026-10-19 07:00:00-07:00")
    home = await house()
    await home.leave("resident")
    await home.wait(45 * 60)
    assert home.mode == "family"
    for hour in range(14):
        await home.ha("light.living_ceiling", "on" if hour % 2 else "off")  # Apple Home, through HomeKit Bridge
        await home.pulse("binary_sensor.living_motion", "binary_sensor.hall_motion", "binary_sensor.front_door", "binary_sensor.closet_door")
        await home.physical("light.bedroom", "on" if hour % 2 else "off")
        await home.wait(3600)
    assert home.alerts == [] and home.rules() == []


async def test_without_a_tracker_for_your_partner_the_house_reads_vacant(house, freezer):
    """The same trip, but your partner is not among SIEM's residents: once your grace runs out, their own footsteps
    are an intruder's. This is why everyone who lives there needs a tracker, or the mode override."""
    freezer.move_to("2026-10-19 07:00:00-07:00")
    home = await house(residents=("person.resident",))
    await home.leave("resident")
    await home.wait(31 * 60)
    assert home.mode == "vacant"
    await home.pulse("binary_sensor.hall_motion")
    await home.physical("light.kitchen")
    await home.pulse("binary_sensor.kitchen_presence")
    assert home.alerts[0] == "verify" and "alarm" in home.alerts
    # Setting the mode by hand for the week is the fix when a tracker is not an option.
    await home.hass.services.async_call("siem", "set_house_mode", {"mode": "family"}, blocking=True)
    await home.wait(3 * 3600)
    before = list(home.alerts)
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.fridge_door", "binary_sensor.back_door")
    assert home.alerts == before


async def test_kids_in_the_yard_and_through_the_gate(house, freezer):
    """Family home on a Saturday: an hour of backyard play, the side gate, the camera seeing people."""
    freezer.move_to("2026-10-24 14:00:00-07:00")
    home = await house()
    for _ in range(12):
        await home.pulse("binary_sensor.backyard_motion", "binary_sensor.backyard_person", "binary_sensor.side_gate", "binary_sensor.back_door")
        await home.wait(300)
    assert home.alerts == [] and home.rules() == []


async def test_a_keypad_lockout_at_night_with_the_family_asleep(house, freezer):
    """2 a.m., everyone in bed, someone keeps trying codes until the keypad locks out. One wrong code earlier was a typo."""
    freezer.move_to("2026-10-20 02:00:00-07:00")
    home = await house()
    await home.lock_event("Invalid code")
    assert home.alerts == []
    await home.wait(120)
    await home.lock_event("Keypad temporarily disabled")
    # keypad_lockout scores 30 with the family home: a verify, like anything else that scores. Nobody used a key.
    assert home.rules() == ["keypad_lockout"]
    assert home.alerts == ["verify"]
    assert not home.trigger_seen


async def test_a_kid_comes_home_with_their_own_code(house, freezer):
    """A code Lock Code Manager does not manage (or no Lock Code Manager at all): the lock accepted it, so it is
    someone who was given a code."""
    freezer.move_to("2026-10-19 15:30:00-07:00")
    home = await house()
    await home.code(slot=3)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    assert home.alerts == [] and home.mode == "family"


# --- Night: the family in bed ------------------------------------------------------------------------------------
#
# This house has no alarm panel or bedtime sensor picked, so the night window (22:00 to 06:00 here) is night. At night
# SIEM watches the yard, doors and windows as it does an empty house, and tells one of the household from an intruder
# by the order of events: someone up inside first is one of you going out; outside first, or nothing at all, is
# someone coming in.


async def test_someone_lingering_in_the_yard_while_you_sleep(house, freezer):
    """1 a.m., everyone asleep, someone hangs around the backyard for forty minutes: a verify, as if you were away,
    and another once the score has doubled, but never past verify."""
    freezer.move_to("2026-10-21 01:00:00-07:00")
    home = await house()
    assert home.mode == "family" and home.night
    for _ in range(40):
        await home.pulse("binary_sensor.backyard_motion", "binary_sensor.backyard_person")
        await home.wait(60)
    assert home.alerts == ["verify", "verify"]
    assert 20 <= home.score < 50


async def test_someone_through_the_gate_while_you_sleep(house, freezer):
    """1 a.m.: the side gate (45 at night), then someone in the backyard (19.5). A deter lights the yard up before
    anyone tries a door."""
    freezer.move_to("2026-10-21 01:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_motion", "binary_sensor.backyard_person")
    assert home.alerts == ["verify", "deter"]
    assert not home.trigger_seen


async def test_a_break_in_while_you_sleep(house, freezer):
    """3 a.m.: the gate and someone in the backyard, then the back door (40 x 1.5 at night x 1.5 after the gate),
    then the kitchen, which counts at night only because a door just let someone in."""
    freezer.move_to("2026-10-21 03:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_person")
    await home.wait(20)
    await home.physical("binary_sensor.back_door")
    await home.pulse("binary_sensor.kitchen_presence")
    assert home.alerts == ["verify", "deter", "alarm"]
    assert home.rules() == ["gate_opened", "exterior_occupied", "exterior_door_opened", "interior_occupied"]
    await home.wait(60)
    assert home.trigger


async def test_a_window_opens_with_nobody_up(house, freezer):
    """2:30 a.m., nothing has moved inside for hours and the bedroom window opens: 60, a deter. The bedroom motion
    right after it makes it an alarm."""
    freezer.move_to("2026-10-21 02:30:00-07:00")
    home = await house()
    await home.physical("binary_sensor.bedroom_window")
    assert home.alerts == ["deter"]
    await home.pulse("binary_sensor.bedroom_motion")
    assert home.alerts == ["deter", "alarm"]


async def test_letting_the_dog_out_in_the_night(house, freezer):
    """2 a.m., you get up, walk through the hall and the kitchen and let the dog out the back door. The dog
    wanders the backyard for ten minutes (the camera calls it a person), then you let it back in."""
    freezer.move_to("2026-10-21 02:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.kitchen_presence")
    await home.wait(40)
    await home.pulse("binary_sensor.back_door")
    for _ in range(5):
        await home.pulse("binary_sensor.backyard_motion", "binary_sensor.backyard_person")
        await home.wait(120)
    await home.pulse("binary_sensor.back_door", "binary_sensor.kitchen_presence")
    assert home.alerts == [] and home.rules() == []


async def test_a_midnight_snack_then_the_back_door(house, freezer):
    """Someone spends ten minutes in the kitchen, the presence sensor on the whole time, then steps out the back
    door. The kitchen sensor turned on recently and is still on: someone is up."""
    freezer.move_to("2026-10-21 00:30:00-07:00")
    home = await house()
    await home.physical("binary_sensor.kitchen_presence", "on")
    await home.wait(600)
    await home.pulse("binary_sensor.back_door", "binary_sensor.backyard_motion")
    assert home.alerts == [] and home.rules() == []


async def test_a_kid_up_for_water(house, freezer):
    """3 a.m.: the hall, the kitchen light, the fridge, the tap. Nothing inside counts at night on its own."""
    freezer.move_to("2026-10-21 03:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.fridge_door")
    await home.physical("light.kitchen")
    await home.physical("sensor.water_flow", "2")
    assert home.alerts == [] and home.rules() == []


async def test_your_partner_comes_home_while_you_sleep(house, freezer):
    """Your partner was out for the evening. At 1 a.m. their phone reports home as they pull in: the driveway, the
    doorbell camera, the garage, the hall are all them."""
    freezer.move_to("2026-10-20 19:00:00-07:00")
    home = await house()
    await home.leave("partner")
    freezer.move_to("2026-10-21 01:00:00-07:00")
    await home.wait(30)
    assert home.mode == "family" and home.night
    await home.arrive("partner")
    await home.pulse("binary_sensor.driveway_motion", "binary_sensor.porch_person")
    await home.physical("binary_sensor.garage_door")
    await home.pulse("binary_sensor.garage_motion", "binary_sensor.hall_motion")
    assert home.alerts == [] and home.rules() == []


async def test_a_teenager_home_late_with_a_code(house, freezer):
    """11:45 p.m., a kid without a tracker comes home: someone at the door in the dark is a verify, and the code
    the lock accepts lets them in. The rest is quiet."""
    freezer.move_to("2026-10-20 23:45:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.driveway_motion", "binary_sensor.porch_person", "binary_sensor.front_door_csi")
    assert home.alerts == ["verify"]
    await home.code(slot=3)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.physical("light.hallway")
    assert home.alerts == ["verify"] and home.score == 0


async def test_a_teenager_sneaking_out(house, freezer):
    """A known limit: someone up inside, then a door, then the yard is one of the family going out, whoever it is."""
    freezer.move_to("2026-10-21 01:30:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.front_door", "binary_sensor.porch_motion", "binary_sensor.driveway_motion")
    assert home.alerts == []


async def test_a_break_in_just_after_someone_was_up(house, freezer):
    """A known limit: if someone walked through the hall a minute before a burglar opens the back door, the door
    reads as one of you going out, and what follows inside does not count."""
    freezer.move_to("2026-10-21 02:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.hall_motion")
    await home.wait(60)
    await home.physical("binary_sensor.back_door")
    await home.pulse("binary_sensor.kitchen_presence")
    assert home.alerts == []


async def test_the_alarm_panel_decides_night(house, freezer):
    """With the family home and a panel picked, night is the panel armed night, whatever the clock says, and it
    holds while the panel is pending or triggered. SIEM only reads the panel."""
    freezer.move_to("2026-10-20 23:30:00-07:00")
    home = await house(panel=True)
    assert home.mode == "family" and not home.night, "inside the night window, but the panel is disarmed"
    await home.pulse("binary_sensor.side_gate", "binary_sensor.back_door")
    assert home.alerts == []
    await home.panel("armed_night")
    assert home.mode == "family" and home.night
    await home.wait(600)
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_person", "binary_sensor.backyard_motion")
    assert home.alerts == ["verify", "deter"]
    for state in ("pending", "triggered"):
        await home.panel(state)
        assert home.mode == "family" and home.night
    freezer.move_to("2026-10-21 06:30:00-07:00")
    await home.panel("disarmed")
    assert home.mode == "family" and not home.night


async def test_a_bedtime_sensor_and_the_panel_either_one_counts(house, freezer):
    """Your own bedtime sensor and the panel are both picked. Either one says bed and it is night; the clock
    plays no part while they can tell. A sensor that drops out can't, and the night window stands in for it."""
    freezer.move_to("2026-10-20 23:30:00-07:00")
    home = await house(panel=True, asleep_sensor=True)
    assert home.mode == "family" and not home.night, "inside the night window, but neither source says bed"
    await home.physical("binary_sensor.house_asleep", "on")
    assert home.mode == "family" and home.night
    await home.physical("binary_sensor.house_asleep", "off")
    assert home.mode == "family" and not home.night
    await home.panel("armed_night")
    assert home.mode == "family" and home.night, "the panel alone is enough"
    await home.panel("disarmed")
    await home.physical("binary_sensor.house_asleep", "unavailable")
    assert home.mode == "family" and home.night, "the sensor can't tell, and it is inside the night window"
    freezer.move_to("2026-10-21 14:00:00-07:00")
    await home.wait(30)
    assert home.mode == "family" and not home.night, "still unavailable, and the window says day"
    await home.physical("binary_sensor.house_asleep", "on")
    assert home.mode == "family" and home.night, "a bedtime source that can tell says bed even by day"


# --- The house is empty ------------------------------------------------------------------------------------------


async def test_the_mail_carrier_rings_the_doorbell(house, freezer):
    """On vacation. Midday, the carrier walks up the drive, the doorbell sees a person, the floodlight's own
    sensor turns it on, the Wi-Fi motion at the door picks them up, nobody answers and they leave.

    Outside counts once: the person detection (strong, 10) corroborated by motion (x1.3) is 13, and the
    door that never opened adds 5. 18 is under verify."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-20 11:40:00-07:00")
    await home.pulse("binary_sensor.driveway_motion", "binary_sensor.porch_motion", "binary_sensor.porch_person")
    await home.physical("light.porch_flood")
    await home.pulse("binary_sensor.front_door_csi")
    assert home.score == pytest.approx(18, abs=0.5)
    await home.wait(90)
    await home.pulse("binary_sensor.porch_motion", "binary_sensor.driveway_motion")
    assert home.score < 18
    assert home.alerts == []


async def test_the_mail_carrier_and_the_mailbox(house, freezer):
    """The mail comes at 11: the mailbox's first opening of the day is the carrier, and nothing. Someone at it again at
    3 p.m., with nobody home, is someone outside: a few points, below verify. At 1 a.m. it's the same, and more."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 11:00:00-07:00")
    await home.pulse("binary_sensor.mailbox")
    assert home.rules() == []
    freezer.move_to("2026-10-21 15:00:00-07:00")
    await home.pulse("binary_sensor.mailbox")
    assert home.rules() == ["exterior_occupied"] and home.alerts == []
    freezer.move_to("2026-10-22 01:00:00-07:00")
    await home.wait(30)
    await home.pulse("binary_sensor.mailbox")
    assert home.rules() == ["exterior_occupied"] and home.score == pytest.approx(9, abs=0.5)


async def test_someone_in_the_storage_box_under_the_stairs(house, freezer):
    """With nobody home, the storage box under the front stairs opening is someone going through your things: a
    verify on its own. With the family home it's one of them, and nothing."""
    home = await house()
    freezer.move_to("2026-10-21 10:00:00-07:00")
    await home.wait(30)
    await home.pulse("binary_sensor.stairs_storage")
    assert home.rules() == [] and home.alerts == []
    await home.vacation()
    await home.pulse("binary_sensor.stairs_storage")
    assert home.rules() == ["outbuilding_opened"] and home.alerts == ["verify"]


async def test_a_package_at_the_door_late_at_night(house, freezer):
    """The same visit at 11 p.m.: outside things count half again at night, 19.5 + 7.5 = 27, a verify."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-20 23:00:00-07:00")
    await home.pulse("binary_sensor.driveway_motion", "binary_sensor.porch_person", "binary_sensor.front_door_csi")
    assert home.score == pytest.approx(27, abs=0.5)
    assert home.alerts == ["verify"]


async def test_a_delivery_through_the_side_gate(house, freezer):
    """A driver opens the side gate to leave a parcel by the back door: gate 30 + someone outside 13 = 43, verify.
    The gate on the way out is the same visit."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-20 13:00:00-07:00")
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_person", "binary_sensor.backyard_motion")
    assert home.score == pytest.approx(43, abs=0.5)
    await home.wait(90)
    await home.pulse("binary_sensor.side_gate")
    assert home.alerts == ["verify"]
    assert home.rules() == ["gate_opened", "exterior_occupied", "exterior_occupied"]


async def test_someone_lingering_in_the_backyard_at_night(house, freezer):
    """1 a.m., someone hangs around the backyard for forty minutes without trying anything. Outside is credited
    once per ten minutes (19.5 at night with the camera and the motion agreeing), so lingering builds to a
    verify in ten minutes, announced again once the score has doubled, and never past it."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 01:00:00-07:00")
    for _ in range(40):
        await home.pulse("binary_sensor.backyard_motion", "binary_sensor.backyard_person")
        await home.wait(60)
    assert home.alerts == ["verify", "verify"]
    assert 20 <= home.score < 50


async def test_a_prowler_through_the_gate_at_night(house, freezer):
    """1 a.m., someone comes through the side gate into the backyard: gate 45 + outside 19.5, a deter, so the
    deterrence automation lights the backyard up. The back door stays shut."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 01:00:00-07:00")
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_motion", "binary_sensor.backyard_person")
    assert home.alerts == ["verify", "deter"]
    assert not home.trigger_seen


async def test_a_daytime_burglary_through_the_back(house, freezer):
    """Side gate (30), someone in the backyard (13), the back door (40 x 1.5 after the gate), the kitchen
    (presence, strong 50 x 1.5 after the door): alarm, and a minute later the trigger for the panel."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 10:15:00-07:00")
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_person")
    await home.wait(20)
    await home.physical("binary_sensor.back_door")
    await home.pulse("binary_sensor.kitchen_presence")
    assert home.alerts == ["verify", "alarm"]
    assert not home.trigger
    await home.wait(30)
    assert not home.trigger
    await home.wait(30)
    assert home.trigger


async def test_a_burglar_through_a_window_with_no_sensor(house, freezer):
    """No contact to trip: bedroom motion (30), the hall (15: motion again counts half, as a pet's would), then the
    closet (40 x 1.5 after someone was in a room). Someone going through the house's things is what makes it an alarm."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 14:00:00-07:00")
    await home.pulse("binary_sensor.bedroom_motion")
    assert home.alerts == ["verify"]
    await home.pulse("binary_sensor.hall_motion")
    assert home.alerts == ["verify"]
    await home.pulse("binary_sensor.closet_door")
    assert home.alerts == ["verify", "alarm"]
    await home.wait(60)
    assert home.trigger


async def test_the_front_door_opening_at_night(house, freezer):
    """2 a.m.: the front door (60 at night) is a deter by itself; the hall motion after it makes it an alarm."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 02:00:00-07:00")
    await home.physical("binary_sensor.front_door")
    assert home.alerts == ["deter"]
    await home.pulse("binary_sensor.hall_motion")
    assert home.alerts[-1] == "alarm"


async def test_a_neighbor_with_a_key_nobody_told_siem_about(house, freezer):
    """A neighbor lets themselves in with a key to water the plants, and nobody put it on the calendar. A key in an
    empty house is break glass: straight to alarm, and the alarm trigger a minute later."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 18:00:00-07:00")
    await home.lock_event("Manual unlock operation")
    await home.physical("binary_sensor.front_door")
    assert home.alerts[0] == "break_glass" and "alarm" in home.alerts
    # The break-glass message comes after the incident it escalated was announced, at the tier it escalated to.
    kinds = [(kind, data.get("kind") or data.get("category")) for kind, data in home.events]
    assert kinds.index(("siem_incident", "opened")) < kinds.index(("siem_notification", "break_glass"))
    assert notifications(home.events, "break_glass")[0]["incident"]["tier"] == "alarm"
    assert home.alerts[:2] == ["break_glass", "alarm"]
    await home.wait(60)
    assert home.trigger


# --- Coming home --------------------------------------------------------------------------------------------------


async def test_a_phone_dropping_off_the_wifi_at_night_is_not_someone_coming_home(house, freezer):
    """2:30 a.m., everyone asleep. The bedroom window opens with nobody up: a deter. Your partner's phone, off the
    Wi-Fi since 1 a.m., rejoins just then; their watch kept them home all along. That's no arrival: the score
    stands, and the back door two minutes later still counts. Nor is your own phone back a minute after it dropped,
    or a tracker back from unavailable after the router restarts."""
    freezer.move_to("2026-10-21 01:00:00-07:00")
    home = await house()
    await home.physical("device_tracker.partner_phone", "not_home")
    freezer.move_to("2026-10-21 02:30:00-07:00")
    await home.wait(30)
    assert home.mode == "family" and home.night
    await home.physical("binary_sensor.bedroom_window")
    assert home.alerts == ["deter"]
    score = home.score
    await home.physical("device_tracker.partner_phone", "home")
    await home.physical("device_tracker.resident_phone", "not_home")
    await home.physical("person.resident", "not_home")
    await home.wait(60)
    await home.physical("device_tracker.resident_phone", "home")
    await home.physical("person.resident", "home")
    await home.physical("device_tracker.partner_watch", "unavailable")
    await home.physical("device_tracker.partner_watch", "home")
    assert home.score == pytest.approx(score * 0.5 ** (1 / 15), abs=1)
    assert "family_arrival" not in home.rules()
    await home.wait(60)
    await home.physical("binary_sensor.back_door")
    assert home.rules()[-1] == "exterior_door_opened"


async def test_coming_home_with_the_phone_a_little_late(house, freezer):
    """Back from the trip. You drive in and the garage opens before your phone reports home: the garage door (40)
    and the garage motion (30 x 1.5) reach alarm, and the alerts go out. Thirty seconds later the phone reports
    home; the arrival explains the minutes before it, the score drops to nothing, and the panel is never triggered."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-25 18:00:00-07:00")
    await home.pulse("binary_sensor.driveway_motion")
    await home.physical("binary_sensor.garage_door")
    await home.pulse("binary_sensor.garage_motion")
    assert home.alerts == ["verify", "alarm"]
    await home.wait(30)
    await home.arrive("resident")
    assert home.score == 0 and home.mode == "family"
    await home.wait(120)
    assert not home.trigger_seen


async def test_coming_home_with_the_phone_on_time(house, freezer):
    """The phone reaches the home zone down the street: by the time the garage opens the house is family."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-25 18:00:00-07:00")
    await home.arrive("resident")
    await home.pulse("binary_sensor.driveway_motion")
    await home.physical("binary_sensor.garage_door")
    await home.pulse("binary_sensor.garage_motion", "binary_sensor.hall_motion")
    assert home.alerts == [] and home.rules() == []


async def test_coming_home_late_at_night_with_a_code(house, freezer):
    """11:30 p.m., the phone has not caught up. Someone on the porch at night is worth a look (verify); the code
    the lock accepts lets them in, and everything after is quiet."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-25 23:30:00-07:00")
    await home.pulse("binary_sensor.driveway_motion", "binary_sensor.porch_person", "binary_sensor.front_door_csi")
    assert home.alerts == ["verify"]
    await home.code(slot=1)
    assert home.score == 0 and home.mode == "guest"
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.physical("light.hallway")
    await home.wait(60)
    await home.arrive("resident")
    assert home.alerts == ["verify"] and not home.trigger_seen


# --- People we expect -----------------------------------------------------------------------------------------------


async def test_a_friend_house_sits_seen_by_the_wifi(house, freezer):
    """A friend stays while you're away. Their phone on your Wi-Fi is guest mode: an afternoon of doors, lights
    and the kitchen is quiet. When they leave, the house is vacant again half an hour later."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 16:00:00-07:00")
    await home.physical("device_tracker.friend_phone", "home")
    assert home.mode == "guest"
    for _ in range(8):
        await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.fridge_door")
        await home.physical("light.kitchen", "on")
        await home.wait(1800)
        await home.physical("light.kitchen", "off")
    assert home.alerts == []
    await home.physical("device_tracker.friend_phone", "not_home")
    await home.wait(29 * 60)
    assert home.mode == "guest"
    await home.wait(2 * 60)
    assert home.mode == "vacant"
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["verify"]


async def test_a_friends_phone_joins_the_wifi_after_they_walk_in(house, freezer):
    """The friend lets themselves in with a key while the house is empty; their phone joins the Wi-Fi forty
    seconds later. The key, the door and the hall have already reached alarm and sent their alerts, but the
    arrival explains them and the panel is never triggered."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 18:00:00-07:00")
    await home.lock_event("Manual unlock operation")
    await home.physical("binary_sensor.front_door")
    await home.pulse("binary_sensor.hall_motion")
    assert "alarm" in home.alerts
    await home.wait(40)
    await home.physical("device_tracker.friend_phone", "home")
    assert home.score == 0 and home.mode == "guest"
    assert home.rules()[-1] == "guest_arrival"
    await home.wait(120)
    assert not home.trigger_seen


async def test_a_prowler_while_your_house_sitter_sleeps(house, freezer):
    """You're away and a friend is house-sitting, their phone on your Wi-Fi. Guest mode trusts them by day, but at
    night they are in bed like anyone else, and nothing says when they go, so the night window decides. Someone
    through the side gate and at the back door at 3 a.m., with nobody up inside, is watched as if you were asleep
    there yourself."""
    home = await house()
    await home.vacation()
    await home.physical("device_tracker.friend_phone", "home")
    freezer.move_to("2026-10-22 03:00:00-07:00")
    await home.wait(30)
    assert home.mode == "guest" and home.night
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_person")
    await home.wait(20)
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["verify", "deter", "alarm"]
    assert home.coordinator.engine.current.night and home.coordinator.engine.current.mode == "guest"


async def test_your_house_sitter_lets_the_dog_out_at_night(house, freezer):
    """The same friend, up at 2 a.m.: the hall, the kitchen, then the back door and the yard. Someone up inside first
    is someone going out, the same as for the family."""
    home = await house()
    await home.vacation()
    await home.physical("device_tracker.friend_phone", "home")
    freezer.move_to("2026-10-22 02:00:00-07:00")
    await home.wait(30)
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.kitchen_presence")
    await home.wait(40)
    await home.pulse("binary_sensor.back_door")
    for _ in range(5):
        await home.pulse("binary_sensor.backyard_motion", "binary_sensor.backyard_person")
        await home.wait(120)
    await home.pulse("binary_sensor.back_door", "binary_sensor.kitchen_presence")
    assert home.alerts == [] and home.rules() == []


async def test_a_house_sitter_let_in_by_code_stays_through_the_night(house, freezer):
    """A friend house-sits for the week and lets themselves in with their code. Their phone drops off the Wi-Fi
    every night, but someone let in from outside is inside until a door opens: at 3 a.m. they are up for a glass of
    water, which is nothing, and the house is still in guest mode the next afternoon after a quiet morning."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 17:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.physical("device_tracker.friend_phone", "home")
    await home.wait(4 * 3600)
    await home.physical("device_tracker.friend_phone", "not_home")
    freezer.move_to("2026-10-22 03:00:00-07:00")
    await home.wait(30)
    assert home.mode == "guest" and home.night
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.fridge_door")
    await home.physical("sensor.water_flow", "3")
    await home.physical("sensor.water_flow", "0")
    await home.wait(60)
    await home.pulse("binary_sensor.kitchen_presence", "binary_sensor.hall_motion")
    freezer.move_to("2026-10-22 15:00:00-07:00")
    await home.wait(30)
    assert home.mode == "guest" and not home.night
    assert home.alerts == []


async def test_the_house_sitter_heads_out_and_the_house_is_watched_again(house, freezer):
    """The house-sitter goes out for the evening: the thumb turn, the front door, and nobody moving inside after.
    Half an hour later the house is vacant, and someone at the back door is a verify."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 10:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.wait(6 * 3600)
    await home.pulse("binary_sensor.kitchen_presence", "binary_sensor.hall_motion")
    await home.lock_event("Manual unlock operation")
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.wait(29 * 60)
    assert home.mode == "guest" and home.alerts == [], "the hall right by the door was them going out, not someone staying"
    await home.wait(2 * 60)
    assert home.mode == "vacant"
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["verify"]


async def test_one_guest_goes_out_and_the_others_stay(house, freezer):
    """Two friends are staying, let in with a code. One goes for a run out the back door; the other is in the
    kitchen ten minutes later, so someone is still inside and guest mode holds all afternoon. The next day one sits
    still in the kitchen, the presence sensor on, while the other goes out the front door: guest mode holds too."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 12:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.wait(3600)
    await home.pulse("binary_sensor.back_door")
    await home.wait(10 * 60)
    await home.pulse("binary_sensor.kitchen_presence")
    await home.wait(5 * 3600)
    assert home.mode == "guest"
    freezer.move_to("2026-10-22 12:00:00-07:00")
    await home.physical("binary_sensor.kitchen_presence", "on")
    await home.wait(60)
    await home.pulse("binary_sensor.front_door")
    await home.wait(3 * 3600)
    assert home.mode == "guest" and home.alerts == []


@pytest.mark.parametrize(("garage_exit", "after"), [(False, "guest"), (True, "vacant")])
async def test_a_detached_garage_is_not_a_way_out(house, freezer, garage_exit, after):
    """Most garages that stand apart from the house are just another building: the house-sitter opening it to get
    the bike out hasn't left the house. Where people do leave through the garage, opening it counts like any door."""
    home = await house(garage_exit=garage_exit)
    await home.vacation()
    freezer.move_to("2026-10-21 12:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.wait(3600)
    await home.pulse("binary_sensor.garage_door")
    await home.wait(31 * 60)
    assert home.mode == after


async def test_the_dog_walker_in_and_out(house, freezer):
    """The dog walker's code, the front door, and out again a minute and a half later with the dog: only the first
    opening was them coming in. Half an hour later the house is vacant and watched."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 12:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door")
    await home.wait(90)
    await home.pulse("binary_sensor.front_door")
    await home.wait(29 * 60)
    assert home.mode == "guest"
    await home.wait(2 * 60)
    assert home.mode == "vacant"


async def test_an_unlock_from_the_app_nobody_walks_through(house, freezer):
    """You unlock the front door from the app for a plumber who never turns up. No door opened, so nobody is known to
    be inside: it's the guest clock instead, and two hours later the house is vacant again."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 10:00:00-07:00")
    await home.hass.services.async_call("lock", "unlock", {"entity_id": "lock.front_door"}, blocking=True, context=Context(user_id=RESIDENT))
    await home.hass.async_block_till_done()
    assert home.mode == "guest"
    await home.wait(10 * 60)
    assert home.mode == "guest" and not home.coordinator.modes.guests_inside
    await home.wait(2 * 3600)
    assert home.mode == "vacant"


async def test_a_switched_off_code_lets_nobody_in(house, freezer):
    """The old house-sitter's code is switched off in Lock Code Manager but still on the lock. It opens the door:
    that scores, the house stays vacant, and the door and the hall after it are an intruder's."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 14:00:00-07:00")
    await home.code(slot=6)
    assert home.mode == "vacant"
    assert "pin_not_allowed" in home.rules() and "let_in" not in home.rules()
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    assert "alarm" in home.alerts


async def test_the_house_sitter_arrives_as_you_drive_off(house, freezer):
    """You leave for a week at 9:00; the house-sitter lets themselves in at 9:10, while your half hour of grace is
    still running. They are inside all the same: guest mode holds once your half hour is up, and all day."""
    freezer.move_to("2026-10-21 09:00:00-07:00")
    home = await house()
    await home.leave("resident", "partner")
    await home.wait(10 * 60)
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    assert home.mode == "family"
    await home.wait(6 * 3600)
    assert home.mode == "guest"


async def test_the_family_comes_home_and_the_house_sitter_is_forgotten(house, freezer):
    """The house-sitter was let in with their code. You come home, they leave while you're there, and the next
    morning you all drive off through the garage. Once your half hour is up the house is vacant, not guest."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 12:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    freezer.move_to("2026-10-24 17:00:00-07:00")
    await home.wait(30)
    await home.arrive("resident", "partner")
    assert home.mode == "family" and not home.coordinator.modes.guests_inside
    freezer.move_to("2026-10-25 08:00:00-07:00")
    await home.wait(30)
    await home.pulse("binary_sensor.garage_door")
    await home.leave("resident", "partner")
    await home.wait(31 * 60)
    assert home.mode == "vacant"


async def test_a_restart_with_the_house_sitter_inside(house, freezer):
    """Home Assistant updates itself at 11 p.m. while the house-sitter is inside. They are still inside afterwards:
    at 3 a.m. a glass of water is nothing."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 17:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    freezer.move_to("2026-10-21 23:00:00-07:00")
    await home.wait(30)
    assert await home.hass.config_entries.async_reload(home.entry.entry_id)
    await home.hass.async_block_till_done()
    freezer.move_to("2026-10-22 03:00:00-07:00")
    await home.wait(30)
    assert home.mode == "guest" and home.night
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.kitchen_presence")
    await home.physical("sensor.water_flow", "3")
    assert home.alerts == []


async def test_a_house_sitters_phone_rejoining_at_night_explains_nothing(house, freezer):
    """The house-sitter, let in with their code, is asleep; their phone dropped off the Wi-Fi hours ago. At 3 a.m.
    someone comes through the side gate and the camera sees them in the yard, just as the phone rejoins. The
    house-sitter was inside all along, so their phone explains nothing: the score stands."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 18:00:00-07:00")
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    await home.physical("device_tracker.friend_phone", "home")
    await home.wait(3600)
    await home.physical("device_tracker.friend_phone", "not_home")
    freezer.move_to("2026-10-22 03:00:00-07:00")
    await home.wait(30)
    await home.pulse("binary_sensor.side_gate", "binary_sensor.backyard_person")
    score = home.score
    assert score > 20
    await home.physical("device_tracker.friend_phone", "home")
    assert home.score == pytest.approx(score, abs=1) and "guest_arrival" not in home.rules()


async def test_a_forced_guest_mode_still_goes_to_bed(house, freezer):
    """You set the house mode to guest by hand for a visit and forget to set it back. A forced mode says who is
    home, not that SIEM should stop watching: at 2:30 a.m. a window opening with nobody up, then motion in that
    room, is a deter and an alarm."""
    home = await house()
    await home.vacation()
    await home.hass.services.async_call("siem", "set_house_mode", {"mode": "guest"}, blocking=True)
    freezer.move_to("2026-10-22 02:30:00-07:00")
    await home.wait(30)
    assert home.mode == "guest" and home.night
    await home.physical("binary_sensor.bedroom_window")
    assert home.alerts == ["deter"]
    await home.pulse("binary_sensor.bedroom_motion")
    assert home.alerts == ["deter", "alarm"]


async def test_the_cleaner_lets_themselves_in_with_their_code(house, freezer):
    """The cleaner's Lock Code Manager slot lets them in: three hours of doors, lights, water and every room, all
    quiet. They go out the front door and lock up behind them; with nobody moving inside, guest mode ends half an
    hour later and SIEM is back on watch."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 09:00:00-07:00")
    await home.code(slot=5)
    assert home.mode == "guest"
    for _ in range(18):
        await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.fridge_door")
        await home.pulse("binary_sensor.closet_door", "binary_sensor.bedroom_motion", "binary_sensor.living_motion")
        await home.physical("light.kitchen", "on")
        await home.physical("sensor.water_flow", "5")
        await home.wait(600)
        await home.physical("light.kitchen", "off")
        await home.physical("sensor.water_flow", "0")
    await home.pulse("binary_sensor.front_door")
    await home.lock_event("Keypad lock operation")
    assert home.alerts == [] and home.rules() in ([], ["let_in"])
    await home.wait(29 * 60)
    assert home.mode == "guest"
    await home.wait(2 * 60)
    assert home.mode == "vacant"
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["verify"]


async def test_a_neighbor_on_the_calendar(house, freezer):
    """'Guest: Neighbor feeds the cat' on the house calendar: the key, the door, lights and water are all expected."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 17:00:00-07:00")
    await home.calendar("Guest: Neighbor feeds the cat", "2026-10-21 17:00:00", "2026-10-21 17:30:00")
    await home.lock_event("Manual unlock operation")
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion", "binary_sensor.kitchen_presence")
    await home.physical("light.kitchen")
    await home.physical("sensor.water_flow", "3")
    assert home.alerts == [] and home.mode == "guest"


async def test_the_cleaners_day_on_a_workday_sensor(house, freezer):
    """The cleaners come every Wednesday with a key, and a Workday sensor set to Wednesdays says so instead of the
    calendar. It turns on at midnight, but nobody cleans at night: until the night window ends the house is vacant
    and watched, so someone at the back door at 1 a.m. is a deter. From 6 a.m. it is service mode, and the key, the
    doors, every room and the water are all expected. The next day SIEM is back on watch."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 00:00:00-07:00")
    await home.physical("binary_sensor.cleaners_day", "on")
    assert home.mode == "vacant" and home.night, "service mode doesn't hold at night, and an empty house goes by the clock"
    await home.wait(3600)
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["deter"]
    await home.physical("binary_sensor.back_door", "off")
    freezer.move_to("2026-10-21 10:00:00-07:00")
    await home.wait(30)
    assert home.mode == "service"
    await home.lock_event("Manual unlock operation")
    for _ in range(12):
        await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.closet_door")
        await home.physical("light.kitchen", "on")
        await home.physical("sensor.water_flow", "5")
        await home.wait(600)
        await home.physical("light.kitchen", "off")
        await home.physical("sensor.water_flow", "0")
    assert home.alerts == ["deter"] and home.mode == "service"
    freezer.move_to("2026-10-22 00:00:00-07:00")
    await home.physical("binary_sensor.cleaners_day", "off")
    freezer.move_to("2026-10-22 09:00:00-07:00")
    await home.wait(30)
    assert home.mode == "vacant", "service mode ended with the sensor"
    # Nobody explained the back door at 1 a.m. yesterday, so the house is still a little suspicious: a door on its own
    # would be a verify, but after that it is a deter.
    await home.physical("binary_sensor.back_door")
    assert home.rules() == ["return_visit", "exterior_door_opened"]
    assert home.alerts == ["deter", "deter"]


async def test_guests_staying_on_a_helper_and_on_the_calendar(house, freezer):
    """Friends stay for the weekend; you switch on a Guests staying helper, and a 'Guest:' event covers the Friday
    they arrive. Either one is guest mode. When you switch the helper off, guest mode lasts two hours, and until the
    house has been quiet for an hour, the same as after a calendar event."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-23 10:00:00-07:00")
    await home.calendar("Guest: Sam and Alex arrive", "2026-10-23 10:00:00", "2026-10-23 12:00:00")
    await home.physical("input_boolean.guests_staying", "on")
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion")
    home.hass.states.async_set("calendar.house", "off", {"friendly_name": "House"})
    # Long enough that the event alone would have let go: two hours past its end, and an hour of quiet.
    await home.wait(5 * 3600)
    assert home.mode == "guest", "the helper holds it after the event"
    await home.pulse("binary_sensor.kitchen_presence", "binary_sensor.fridge_door")
    await home.physical("input_boolean.guests_staying", "off")
    await home.wait(110 * 60)
    await home.pulse("binary_sensor.back_door")
    await home.wait(40 * 60)
    assert home.mode == "guest" and home.alerts == [], "two hours are up, but the back door was forty minutes ago"
    await home.wait(21 * 60)
    assert home.mode == "vacant"
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["verify"]


async def test_letting_the_plumber_in_from_the_app(house, freezer):
    """Away, you unlock the front door from the app for the plumber. An unlock from Home Assistant lets
    someone in, like a code: the plumber's visit is quiet, however long the job takes. Half an hour after they go
    out the front door, the house is vacant."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 10:00:00-07:00")
    await home.hass.services.async_call("lock", "unlock", {"entity_id": "lock.front_door"}, blocking=True, context=Context(user_id=RESIDENT))
    await home.hass.async_block_till_done()
    assert home.mode == "guest"
    await home.pulse("binary_sensor.front_door", "binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.fridge_door")
    await home.physical("sensor.water_flow", "8")
    await home.physical("sensor.water_flow", "0")
    await home.wait(3 * 3600)
    assert home.mode == "guest" and home.alerts == []
    await home.pulse("binary_sensor.front_door")
    await home.wait(31 * 60)
    assert home.mode == "vacant"


async def test_opening_the_garage_from_the_app_for_a_delivery(house, freezer):
    """Away, you open the garage from the app so a parcel can go inside. The garage door's own contact sensor
    reports the opening with no trace of the command; Home Assistant opening a garage door, gate or door lets
    someone in, like an unlock from the app. But a garage door doesn't say whether anyone came in, so guest mode
    lasts the two hours of the guest clock rather than holding until a door opens."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 14:00:00-07:00")
    await home.hass.services.async_call("cover", "open_cover", {"entity_id": "cover.garage"}, blocking=True, context=Context(user_id=RESIDENT))
    await home.hass.async_block_till_done()
    assert home.mode == "guest"
    await home.physical("binary_sensor.garage_door")
    await home.pulse("binary_sensor.driveway_motion", "binary_sensor.garage_motion")
    await home.physical("binary_sensor.garage_door", "off")
    assert home.alerts == []
    await home.wait(2 * 3600 + 60)
    assert home.mode == "vacant"


async def test_a_pet_on_weak_motion_sensors(house, freezer):
    """The dog is home alone between sitter visits. Its motion sensors are set to weak, which cannot open an
    incident on their own: six hours of a dog wandering is nothing."""
    pet_sensors = ("binary_sensor.living_motion", "binary_sensor.hall_motion", "binary_sensor.bedroom_motion")
    home = await house(weak=pet_sensors)
    await home.vacation()
    for _ in range(72):
        await home.pulse(*pet_sensors)
        await home.wait(300)
    assert home.alerts == [] and home.coordinator.engine.current is None


async def test_the_pet_sitter_leaves_and_the_dog_cannot_hold_guest_mode(house, freezer):
    """A Guest event for the sitter. After they leave, the dog's motion is not activity, so guest mode ends two
    hours after the event and an hour of quiet later; a break-in that night is scored as one."""
    pet_sensors = ("binary_sensor.living_motion", "binary_sensor.hall_motion")
    home = await house(weak=pet_sensors)
    await home.vacation()
    freezer.move_to("2026-10-21 08:00:00-07:00")
    await home.calendar("Guest: Pet sitter", "2026-10-21 08:00:00", "2026-10-21 08:30:00")
    await home.pulse("binary_sensor.front_door", "binary_sensor.kitchen_presence")
    await home.wait(30 * 60)
    home.hass.states.async_set("calendar.house", "off", {"friendly_name": "House"})
    for _ in range(40):
        await home.pulse(*pet_sensors)
        await home.wait(300)
    assert home.mode == "vacant"
    await home.physical("binary_sensor.back_door")
    await home.pulse("binary_sensor.kitchen_presence")
    assert home.alerts[-1] == "alarm"


async def test_a_forced_service_mode_goes_by_the_night_window(house, freezer):
    """You force service mode for a week of builders and forget it. Nobody works in the house at night: inside the
    night window the house is vacant and watched, and the next morning it's service mode again."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 08:00:00-07:00")
    await home.hass.services.async_call("siem", "set_house_mode", {"mode": "service"}, blocking=True)
    await home.wait(30)
    assert home.mode == "service"
    freezer.move_to("2026-10-21 23:30:00-07:00")
    await home.wait(30)
    assert home.mode == "vacant" and home.night
    await home.physical("binary_sensor.back_door")
    assert home.alerts == ["deter"]
    freezer.move_to("2026-10-22 07:00:00-07:00")
    await home.wait(30)
    assert home.mode == "service"
    assert home.hass.states.get("select.siem_house_mode_override").state == "service"


async def test_a_door_that_counted_for_nothing_leaves_the_next_one_free(house, freezer):
    """On the cleaners' day they leave by the front door, worth nothing in service mode, and the Workday sensor is
    switched off a minute later. Someone at the front door two minutes after that is in an empty house, and counts."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 13:00:00-07:00")
    await home.physical("binary_sensor.cleaners_day", "on")
    await home.wait(30)
    assert home.mode == "service"
    await home.pulse("binary_sensor.front_door")
    await home.wait(60)
    await home.physical("binary_sensor.cleaners_day", "off")
    await home.wait(120)
    await home.pulse("binary_sensor.front_door")
    assert home.rules() == ["exterior_door_opened"] and home.alerts == ["verify"]


async def test_the_dogs_weak_sensor_doesnt_use_up_the_porch(house, freezer):
    """The doorbell's motion sensor is set to weak because the dog trips it from the window. It fires alone, which
    can't open an incident; half a minute later the doorbell camera sees a person. The porch counts in full, the two
    sources agreeing."""
    home = await house(weak=("binary_sensor.porch_motion",))
    await home.vacation()
    await home.pulse("binary_sensor.porch_motion")
    assert home.coordinator.engine.current is None
    await home.wait(30)
    await home.pulse("binary_sensor.porch_person")
    assert home.coordinator.engine.current.contributions[-1].points == pytest.approx(13)


async def test_a_mode_change_first_noticed_by_a_sensor_is_still_published(house, freezer):
    """Your half hour of grace runs out and, before the next tick, the TV's plug happens to report. The house is
    vacant, and says so, with the alarm mode recommended for it."""
    home = await house()
    await home.leave("resident", "partner")
    await home.wait(29 * 60)
    assert home.mode == "family"
    freezer.tick(timedelta(minutes=2))
    await home.physical("sensor.tv_power", "3")
    await home.wait(10 * 60)
    assert home.mode == "vacant"
    assert home.hass.states.get("sensor.siem_recommended_alarm_mode").state == "armed_away"


# --- Home Assistant doing things ----------------------------------------------------------------------------------


async def test_lights_switched_by_area_that_report_late_are_not_a_hand_on_the_switch(house, freezer):
    """An automation turns on the bedroom by area, and the bulb reports twenty seconds later, its command's context
    long gone. Home Assistant switched it, so nobody is at the switch; the same goes for "all"."""
    home = await house()
    await home.vacation()

    @callback
    def nothing(call: ServiceCall) -> None:
        """A light integration that takes the command and reports the bulb later, on its own."""

    home.hass.services.async_register("scenario", "turn_on", nothing)
    await home.hass.services.async_call("scenario", "turn_on", {"area_id": "bedroom"}, blocking=True)
    await home.wait(20)
    await home.physical("light.bedroom")
    await home.hass.services.async_call("scenario", "turn_on", {"entity_id": "all"}, blocking=True)
    await home.wait(20)
    await home.physical("light.kitchen")
    assert home.rules() == [] and home.alerts == []
    # By hand, a minute later, it counts.
    await home.wait(60)
    await home.physical("light.hallway")
    assert home.rules() == ["light_physical"]


async def test_presence_simulation_on_vacation(house, freezer):
    """Presence Simulation replays an evening: lights, the lamp's smart plug (whose power reading follows the
    switch a little later with no context of its own) and the TV (whose separate plug sees the power)."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 18:30:00-07:00")
    simulation = await home.hass.auth.async_create_system_user("Presence Simulation")
    for _ in range(4):
        context = Context(user_id=simulation.id)
        await home.ha("light.living_ceiling", "on", context)
        await home.ha("switch.lamp_plug", "on", context)
        await home.ha("media_player.tv", "on", context)
        await home.wait(45)
        await home.physical("sensor.lamp_plug_power", "9")
        await home.physical("sensor.tv_power", "140")
        await home.wait(1800)
        for entity_id in ("light.living_ceiling", "switch.lamp_plug", "media_player.tv"):
            await home.ha(entity_id, "off", Context(user_id=simulation.id))
        await home.physical("sensor.lamp_plug_power", "0")
        await home.physical("sensor.tv_power", "2")
    assert home.alerts == [] and home.coordinator.engine.current is None


async def test_scheduled_automations_and_slow_lights(house, freezer):
    """A sunset automation turns on the porch flood and the hallway light; the hallway light reports back after
    twenty seconds, long after its command's context is stale. Later an evening scene lights the bedroom by
    area, naming no light; each light it switches carries the scene's context. None of it is a person."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 18:10:00-07:00")
    sunset = Context()
    await home.ha("light.porch_flood", "on", sunset)
    home.hass.bus.async_fire("call_service", {"domain": "light", "service": "turn_on", "service_data": {"entity_id": "light.hallway"}}, context=sunset)
    await home.wait(20)
    await home.physical("light.hallway")
    await home.wait(3600)
    await home.hass.services.async_call("scenario", "area_on", {"area_id": "bedroom"}, blocking=True, context=Context())
    await home.hass.async_block_till_done()
    assert home.hass.states.get("light.bedroom").state == "on"
    assert home.alerts == [] and home.coordinator.engine.current is None


async def test_apple_home_from_far_away(house, freezer):
    """Your partner, away too, turns on the bedroom light from Apple Home to check on things. HomeKit Bridge is Home
    Assistant acting on a service call, like the app or a voice assistant."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 20:00:00-07:00")
    await home.ha("light.bedroom", "on")
    await home.ha("light.living_ceiling", "on", Context(user_id=RESIDENT))
    assert home.alerts == [] and home.coordinator.engine.current is None


async def test_an_app_that_bypasses_home_assistant(house, freezer):
    """A known limit: a light switched by its own app or hub (a Hue schedule, Matter from another controller)
    leaves no trace in Home Assistant and looks like someone at the switch: a verify."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 19:00:00-07:00")
    await home.physical("light.bedroom")
    assert home.alerts == ["verify"]


# --- The house itself ---------------------------------------------------------------------------------------------


async def test_a_zwave_restart(house, freezer):
    """Z-Wave JS restarts: every sensor drops out for forty seconds and comes back where it was, the bedroom
    window included, which had been left open."""
    home = await house()
    await home.vacation()
    sensors = ("binary_sensor.back_door", "binary_sensor.front_door", "binary_sensor.bedroom_window", "binary_sensor.hall_motion", "binary_sensor.fridge_door")
    for entity_id in sensors:
        await home.physical(entity_id, "unavailable")
    await home.wait(40)
    for entity_id in sensors:
        await home.physical(entity_id, "on" if entity_id == "binary_sensor.bedroom_window" else "off")
    await home.wait(300)
    assert home.alerts == [] and home.coordinator.engine.current is None


async def test_sensors_dropping_out_one_by_one_count_once(house, freezer):
    """Sensors SIEM can't tell share a hub drop out a minute apart and stay out. Half an hour on, the first one alone
    stays below verify; the others count two thirds as much again, once, not four times: a verify, never the alarm and
    the siren."""
    home = await house()
    await home.vacation()
    for entity_id in ("binary_sensor.back_door", "binary_sensor.front_door", "binary_sensor.hall_motion", "binary_sensor.kitchen_presence", "binary_sensor.bedroom_motion"):
        await home.physical(entity_id, "unavailable")
        await home.wait(60)
    await home.wait(10 * 60)
    assert home.rules() == [], "back within half an hour, it wouldn't have mattered"
    await home.wait(25 * 60)
    offline = [c.points for c in home.coordinator.engine.current.contributions if c.rule_id == "sensor_offline"]
    assert round(sum(offline)) == 25
    assert home.alerts == ["verify"] and not home.trigger_seen


async def test_a_flaky_sensor_counts_once_an_hour(house, freezer):
    """The bedroom window's sensor drops out for three minutes every ten. One sensor alone is below verify, and it
    counts once an hour, not every time, so it never alerts at all."""
    home = await house()
    await home.vacation()
    for _ in range(12):
        await home.physical("binary_sensor.bedroom_window", "unavailable")
        await home.wait(3 * 60)
        await home.physical("binary_sensor.bedroom_window", "off")
        await home.wait(7 * 60)
    assert home.alerts == []


async def test_a_sensor_that_died_before_a_restart_is_still_reported(house, freezer):
    """On vacation, the back door's sensor dies while SIEM is reloading. It never goes from working to unavailable
    while SIEM watches, but it's offline all the same: half an hour on it counts, and after an hour of an empty house
    it's an outage alert."""
    home = await house()
    await home.vacation()
    hass = home.hass
    assert await hass.config_entries.async_unload(home.entry.entry_id)
    hass.states.async_set("binary_sensor.back_door", "unavailable", {"friendly_name": "Back Door", "device_class": "door"})
    assert await hass.config_entries.async_setup(home.entry.entry_id)
    await hass.async_block_till_done()
    await home.wait(29 * 60)
    assert home.rules() == []
    await home.wait(2 * 60)
    assert home.rules() == ["sensor_offline"]
    await home.wait(3600)
    assert "outage" in home.alerts


async def test_sensors_that_died_while_you_were_home_are_a_repair_job(house, freezer):
    """The bedroom motion sensor's battery dies on Monday; on Tuesday everyone leaves. That isn't someone breaking
    in: no outage alert when the house empties, and the digest says which sensors are down."""
    home = await house()
    await home.physical("binary_sensor.bedroom_motion", "unavailable")
    await home.wait(3 * 3600)
    await home.vacation()
    await home.wait(3 * 3600)
    assert home.alerts == []
    digest = await home.hass.services.async_call("siem", "run_digest", {"preview": True}, blocking=True, return_response=True)
    assert "Unavailable, so SIEM can't see through them: Bedroom Motion (since Oct 19, 12:00)." in digest["message"]


async def test_a_restart_does_not_make_an_old_outage_news_again(house, freezer):
    """On vacation the back door's sensor dies: one outage alert an hour later. Home Assistant restarts that night
    with the sensor still dead: it is the same outage, not news."""
    home = await house()
    await home.vacation()
    await home.physical("binary_sensor.back_door", "unavailable")
    await home.wait(2 * 3600)
    assert home.alerts == ["outage"], "one sensor alone is below verify; the outage in an empty house is told once"
    hass = home.hass
    assert await hass.config_entries.async_unload(home.entry.entry_id)
    assert await hass.config_entries.async_setup(home.entry.entry_id)
    await hass.async_block_till_done()
    await home.wait(3 * 3600)
    assert home.alerts == ["outage"]
    await home.physical("binary_sensor.back_door", "off")
    await home.physical("binary_sensor.back_door", "unavailable")
    await home.wait(2 * 3600)
    assert home.alerts == ["outage", "outage"], "back and gone again is a new outage"


async def test_an_entity_removed_from_home_assistant_is_left_out(house, freezer):
    """You took the hall motion sensor out of Home Assistant but not out of SIEM. It isn't offline, it's gone:
    nothing scores and nothing is told, and a repair says to take it out of SIEM's settings."""
    home = await house()
    hass = home.hass
    er.async_get(hass).async_remove("binary_sensor.hall_motion")
    hass.states.async_remove("binary_sensor.hall_motion")
    assert await hass.config_entries.async_reload(home.entry.entry_id)
    await hass.async_block_till_done()
    await home.vacation()
    await home.wait(3 * 3600)
    assert home.alerts == [] and home.rules() == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"missing_entities_{home.entry.entry_id}")
    assert issue is not None and "binary_sensor.hall_motion" in issue.translation_placeholders["entities"]


async def test_motion_from_blinds_home_assistant_moved(house, freezer):
    """An automation closes the kitchen blinds at sunset in an empty house, and the presence sensor sees them move.
    That's Home Assistant's doing. Someone in the kitchen a few minutes later still counts."""
    home = await house()
    await home.vacation()
    await home.hass.services.async_call("cover", "close_cover", {"entity_id": "cover.kitchen_blinds"}, blocking=True, context=Context())
    await home.wait(6)
    await home.physical("binary_sensor.kitchen_presence", "on")
    await home.wait(60)
    await home.physical("binary_sensor.kitchen_presence", "off")
    assert home.alerts == [] and home.rules() == []
    await home.wait(5 * 60)
    await home.physical("binary_sensor.kitchen_presence", "on")
    assert home.rules() == ["interior_occupied"]


async def test_a_guest_leaving_is_announced(house, freezer):
    """The friend who stays over sometimes comes by while you're away, then leaves: guest mode holds half an hour
    for their phone, then the house is vacant, and a house mode notification says so."""
    home = await house()
    await home.vacation()
    await home.physical("device_tracker.friend_phone", "home")
    assert home.mode == "guest"
    await home.physical("device_tracker.friend_phone", "not_home")
    for _ in range(31):
        await home.wait(60)
    assert home.mode == "vacant"
    changes = notifications(home.events, "house_mode")
    assert changes and changes[-1]["previous_house_mode"] == "guest" and changes[-1]["house_mode"] == "vacant"
    assert changes[-1]["message"].startswith("Guest to vacant: ")


async def test_a_long_outage_on_vacation(house, freezer):
    """Three sensors SIEM can't tell share a hub die on the second day away: one verify for all of them half an hour
    on, and one outage alert an hour in."""
    home = await house()
    await home.vacation()
    for entity_id in ("binary_sensor.back_door", "binary_sensor.front_door", "binary_sensor.hall_motion"):
        await home.physical(entity_id, "unavailable")
    await home.wait(31 * 60)
    assert home.alerts == ["verify"]
    await home.wait(3 * 3600)
    assert home.alerts == ["verify", "outage"]


# --- The review of the house mode and outage work ---------------------------------------------------------------------


async def test_a_picked_lock_at_night_is_still_a_break_in(house, freezer):
    """3 a.m., everyone asleep, nobody up. Most locks report a key or a picked lock from outside the same way as the
    thumb-turn inside: a hand unlock. With nobody up first, it is break glass, and with everyone in bed it goes
    straight to alarm before the door even opens."""
    freezer.move_to("2026-10-21 03:00:00-07:00")
    home = await house()
    assert home.mode == "family" and home.night
    await home.lock_event("Manual unlock operation")
    assert home.alerts == ["break_glass", "alarm"]
    await home.physical("binary_sensor.front_door")
    await home.pulse("binary_sensor.hall_motion")
    await home.wait(60)
    assert home.trigger


async def test_a_key_with_the_family_home_and_awake_is_a_deter(house, freezer):
    """6 p.m., the family home and nobody moving for a while: a key in the front door is break glass, but with
    people home and awake it goes to deter, an urgent push with no siren."""
    freezer.move_to("2026-10-21 18:00:00-07:00")
    home = await house()
    assert home.mode == "family" and not home.night
    await home.wait(20 * 60)
    await home.lock_event("Manual unlock operation")
    assert home.alerts == ["break_glass", "deter"]
    await home.wait(120)
    assert not home.trigger_seen


async def test_a_key_right_after_a_resident_comes_home_is_theirs(house, freezer):
    """On vacation, a resident comes home early: their phone reports home, then she unlocks the front door with their key.
    The key is theirs, not break glass."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 15:00:00-07:00")
    await home.arrive("resident")
    await home.lock_event("Manual unlock operation")
    await home.physical("binary_sensor.front_door")
    assert "break_glass" not in home.alerts and home.alerts == []


async def test_a_key_before_the_phone_reports_home_is_still_called_off(house, freezer):
    """On vacation, a resident comes home with their key before their phone joins the Wi-Fi. Break glass goes out at once, but
    their phone reporting home inside the alarm grace brings the score down before the alarm trigger turns on."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 15:00:00-07:00")
    await home.lock_event("Manual unlock operation")
    assert home.alerts == ["break_glass", "alarm"]
    await home.wait(30)
    await home.arrive("resident")
    await home.wait(120)
    assert not home.trigger_seen and home.score == 0


async def test_the_thumb_turn_keeps_someone_up_on_their_way_out(house, freezer):
    """3 a.m.: someone walks down the hall, takes a minute and a half at the door, turns the thumb-turn and goes out.
    The hall motion alone was too long ago to say someone was up; the thumb-turn just after it keeps them up."""
    freezer.move_to("2026-10-21 03:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.hall_motion")
    await home.wait(90)
    await home.lock_event("Manual unlock operation")
    await home.wait(100)
    await home.physical("binary_sensor.front_door")
    assert home.alerts == [] and home.rules() == []


async def test_a_dead_sensor_stays_offline_through_its_integration_reloading(house, freezer):
    """On vacation the back door's sensor dies, and then its integration reloads: the entity goes away for a moment
    and comes back, still unavailable. It is the same outage, and an hour on it's an outage alert."""
    home = await house()
    await home.vacation()
    hass = home.hass
    attrs = dict(hass.states.get("binary_sensor.back_door").attributes)
    await home.physical("binary_sensor.back_door", "unavailable")
    await home.wait(180)
    since = home.coordinator.offline.since["binary_sensor.back_door"]
    hass.states.async_remove("binary_sensor.back_door")
    await hass.async_block_till_done()
    hass.states.async_set("binary_sensor.back_door", "unavailable", attrs)
    await hass.async_block_till_done()
    assert home.coordinator.offline.since["binary_sensor.back_door"] == since
    assert "binary_sensor.back_door" not in home.coordinator.missing
    await home.wait(3600)
    assert home.alerts == ["outage"]


async def test_a_sensor_removed_for_good_is_left_out_at_once(house, freezer):
    """The back door's sensor is dead, then you delete it from Home Assistant: no outage alert for it an hour on."""
    home = await house()
    await home.vacation()
    hass = home.hass
    await home.physical("binary_sensor.back_door", "unavailable")
    await home.wait(180)
    er.async_get(hass).async_remove("binary_sensor.back_door")
    hass.states.async_remove("binary_sensor.back_door")
    await hass.async_block_till_done()
    assert "binary_sensor.back_door" in home.coordinator.missing
    assert "binary_sensor.back_door" not in home.coordinator.offline.since
    await home.wait(3600)
    assert "outage" not in home.alerts


async def _restart_with_back_door_restored(home, entry_state: ConfigEntryState) -> None:
    """Restart SIEM with the back door left as Home Assistant's restored placeholder, its integration in ``entry_state``."""
    hass = home.hass
    owner = hass.config_entries.async_entries("scenario")[0]
    owner.mock_state(hass, entry_state)
    assert await hass.config_entries.async_unload(home.entry.entry_id)
    attrs = {**hass.states.get("binary_sensor.back_door").attributes, "restored": True}
    hass.states.async_set("binary_sensor.back_door", "unavailable", attrs)
    assert await hass.config_entries.async_setup(home.entry.entry_id)
    await hass.async_block_till_done()


async def test_an_unreachable_device_of_a_running_integration_is_offline_first(house, freezer):
    """Home Assistant restarts while you're away, and the back door's sensor can't be reached: its integration is
    running, but it has only Home Assistant's placeholder. That may be a dead device rather than one taken out, so it's
    an outage with its alert first; only two hours on does it count as no longer provided."""
    home = await house()
    await home.vacation()
    await _restart_with_back_door_restored(home, ConfigEntryState.LOADED)
    await home.wait(31 * 60)
    assert home.rules() == ["sensor_offline"] and not home.coordinator.missing
    await home.wait(3600)
    assert home.alerts == ["outage"]
    await home.wait(3600)
    assert home.coordinator.missing == {"binary_sensor.back_door": "no longer provided by its integration"}
    assert "binary_sensor.back_door" not in home.coordinator.offline.since
    assert ir.async_get(home.hass).async_get_issue(DOMAIN, f"missing_entities_{home.entry.entry_id}") is not None


async def test_an_integration_that_failed_to_start_leaves_an_outage(house, freezer):
    """The back door's integration is retrying its setup: its sensor is offline, however long it takes."""
    home = await house()
    await home.vacation()
    await _restart_with_back_door_restored(home, ConfigEntryState.SETUP_RETRY)
    await home.wait(3 * 3600)
    assert not home.coordinator.missing
    assert "binary_sensor.back_door" in home.coordinator.offline.since and home.alerts == ["outage"]


async def test_a_disabled_entity_is_left_out_until_it_is_enabled_again(house, freezer):
    """You disable the hall motion sensor: SIEM leaves it out and a repair lists it. Enabled again and reporting, it's
    watched again and the repair goes."""
    home = await house()
    hass = home.hass
    issue_id = f"missing_entities_{home.entry.entry_id}"
    er.async_get(hass).async_update_entity("binary_sensor.hall_motion", disabled_by=er.RegistryEntryDisabler.USER)
    await home.wait(3600)
    assert home.coordinator.missing == {"binary_sensor.hall_motion": "disabled"}
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    er.async_get(hass).async_update_entity("binary_sensor.hall_motion", disabled_by=None)
    await home.physical("binary_sensor.hall_motion", "on")
    assert not home.coordinator.missing
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_coming_home_through_a_nearby_zone(house, freezer):
    """You're out all afternoon; on the way home your phone passes the Neighborhood zone. You come in the back door
    and your phone reports home a moment later: away since it left home, so it's an arrival and takes the points off."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 17:55:00-07:00")
    await home.physical("device_tracker.resident_phone", "Neighborhood")
    await home.physical("person.resident", "Neighborhood")
    await home.wait(5 * 60)
    await home.physical("binary_sensor.back_door")
    assert home.score > 0
    await home.wait(30)
    await home.arrive("resident")
    assert "family_arrival" in home.rules() and home.score == 0


async def test_member_lights_of_a_group_or_scene_home_assistant_switched(house, freezer):
    """An automation turns on a light group and a scene, and their member bulbs report twenty seconds later with
    contexts of their own: Home Assistant switched them, so nobody is at a switch."""
    home = await house()
    await home.vacation()
    hass = home.hass
    hass.states.async_set("light.downstairs", "off", {"entity_id": ["light.kitchen", "light.hallway"], "friendly_name": "Downstairs"})
    hass.states.async_set("scene.bedtime", "unknown", {"entity_id": ["light.bedroom"], "friendly_name": "Bedtime"})

    @callback
    def nothing(call: ServiceCall) -> None:
        """A group or scene that takes the command; its members report later, on their own."""

    hass.services.async_register("scenario", "turn_on", nothing)
    for target in ("light.downstairs", "scene.bedtime"):
        await hass.services.async_call("scenario", "turn_on", {"entity_id": target}, blocking=True)
    await home.wait(20)
    for light in ("light.kitchen", "light.hallway", "light.bedroom"):
        await home.physical(light)
    assert home.rules() == [] and home.alerts == []


async def test_one_presence_sensors_two_radars_are_one_source(house, freezer):
    """A kitchen mmWave sensor has a radar for moving targets and one for still ones, as two entities of one device.
    Both firing is one sensor's opinion: no corroboration, the room scores 50."""
    home = await house()
    hass = home.hass
    owner = hass.config_entries.async_entries("scenario")[0]
    sensor = dr.async_get(hass).async_get_or_create(config_entry_id=owner.entry_id, identifiers={("scenario", "kitchen_mmwave")}, name="Kitchen mmWave")
    for entity_id in ("binary_sensor.kitchen_presence", "binary_sensor.kitchen_presence_still"):
        er.async_get(hass).async_update_entity(entity_id, device_id=sensor.id)
    await home.vacation()
    await home.physical("binary_sensor.kitchen_presence")
    await home.wait(10)
    await home.physical("binary_sensor.back_door")
    await home.wait(310)
    await home.physical("binary_sensor.kitchen_presence", "off")
    await home.physical("binary_sensor.kitchen_presence_still")
    await home.physical("binary_sensor.kitchen_presence")
    occupied = [c for c in home.coordinator.engine.current.contributions if c.rule_id == "interior_occupied"]
    assert [round(c.points / c.multiplier) for c in occupied] == [50, 50], "never 65: one device doesn't corroborate itself"
    assert not any("corroborated" in c.detail for c in occupied)


async def test_who_is_home_is_announced_once_per_change(house, freezer):
    """Each change of who is home is one notification: none at setup or a reload, one when a sensor report is the
    first to see it, one when you force a mode."""
    home = await house()
    assert notifications(home.events, "house_mode") == []
    await home.leave("resident", "partner")
    await home.wait(29 * 60)
    freezer.tick(timedelta(minutes=2))
    await home.physical("sensor.tv_power", "3")
    await home.wait(10 * 60)
    assert await home.hass.config_entries.async_reload(home.entry.entry_id)
    await home.hass.async_block_till_done()
    await home.wait(60)
    await home.hass.services.async_call("siem", "set_house_mode", {"mode": "guest"}, blocking=True)
    await home.wait(60)
    changes = notifications(home.events, "house_mode")
    assert [(n["previous_house_mode"], n["house_mode"]) for n in changes] == [("family", "vacant"), ("vacant", "guest")]
    assert [n["message"] for n in changes] == ["Family to vacant: nobody is home.", "Vacant to guest: guest was set by hand."]
    assert all(n["incident"] is None for n in changes)


async def test_who_left_while_siem_was_down_is_announced_once_it_is_back(house, freezer):
    """SIEM is down for an hour while the family goes out: back, it announces family to vacant once, saying it
    happened while it was restarting. Down and back with nothing changed, it says nothing."""
    home = await house()
    hass = home.hass
    assert await hass.config_entries.async_unload(home.entry.entry_id)
    await home.leave("resident", "partner")
    await home.wait(60 * 60)
    assert await hass.config_entries.async_setup(home.entry.entry_id)
    await hass.async_block_till_done()
    changes = notifications(home.events, "house_mode")
    assert [(n["previous_house_mode"], n["house_mode"]) for n in changes] == [("family", "vacant")]
    assert changes[0]["message"].splitlines() == ["Family to vacant: nobody is home.", "It changed while Home Assistant or SIEM was restarting."]
    assert await hass.config_entries.async_reload(home.entry.entry_id)
    await hass.async_block_till_done()
    await home.wait(60)
    assert len(notifications(home.events, "house_mode")) == 1


async def test_why_someone_let_in_stopped_counting_goes_with_its_own_change(house, freezer):
    """The house-sitter, let in with their code, goes out; their phone is still on the Wi-Fi, so guest mode holds and
    nothing is announced. When the phone leaves too, the change says nothing about the code."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 12:00:00-07:00")
    before = len(notifications(home.events, "house_mode"))
    await home.code(slot=4)
    await home.pulse("binary_sensor.front_door")
    await home.physical("device_tracker.friend_phone", "home")
    await home.wait(3600)
    await home.pulse("binary_sensor.front_door")
    await home.wait(31 * 60)
    assert home.mode == "guest" and not home.coordinator.modes.guests_inside
    await home.physical("device_tracker.friend_phone", "not_home")
    await home.wait(31 * 60)
    changes = notifications(home.events, "house_mode")[before:]
    assert [(n["previous_house_mode"], n["house_mode"]) for n in changes] == [("vacant", "guest"), ("guest", "vacant")]
    assert "let in" not in changes[-1]["message"]


# --- The escalation review --------------------------------------------------------------------------------------------


async def test_an_alarm_holds_after_the_burglar_goes_still(house, freezer):
    """The burglar comes in by day and then stands still. The score drops below alarm in about eight minutes and below
    deter in about eighteen, which lets the panel's trigger go (the panel latches by itself), but the incident stays an
    alarm for half an hour."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 10:15:00-07:00")
    await home.physical("binary_sensor.back_door")
    await home.pulse("binary_sensor.kitchen_presence")
    await home.wait(60)
    assert home.trigger
    await home.wait(10 * 60)
    assert home.trigger, "below alarm, but not calm yet"
    await home.wait(10 * 60)
    assert not home.trigger, "the trigger goes once the score is back below deter"
    assert home.coordinator.tier == "alarm"
    await home.wait(30 * 60)
    assert home.coordinator.tier == "deter"


async def test_a_hub_going_down_in_an_empty_house(house, freezer):
    """The Zigbee stick is unplugged while everyone is away: every sensor on it goes at once. Five minutes on, that's
    one hub down, a deter, not a pile of sensors offline; and none of them counts again on its own half an hour on."""
    home = await house()
    await home.vacation()
    groups = home.coordinator._hub_groups()
    assert len(groups) == 1
    [sensors] = groups.values()
    for entity_id in sensors:
        await home.physical(entity_id, "unavailable")
    await home.wait(60)
    assert home.rules() == [], "a restart or a reload takes a hub down for a moment"
    await home.wait(5 * 60)
    assert home.rules() == ["hub_offline"] and home.alerts == ["deter"]
    await home.wait(40 * 60)
    assert home.rules() == ["hub_offline"]
    assert home.coordinator.store.offline["hubs"] == list(groups)


async def test_a_hub_going_down_at_night_with_everyone_asleep(house, freezer):
    freezer.move_to("2026-10-21 02:00:00-07:00")
    home = await house()
    [sensors] = home.coordinator._hub_groups().values()
    for entity_id in sensors:
        await home.physical(entity_id, "unavailable")
    await home.wait(6 * 60)
    assert home.alerts == ["verify"]


async def test_a_few_sensors_of_a_hub_dropping_out_is_not_the_hub(house, freezer):
    """A battery or two dying is maintenance: below verify, however many sensors the hub has."""
    home = await house()
    await home.vacation()
    for entity_id in ("binary_sensor.bedroom_window", "binary_sensor.garage_motion"):
        await home.physical(entity_id, "unavailable")
    await home.wait(10 * 60)
    assert home.rules() == []
    await home.wait(25 * 60)
    assert "hub_offline" not in home.rules() and home.alerts == ["verify"]


async def test_back_at_the_gate_the_next_night(house, freezer):
    """1 a.m. on Monday, someone opens the side gate of the empty house, a verify; the incident fades. On Tuesday night
    the gate opens again: on its own another verify, but it's someone coming back, which makes it a deter."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-20 01:00:00-07:00")
    await home.pulse("binary_sensor.side_gate")
    assert home.alerts == ["verify"]
    for _ in range(8):
        await home.wait(1800)
    assert home.coordinator.engine.current is None
    freezer.move_to("2026-10-21 00:30:00-07:00")
    await home.wait(30)
    await home.pulse("binary_sensor.side_gate")
    assert home.rules() == ["return_visit", "gate_opened"]
    assert home.alerts == ["verify", "deter"]


async def test_someone_out_in_the_yard_holds_the_doors_for_half_an_hour_at_most(house, freezer):
    """2 a.m., you let the dog out. Your own signs out there keep the yard yours, but not forever: whatever keeps
    happening out there half an hour on counts, so an intruder can't hide behind someone who went out."""
    freezer.move_to("2026-10-21 02:00:00-07:00")
    home = await house()
    await home.pulse("binary_sensor.hall_motion", "binary_sensor.kitchen_presence")
    await home.wait(40)
    await home.pulse("binary_sensor.back_door")
    for _ in range(5):
        await home.wait(5 * 60)
        await home.pulse("binary_sensor.backyard_motion")
    assert home.rules() == []
    for _ in range(3):
        await home.wait(5 * 60)
        await home.pulse("binary_sensor.backyard_motion")
    assert "exterior_occupied" in home.rules()


async def test_a_chatty_presence_sensor_is_turned_down_by_itself(house, freezer):
    """Nobody labels anything. The kitchen's presence sensor goes off by itself every few minutes in an empty house:
    after the first, each counts for less, and once the incident has faded the sensor is turned down a little."""
    home = await house()
    await home.vacation()
    for _ in range(4):
        await home.pulse("binary_sensor.kitchen_presence")
        await home.wait(310)
    assert home.alerts == ["deter"]
    for _ in range(12):
        await home.wait(1800)
    assert home.coordinator.engine.current is None
    assert home.coordinator.store.weights == {"binary_sensor.kitchen_presence": 0.95}
    assert home.coordinator.store.weight_changes[-1]["label"] == "noise"
    # And it drifts back by itself.
    for _ in range(60):
        await home.wait(86400)
    assert home.coordinator.store.weights["binary_sensor.kitchen_presence"] > 0.98


async def test_a_presence_sensor_that_sees_the_neighbours_all_evening(house, freezer):
    """The kitchen's presence sensor picks up the neighbours' stairwell every five minutes for four hours in an empty
    house. One deter, then SIEM is used to it: the incident fades and closes, and no other opens."""
    home = await house()
    await home.vacation()
    for _ in range(48):
        await home.pulse("binary_sensor.kitchen_presence")
        await home.wait(305)
    assert home.alerts == ["deter"]
    assert home.coordinator.engine.current is None


# --- Eventual security ------------------------------------------------------------------------------------------------


async def test_a_door_and_then_a_motion_sensor_sets_off_the_panel(house, freezer):
    """The back door of the empty house, then the hall's motion sensor a minute later: 83, an alarm. In the minute's
    grace before the trigger the score decays to 79, but nobody came home to explain it: the trigger turns on."""
    home = await house()
    await home.vacation()
    freezer.move_to("2026-10-21 10:15:00-07:00")
    await home.physical("binary_sensor.back_door")
    await home.wait(60)
    await home.pulse("binary_sensor.hall_motion")
    assert home.alerts[-1] == "alarm" and not home.trigger
    await home.wait(60)
    assert home.score < 80
    assert home.trigger


async def _night_visit(home, day: int, *entity_ids: str) -> None:
    """At 1 a.m. on the given October day, someone at the empty house; then the incident runs its course."""
    home.freezer.move_to(f"2026-10-{day} 01:00:00-07:00")
    await home.wait(30)
    await home.pulse(*entity_ids)


async def _fade(home) -> None:
    for _ in range(8):
        await home.wait(1800)
    assert home.coordinator.engine.current is None


async def test_a_week_of_casing_makes_a_door_an_alarm(house, freezer):
    """Someone tries the side gate on Monday night, the storage box on Tuesday, the gate again on Wednesday: each a
    verify or a deter, each growing. On Thursday night the back door opening on its own, a deter in a calm week, is
    an alarm."""
    home = await house()
    await home.vacation()
    await _night_visit(home, 20, "binary_sensor.side_gate")
    assert home.alerts == ["verify"]
    await _fade(home)
    await _night_visit(home, 21, "binary_sensor.stairs_storage")
    assert home.rules() == ["return_visit", "outbuilding_opened"] and home.alerts[-1] == "deter"
    tuesday = home.score
    await _fade(home)
    await _night_visit(home, 22, "binary_sensor.side_gate")
    assert home.alerts[-1] == "deter" and home.score > tuesday, "coming back again counts for more"
    await _fade(home)
    assert home.hass.states.get("sensor.siem_suspicion").state != "0"
    await _night_visit(home, 23, "binary_sensor.back_door")
    assert home.rules() == ["return_visit", "exterior_door_opened"]
    assert home.alerts[-1] == "alarm"
    await home.wait(60)
    assert home.trigger


async def test_a_door_at_night_in_a_calm_week_is_a_deter(house, freezer):
    home = await house()
    await home.vacation()
    await _night_visit(home, 23, "binary_sensor.back_door")
    assert home.rules() == ["exterior_door_opened"] and home.alerts == ["deter"]


async def test_the_fox_every_night_adds_no_suspicion(house, freezer):
    """A fox crosses the back yard every night, setting off its motion sensor again and again for half an hour. Someone
    merely seen outside makes the house no more suspicious, and the sensor going on and on is turned down. A gate the
    sixth night counts as it would in a calm week."""
    home = await house()
    await home.vacation()
    for day in range(20, 25):
        home.freezer.move_to(f"2026-10-{day} 01:00:00-07:00")
        await home.wait(30)
        for _ in range(4):
            await home.pulse("binary_sensor.backyard_motion")
            await home.wait(610)
        await _fade(home)
    assert home.coordinator.suspicion.level(home.coordinator.now()) == 0
    await _night_visit(home, 25, "binary_sensor.side_gate")
    assert home.rules() == ["gate_opened"]


async def test_a_false_alarm_takes_back_what_it_added(house, freezer):
    """The gate on Monday night was the neighbour fetching a ball. Labelling it takes it out of the house suspicion."""
    home = await house()
    await home.vacation()
    await _night_visit(home, 20, "binary_sensor.side_gate")
    incident = home.coordinator.incident_id
    await _fade(home)
    assert home.coordinator.suspicion.level(home.coordinator.now()) > 0
    home.coordinator.label("false_alarm", incident)
    assert home.coordinator.suspicion.level(home.coordinator.now()) == 0
    await _night_visit(home, 21, "binary_sensor.side_gate")
    assert home.rules() == ["gate_opened"]
