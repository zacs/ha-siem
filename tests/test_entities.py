"""Strength derivation, door heuristics and resident expansion."""

from custom_components.siem.core.entities import (
    EntityInfo,
    derive_strength,
    effective_strength,
    expand_residents,
    is_exterior_area,
    is_gate,
    is_interior_door_name,
    is_mailbox,
    is_person_detector,
    occupancy_candidates,
    opening_kind,
    runs_on_its_own,
    split_openings,
)


def test_strength_from_device_class_and_platform():
    assert derive_strength("occupancy", "mqtt") == "strong"
    assert derive_strength("presence", "esphome") == "strong"
    assert derive_strength("motion", "zha") == "medium"
    assert derive_strength("sound", "zha") == "weak"
    assert derive_strength("motion", "bayesian") == "strong"
    assert derive_strength(None, "template") == "weak"


def test_override_wins_only_when_valid():
    assert effective_strength({"strength": "medium"}) == "medium"
    assert effective_strength({"strength": "medium", "strength_override": "strong"}) == "strong"
    assert effective_strength({"strength": "medium", "strength_override": "huge"}) == "medium"
    assert effective_strength({}) == "weak"


def test_interior_door_heuristic_and_perimeter_exclusion():
    assert is_interior_door_name("binary_sensor.kitchen_fridge_door")
    assert is_interior_door_name("binary_sensor.contact_3", "Pantry Cupboard")
    assert not is_interior_door_name("binary_sensor.front_door", "Front Door")
    entities = [
        EntityInfo("binary_sensor.front_door", "binary_sensor", "door", "zha", "Front Door"),
        EntityInfo("binary_sensor.fridge", "binary_sensor", "door", "zha", "Fridge"),
        EntityInfo("binary_sensor.closet_3", "binary_sensor", "opening", "zha", "Contact 3"),
        EntityInfo("binary_sensor.garage", "binary_sensor", "garage_door", "zha", "Garage"),
        EntityInfo("binary_sensor.motion", "binary_sensor", "motion", "zha", "Motion"),
    ]
    perimeter, interior = split_openings(entities)
    assert perimeter == ["binary_sensor.front_door", "binary_sensor.garage"]
    assert interior == ["binary_sensor.fridge", "binary_sensor.closet_3"]
    assert occupancy_candidates(entities) == ["binary_sensor.motion"]


def test_gate_person_and_exterior_heuristics():
    assert is_gate("binary_sensor.side_gate")
    assert is_gate("binary_sensor.contact_7", "Back Gate")
    assert not is_gate("binary_sensor.front_door")
    assert not is_gate("binary_sensor.zigbee_gateway_tamper", "Gateway")
    assert not is_gate("binary_sensor.tailgate", "Truck Tailgate")
    assert not is_person_detector("binary_sensor.personal_office_motion")
    assert is_person_detector("binary_sensor.doorbell_people_detected")
    assert is_person_detector("binary_sensor.driveway_person_occupancy")
    assert is_exterior_area("Back Yard") and is_exterior_area("Driveway")
    assert not is_exterior_area("Living Room")


def test_things_you_open_outdoors_are_told_apart_by_name():
    assert is_interior_door_name("binary_sensor.shed_door") and is_interior_door_name("binary_sensor.contact_9", "Storage Box")
    assert is_interior_door_name("binary_sensor.mailbox") and not is_interior_door_name("binary_sensor.front_door")
    perimeter, things = split_openings(
        [
            EntityInfo("binary_sensor.front_door", "binary_sensor", "door", "zha", "Front Door"),
            EntityInfo("binary_sensor.contact_1", "binary_sensor", "door", "zha", "Garden Shed"),
            EntityInfo("binary_sensor.contact_2", "binary_sensor", "opening", "zha", "Mail Box"),
        ]
    )
    assert perimeter == ["binary_sensor.front_door"] and things == ["binary_sensor.contact_1", "binary_sensor.contact_2"]
    assert is_mailbox("binary_sensor.mailbox") and is_mailbox("binary_sensor.contact_3", "Parcel Box") and is_mailbox(None, "Letterbox")
    assert is_mailbox("binary_sensor.mail_box") and is_mailbox(None, "Post Box") and is_mailbox(None, "Mailboxes")
    assert not is_mailbox("binary_sensor.shed_door", "Garden Shed")
    assert not is_mailbox("binary_sensor.email_alert"), "the start of a word: not email"
    # Only at the start of a word, so a finished basement is no shed and the dishwasher no storage.
    assert is_interior_door_name("binary_sensor.contact_8", "Sheds")
    assert not is_interior_door_name("binary_sensor.finished_basement_door", "Finished Basement Door")


def test_opening_kind_tells_doors_from_windows_garages_and_gates():
    assert opening_kind(None, "binary_sensor.front_door", "Front door") == "door"
    assert opening_kind("door", "binary_sensor.contact_4", "Contact 4") == "door"
    assert opening_kind("garage_door", "binary_sensor.contact_5", None) == "garage"
    assert opening_kind("door", "binary_sensor.garage_entry", "Garage entry") == "garage"
    assert opening_kind("window", "binary_sensor.contact_6", None) == "window"
    assert opening_kind("opening", "binary_sensor.kitchen_window", None) == "window"
    assert opening_kind("door", "binary_sensor.side_gate", "Side gate") == "gate"


def test_resident_expansion_reads_person_attributes():
    residents = expand_residents(
        {
            "person.alice": {"device_trackers": ["device_tracker.alice_phone", "device_tracker.car"], "user_id": "u-alice"},
            "person.bob": {"device_trackers": ["device_tracker.car"], "user_id": None},
            "person.kid": {},
        }
    )
    assert residents.trackers == ["device_tracker.alice_phone", "device_tracker.car"]
    assert residents.user_ids == ["u-alice"]
    # Each tracker's person, the first to list it: a shared car belongs to whoever has it first.
    assert residents.owners == {"device_tracker.alice_phone": "person.alice", "device_tracker.car": "person.alice"}


def test_appliances_that_run_on_their_own():
    assert runs_on_its_own("sensor.laundry_room_hot_water_heater_power", "Power")
    assert runs_on_its_own("sensor.kitchen_refrigerator_electric_consumption_w")
    assert runs_on_its_own("sensor.plug_3_power", None, "Garage Freezer")
    assert runs_on_its_own("sensor.basement_sump_pump_power")
    assert not runs_on_its_own("sensor.tv_power", "Living Room TV")
    assert not runs_on_its_own("sensor.kettle_power", "Upstairs Kettle"), "ups only as a word of its own"
    assert not runs_on_its_own("sensor.coffee_maker_power")
    # A media or AV rack is a TV and an amplifier someone switches on; a server rack still says server.
    assert not runs_on_its_own("sensor.media_rack_power", "AV Rack")
    assert runs_on_its_own("sensor.rack_power", "Server Rack")
    assert runs_on_its_own(None, "Ice Maker") and runs_on_its_own(None, "Water Softener") and runs_on_its_own(None, "Sump")
    assert not runs_on_its_own(None, "Office Lamp"), "ice only as a word of its own"

