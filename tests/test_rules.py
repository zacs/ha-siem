"""Rule definitions, per-mode points, night multiplier and validation."""

import pytest

from custom_components.siem.core.rules import (
    DEFAULT_CHAINS,
    DEFAULT_RULES,
    MODES,
    TAG_EXTERIOR,
    EngineSettings,
    RuleConfigError,
    chain_factor,
    validate_rule_config,
    validate_settings,
)


def test_default_points_follow_the_design_table():
    assert DEFAULT_RULES["exterior_door_opened"].points == {"vacant": 40, "guest": 0, "service": 0, "family": 0, "night": 40}
    assert DEFAULT_RULES["pin_not_allowed"].points == {"vacant": 30, "guest": 30, "service": 30, "family": 20, "night": 20}
    for removed in ("untrusted_user", "light_homekit", "person_interior_camera", "person_exterior_camera"):
        assert removed not in DEFAULT_RULES
    assert len(DEFAULT_RULES) == 17


def test_only_locks_score_with_someone_trusted_home_and_awake():
    for mode in ("guest", "service", "family"):
        scoring = {r.id for r in DEFAULT_RULES.values() if r.points[mode] > 0}
        assert scoring == {"pin_not_allowed", "keypad_lockout"} | ({"manual_unlock"} if mode == "family" else set()), mode


def test_a_key_is_break_glass_in_every_mode():
    """At least alarm with nobody up, at least deter with the family awake; the coordinator tops it up. Guests and
    service people are expected to have a key."""
    assert DEFAULT_RULES["manual_unlock"].points == {"vacant": 80, "guest": 0, "service": 0, "family": 50, "night": 80}


def test_night_watches_like_an_empty_house_but_never_outages():
    for rule in DEFAULT_RULES.values():
        if rule.tag in ("exterior", "interior") and rule.id != "load_residual":
            assert rule.points["night"] == rule.points["vacant"], rule.id
    assert DEFAULT_RULES["sensor_offline"].points["night"] == 0
    assert DEFAULT_RULES["load_residual"].points["night"] == 0


@pytest.mark.parametrize("mode,expected", [("vacant", 40), ("guest", 0), ("service", 0), ("family", 0)])
def test_per_mode_point_selection(mode, expected):
    assert DEFAULT_RULES["exterior_door_opened"].points_for(mode) == expected


def test_the_night_column_is_for_the_family_or_guests_in_bed():
    offline = DEFAULT_RULES["sensor_offline"]
    assert offline.points_for("family", night=True) == offline.points_for("guest", night=True) == 0
    assert offline.points_for("vacant", night=True) == 15, "an empty house keeps its own column at night"
    unlock = DEFAULT_RULES["manual_unlock"]
    assert unlock.points_for("family") == 50 and unlock.points_for("family", night=True) == 80
    assert DEFAULT_RULES["interior_occupied"].points_for("family", night=True) == 50


def test_night_multiplies_exterior_only():
    exterior = DEFAULT_RULES["exterior_door_opened"]
    interior = DEFAULT_RULES["interior_occupied"]
    perimeter = DEFAULT_RULES["keypad_lockout"]
    assert exterior.tag == TAG_EXTERIOR
    assert exterior.points_for("vacant", night=True) == 60
    assert interior.points_for("vacant", night=True) == 50
    assert perimeter.points_for("vacant", night=True) == 40
    assert DEFAULT_RULES["exterior_occupied"].points_for("vacant", night=True) == 15


def test_validation_merges_overrides():
    rules = validate_rule_config({"gate_opened": {"points": {"vacant": 10, "guest": 1, "service": 1, "family": 0, "night": 5}}})
    assert rules["gate_opened"].points_for("vacant") == 10
    assert rules["gate_opened"].tag == DEFAULT_RULES["gate_opened"].tag
    assert rules["exterior_door_opened"] is DEFAULT_RULES["exterior_door_opened"]


def test_validation_rejects_unknown_modes():
    with pytest.raises(RuleConfigError, match="unknown modes"):
        validate_rule_config({"gate_opened": {"points": {**dict.fromkeys(MODES, 1), "party": 5}}})


def test_validation_rejects_missing_points():
    with pytest.raises(RuleConfigError, match="missing points"):
        validate_rule_config({"gate_opened": {"points": {"vacant": 10}}})
    with pytest.raises(RuleConfigError, match="no points"):
        validate_rule_config({"gate_opened": {}})


def test_validation_rejects_unknown_rules_and_bad_numbers():
    with pytest.raises(RuleConfigError, match="unknown rule"):
        validate_rule_config({"nope": {"points": dict.fromkeys(MODES, 1)}})
    with pytest.raises(RuleConfigError, match="must be a number"):
        validate_rule_config({"gate_opened": {"points": {**dict.fromkeys(MODES, 1), "vacant": "x"}}})
    with pytest.raises(RuleConfigError, match="negative"):
        validate_rule_config({"gate_opened": {"points": {**dict.fromkeys(MODES, 1), "vacant": -1}}})


def test_chain_factor_picks_strongest_match():
    assert chain_factor(DEFAULT_CHAINS, ["exterior_door_opened"], "interior_occupied") == 1.5
    assert chain_factor(DEFAULT_CHAINS, ["manual_unlock"], "interior_occupied") == 2.0
    assert chain_factor(DEFAULT_CHAINS, ["gate_opened"], "interior_occupied") == 1.0
    assert chain_factor(DEFAULT_CHAINS, [], "interior_occupied") == 1.0


def test_settings_validation():
    settings = validate_settings({"half_life_min": 10, "verify": 15, "manual_unlock_then_any": 3})
    assert settings.half_life_min == 10
    assert settings.thresholds["verify"] == 15
    assert {c.id: c.factor for c in settings.chains()}["manual_unlock_then_any"] == 3
    assert EngineSettings().thresholds == {"verify": 20, "deter": 50, "alarm": 80}
    with pytest.raises(RuleConfigError, match="increase"):
        validate_settings({"verify": 90})
