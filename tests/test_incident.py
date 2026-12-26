"""Incident lifecycle, chains, suppressors, labels and publishing."""

import itertools

import pytest

from custom_components.siem.core import incident as incident_module
from custom_components.siem.core.incident import EVENT_CLOSED, EVENT_OPENED, EVENT_TIER_CHANGED, Incident, IncidentEngine, new_incident_id
from custom_components.siem.core.rules import DEFAULT_RULES, SUPPRESSOR_FAMILY_ARRIVAL, SUPPRESSOR_LET_IN, EngineSettings


@pytest.fixture
def engine():
    counter = itertools.count(1)
    return IncidentEngine(DEFAULT_RULES, EngineSettings(), {}, id_factory=lambda: f"inc{next(counter)}")


def test_opens_on_first_positive_contribution_only(engine):
    assert engine.add("exterior_door_opened", mode="family", now=0) is None
    assert engine.current is None
    contribution = engine.add("exterior_door_opened", mode="vacant", now=0, entity_id="binary_sensor.front", room="hall")
    assert contribution.points == 40
    assert engine.current.id == "inc1"
    assert engine.current.room == "hall"
    events = engine.evaluate(0)
    assert [e.kind for e in events] == [EVENT_OPENED, EVENT_TIER_CHANGED]
    assert events[1].tier == "verify"


def test_joins_within_window_and_opens_new_when_cold(engine):
    engine.add("gate_opened", mode="vacant", now=0)
    engine.add("exterior_door_opened", mode="vacant", now=200)
    assert len(engine.current.contributions) == 2
    # After the join window and once the score has decayed under the close threshold the next event is a new incident.
    engine.add("gate_opened", mode="vacant", now=200 + 6 * 3600)
    assert engine.current.id == "inc2"
    events = engine.evaluate(200 + 6 * 3600)
    assert [e.kind for e in events] == [EVENT_OPENED, EVENT_CLOSED, EVENT_OPENED, EVENT_TIER_CHANGED]


def test_still_hot_incident_keeps_joining_after_join_window(engine):
    engine.add("exterior_door_opened", mode="vacant", now=0)
    engine.add("light_physical", mode="vacant", now=600)
    assert engine.current.id == "inc1"


def test_closes_after_thirty_minutes_below_five(engine):
    engine.add("exterior_door_opened", mode="vacant", now=0)  # 40 points, below 5 after three half-lives
    engine.evaluate(0)
    assert EVENT_CLOSED not in [e.kind for e in engine.evaluate(30 * 60)], "back below verify, but not closed"
    low = 30 * 60
    while engine.score(low) >= 5:
        low += 60
    assert low > 45 * 60, "the loop really waited for the score to fall"
    engine.evaluate(low)
    # Climbing back above five starts the half hour over.
    engine.add("exterior_occupied", mode="vacant", now=low + 10 * 60)
    engine.evaluate(low + 10 * 60)
    assert engine.current.low_since is None
    low = low + 10 * 60
    while engine.score(low) >= 5:
        low += 60
    engine.evaluate(low)
    assert engine.evaluate(low + 29 * 60) == []
    events = engine.evaluate(low + 30 * 60)
    assert [e.kind for e in events] == [EVENT_CLOSED]
    assert engine.current is None
    assert engine.last_incident.closed == low + 30 * 60


def test_closing_the_open_incident_at_shutdown(engine):
    assert engine.close_open(0) == []
    engine.add("exterior_door_opened", mode="vacant", now=0)
    events = engine.close_open(60)
    assert [e.kind for e in events] == ["opened", EVENT_CLOSED]
    assert engine.current is None and engine.last_incident.closed == 60


def test_timeline_keeps_first_ten_events(engine):
    for i in range(14):
        engine.add("interior_occupied", mode="vacant", now=i, points=5, entity_id=f"binary_sensor.m{i}")
    assert len(engine.current.timeline) == 10
    assert engine.current.timeline[0]["entity_id"] == "binary_sensor.m0"
    assert len(engine.current.contributions) == 14


def test_chain_multipliers(engine):
    engine.add("exterior_door_opened", mode="vacant", now=0)
    occupied = engine.add("interior_occupied", mode="vacant", now=30)
    assert occupied.points == 75
    assert occupied.multiplier == 1.5
    light = engine.add("light_physical", mode="vacant", now=40)
    assert light.points == 45 * 1.5
    engine.add("manual_unlock", mode="vacant", now=50)
    tv = engine.add("appliance_on", mode="vacant", now=60)
    assert tv.points == 30


def test_a_chain_needs_its_first_rule_to_come_first(engine):
    """Someone already in the room when a door sensor fires did not come in through that door."""
    engine.add("interior_occupied", mode="vacant", now=0)
    engine.add("door_csi_motion", mode="vacant", now=200)
    again = engine.add("interior_occupied", mode="vacant", now=400)
    assert again.multiplier == 1.0


