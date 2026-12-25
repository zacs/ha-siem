"""Outages: counted once after a grace period, told about once, and remembered across restarts."""

from custom_components.siem.core.offline import OfflineTracker


def tracker() -> OfflineTracker:
    return OfflineTracker(grace_s=120, rescore_s=3600, break_glass_s=3600)


def test_an_outage_counts_once_after_the_grace_period():
    t = tracker()
    assert t.went_offline("binary_sensor.door", 0)
    assert not t.went_offline("binary_sensor.door", 50), "already offline"
    assert t.due(100) == []
    assert t.due(120) == ["binary_sensor.door"]
    assert t.due(500) == []


def test_a_flaky_sensor_counts_at_most_once_an_hour():
    t = tracker()
    t.went_offline("binary_sensor.window", 0)
    assert t.due(120) == ["binary_sensor.window"]
    t.back("binary_sensor.window")
    t.went_offline("binary_sensor.window", 600)
    assert t.due(800) == []
    t.back("binary_sensor.window")
    t.went_offline("binary_sensor.window", 4000)
    assert t.due(4200) == ["binary_sensor.window"]


def test_break_glass_only_for_outages_that_began_in_an_empty_house():
    """A sensor that died while people were home is a repair job, not a break-in, once they leave."""
    t = tracker()
    t.went_offline("binary_sensor.old", 0)
    t.went_offline("binary_sensor.new", 10_000)
    assert t.stale(20_000, empty_since=5_000) == ["binary_sensor.new"]
    assert t.stale(30_000, empty_since=5_000) == [], "once per outage"
    assert [e for e, _ in t.offline(30_000)] == ["binary_sensor.old", "binary_sensor.new"]


def test_a_restart_remembers_what_was_already_known():
    t = tracker()
    t.went_offline("binary_sensor.door", 0)
    t.due(200)
    t.stale(4000, empty_since=None)
    restored = tracker()
    restored.restore(t.as_dict())
    assert not restored.went_offline("binary_sensor.door", 9000), "the outage carries on, from when it began"
    assert restored.due(9200) == []
    assert restored.stale(9200, empty_since=None) == []
    restored.keep_only([])
    assert restored.since == {}


def test_restore_ignores_rubbish():
    t = tracker()
    t.restore({"since": {"a": "yesterday", "b": 5.0}, "counted": "b", "told": ["b", "c"], "last_counted": None})
    assert t.since == {"b": 5.0}
    assert t.stale(10_000, empty_since=None) == [], "b was already told about"
