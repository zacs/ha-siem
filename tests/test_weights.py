"""Weight adjustment floor and cap."""

import pytest

from custom_components.siem.core.weights import apply_label, damp_noise, effective_weight, heal, reset_weights, weight_for


def test_floor_and_cap():
    weights = {}
    for _ in range(40):
        apply_label(weights, ["a"], "false_alarm")
    assert weights["a"] == 0.5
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


def test_a_sensor_weight_multiplies_its_rules():
    weights = {"binary_sensor.hall": 0.5, "interior_occupied": 1.2, "sensor_offline": 0.9, "binary_sensor.window": 1.5}
    assert effective_weight(weights, "interior_occupied", "binary_sensor.hall") == 0.6
    assert effective_weight(weights, "interior_occupied", None) == 1.2
    assert effective_weight(weights, "sensor_offline", "binary_sensor.window") == 1.0, "one sensor offline stays below verify"


def test_a_label_on_the_floor_still_lets_a_break_in_reach_deter():
    weights: dict[str, float] = {}
    for _ in range(40):
        apply_label(weights, ["binary_sensor.back", "binary_sensor.hall"], "false_alarm")
    assert 40 * weights["binary_sensor.back"] + 75 * weights["binary_sensor.hall"] >= 50


def test_a_chatty_sensor_is_turned_down_and_a_door_that_opened_once_is_not():
    weights: dict[str, float] = {}
    changes = damp_noise(weights, {"binary_sensor.mmwave": 20, "binary_sensor.back": 5}, {"binary_sensor.mmwave": 4, "binary_sensor.back": 1})
    assert changes == {"binary_sensor.mmwave": (1.0, 0.95)}
    assert damp_noise(weights, {"binary_sensor.back": 40}, {"binary_sensor.back": 1}) == {}


def test_weights_drift_back_to_one():
    weights = {"binary_sensor.mmwave": 0.5, "binary_sensor.window": 1.5}
    heal(weights, 30)
    assert weights == {"binary_sensor.mmwave": 0.75, "binary_sensor.window": 1.25}
    heal(weights, 365)
    assert weights == {}