def test_open_with_reads_the_incident_a_rule_would_join(engine):
    assert not engine.open_with({"interior_occupied"}, 0)
    engine.add("exterior_occupied", mode="vacant", now=0)
    assert not engine.open_with({"interior_occupied"}, 10)
    engine.add("interior_occupied", mode="vacant", now=20)
    assert engine.open_with({"interior_occupied"}, 30)
    assert not engine.open_with({"interior_occupied"}, 20 + 4 * 3600), "long decayed and past the join window"


def test_chain_only_inside_window(engine):
    engine.add("gate_opened", mode="vacant", now=0)
    late = engine.add("exterior_door_opened", mode="vacant", now=301)
    assert late.multiplier == 1.0


def test_suppressors_and_person(engine):
    assert engine.suppress("family_arrival", SUPPRESSOR_FAMILY_ARRIVAL, now=0) is None
    engine.add("exterior_door_opened", mode="vacant", now=0)
    engine.suppress("let_in", SUPPRESSOR_LET_IN, now=1, detail="code used by Pat", person="Pat")
    assert engine.score(1) == 0
    assert engine.current.person == "Pat"
    assert engine.current.timeline[-1]["points"] == -40
    assert engine.current.last_event == 0


def test_an_arrival_explains_what_came_just_before(engine):
    def gate(now):
        return 30 * 0.5 ** (now / 900)

    engine.add("gate_opened", mode="vacant", now=0)
    engine.add("exterior_door_opened", mode="vacant", now=700)
    engine.add("interior_occupied", mode="vacant", now=760)
    assert engine.score(800) == 100
    arrival = engine.suppress("family_arrival", SUPPRESSOR_FAMILY_ARRIVAL, now=800, explain_s=600)
    # The door and the room in the ten minutes before are cancelled, well past the usual 60; the gate from thirteen
    # minutes earlier is not, and the two stay balanced as they decay.
    assert arrival.points < -100
    assert engine.score(800) == pytest.approx(gate(800), abs=0.01)
    assert engine.score(1400) == pytest.approx(gate(1400), abs=0.01)


def test_an_arrival_takes_at_least_sixty(engine):
    engine.add("door_csi_motion", mode="vacant", now=0)
    assert engine.suppress("family_arrival", SUPPRESSOR_FAMILY_ARRIVAL, now=10, explain_s=600).points == -60


def test_labels_adjust_weights_of_incident_rules(engine):
    engine.add("exterior_door_opened", mode="vacant", now=0)
    engine.add("light_physical", mode="vacant", now=1)
    incident, changes = engine.label("false_alarm")
    assert incident.labels == ["false_alarm"]
    assert changes == {"exterior_door_opened": (1.0, 0.9), "light_physical": (1.0, 0.9)}
    assert engine.weights["light_physical"] == 0.9
    with pytest.raises(ValueError):
        engine.label("bogus")


def test_label_by_id_after_close(engine):
    engine.add("exterior_door_opened", mode="vacant", now=0)
    engine.add("gate_opened", mode="vacant", now=6 * 3600)
    incident, _ = engine.label("real", "inc1")
    assert incident.id == "inc1"
    with pytest.raises(LookupError):
        engine.label("real", "missing")


def test_publish_gating(engine):
    assert engine.should_publish(0, 0, "none")
    assert not engine.should_publish(10, 0.5, "none")
    assert engine.should_publish(10, 25, "verify")
    assert not engine.should_publish(20, 26, "verify")
    assert not engine.should_publish(50, 25.5, "verify")
    assert engine.should_publish(50, 27, "verify")


def test_unknown_rule_is_rejected(engine):
    with pytest.raises(ValueError):
        engine.add("nope", mode="vacant", now=0)


def test_incidents_record_night_and_read_back_older_ones():
    engine = IncidentEngine(DEFAULT_RULES, EngineSettings(), {}, id_factory=lambda: "inc1")
    engine.add("exterior_door_opened", mode="guest", night=True, now=0)
    assert engine.current.night and engine.current.as_dict()["night"] is True
    assert engine.current.contributions[0].points == 60, "the night column, and 1.5 times outdoors"
    # 0.0.3 stored night with the family home as a mode; 0.0.4 as bedtime.
    old_mode = Incident.from_dict({"id": "a", "started": 0, "mode": "night"})
    assert (old_mode.mode, old_mode.night) == ("family", True)
    bedtime = Incident.from_dict({"id": "b", "started": 0, "mode": "guest", "bedtime": True})
    assert (bedtime.mode, bedtime.night) == ("guest", True)
    assert Incident.from_dict({"id": "c", "started": 0, "mode": "vacant", "night": False}).night is False


def test_incident_ids_are_never_all_digits(monkeypatch):
    """A template would turn 56594040 into a number, and an automation matching it in event_data would never match."""
    drawn = iter(["56594040", "5659404a"])
    monkeypatch.setattr(incident_module.secrets, "token_hex", lambda _n: next(drawn))
    assert new_incident_id() == "5659404a"
