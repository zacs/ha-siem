"""House suspicion: kinds of sign add up over days; repeats of one kind saturate."""

import pytest

from custom_components.siem.core.suspicion import (
    KIND_ENTRY,
    KIND_INSIDE,
    KIND_LOCK,
    KIND_OUTSIDE,
    KIND_PERIMETER,
    SUSPICION_HALF_LIFE_S,
    Suspicion,
    kinds_of,
)

DAY = 86400.0


def test_kinds_of_rules():
    assert kinds_of(["gate_opened", "outbuilding_opened", "exterior_door_opened", "return_visit"]) == {KIND_PERIMETER, KIND_ENTRY}


def test_a_kind_counts_once_per_incident_and_saturates():
    s = Suspicion()
    assert s.add([KIND_PERIMETER, KIND_PERIMETER], 0) == {KIND_PERIMETER: 15.0}
    s.add([KIND_PERIMETER], 0)
    assert s.add([KIND_PERIMETER], 0) == {}
    assert s.level(0) == 30.0


def test_variety_adds_up_where_volume_does_not():
    same, varied = Suspicion(), Suspicion()
    for day in range(4):
        same.add([KIND_PERIMETER], day * DAY)
    varied.add([KIND_PERIMETER], 0)
    varied.add([KIND_ENTRY], DAY)
    varied.add([KIND_INSIDE], 2 * DAY)
    varied.add([KIND_LOCK], 3 * DAY)
    assert same.level(4 * DAY) < varied.level(4 * DAY)


def test_someone_seen_outside_adds_only_alongside_something_else():
    s = Suspicion()
    assert s.add([KIND_OUTSIDE], 0) == {}
    assert s.add([KIND_OUTSIDE, KIND_PERIMETER], 0) == {KIND_OUTSIDE: 5.0, KIND_PERIMETER: 15.0}


def test_it_halves_every_two_days():
    s = Suspicion()
    s.add([KIND_ENTRY], 0)
    assert s.level(SUSPICION_HALF_LIFE_S) == pytest.approx(10.0)
    assert s.level(30 * DAY) == 0


def test_remove_takes_back_what_is_left_of_an_incident():
    s = Suspicion()
    added = s.add([KIND_ENTRY], 0)
    s.add([KIND_PERIMETER], DAY)
    s.remove(added, 0, 2 * DAY)
    assert set(s.levels(2 * DAY)) == {KIND_PERIMETER}


def test_store_round_trip_and_garbage():
    s = Suspicion()
    s.add([KIND_ENTRY], 100)
    restored = Suspicion()
    restored.restore(s.as_dict())
    assert restored.level(100) == 20.0
    garbled = Suspicion()
    garbled.restore({"at": "x", "levels": []})
    garbled.restore({"at": 1.0, "levels": {"nonsense": 5, KIND_ENTRY: 999, KIND_OUTSIDE: True}})
    assert garbled.levels(1.0) == {KIND_ENTRY: 40.0}


def test_seeded_from_visits_before_0_0_8():
    s = Suspicion()
    s.seed_from_visits([[0, 10], [DAY, DAY + 10], [-30 * DAY, -30 * DAY]], DAY + 10)
    assert s.levels(DAY + 10)[KIND_PERIMETER] == pytest.approx(15 * 0.5**0.5 + 15, abs=0.1)
