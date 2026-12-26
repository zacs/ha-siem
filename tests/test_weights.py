"""Weight adjustment floor and cap."""

import pytest

from custom_components.siem.core.weights import apply_label, reset_weights, weight_for


def test_floor_and_cap():
    weights = {}
    for _ in range(40):
        apply_label(weights, ["a"], "false_alarm")
    assert weights["a"] == 0.3
    for _ in range(40):
        apply_label(weights, ["a"], "real")
    assert weights["a"] == 1.5


def test_each_label_moves_every_rule_once():
    weights = {}
    changes = apply_label(weights, ["a", "b", "a"], "false_alarm")
    assert changes == {"a": (1.0, 0.9), "b": (1.0, 0.9)}
    assert apply_label(weights, ["a"], "false_alarm") == {"a": (0.9, 0.81)}


def test_people_labels_never_lower_weights():
    weights = {"a": 0.9}
    assert apply_label(weights, ["a", "b"], "thats_me") == {}
    assert apply_label(weights, ["a", "b"], "guest") == {}
    assert weights == {"a": 0.9}
    assert weight_for(weights, "zzz") == 1.0
    reset_weights(weights)
    assert weights == {}
    with pytest.raises(ValueError):
        apply_label(weights, ["a"], "meh")


def test_one_offline_sensor_never_rises_to_verify():
    """sensor_offline is a bystander in a real break-in: "real" can't raise it past 1.0, "false alarm" still lowers it."""
    weights: dict[str, float] = {}
    for _ in range(6):
        apply_label(weights, ["sensor_offline", "interior_occupied"], "real")
    assert weight_for(weights, "sensor_offline") == 1.0
    assert weights["interior_occupied"] == 1.5
    assert 15 * weight_for(weights, "sensor_offline") < 20
    apply_label(weights, ["sensor_offline"], "false_alarm")
    assert weights["sensor_offline"] == 0.9
