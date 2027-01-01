"""Rule definitions, per-mode point selection, chains and config validation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

MODE_VACANT, MODE_GUEST, MODE_SERVICE, MODE_FAMILY = "vacant", "guest", "service", "family"
# The house mode is who is home.
HOUSE_MODES: tuple[str, ...] = (MODE_VACANT, MODE_GUEST, MODE_SERVICE, MODE_FAMILY)
# Night is not a house mode but an adjustment to one. With the family or guests home it means they are in bed, and
# rules score the points table's fifth column, NIGHT, instead of the mode's.
NIGHT = "night"
OCCUPIED: tuple[str, ...] = (MODE_FAMILY, MODE_GUEST)
# The points columns: one per house mode, and night with someone home.
MODES: tuple[str, ...] = (*HOUSE_MODES, NIGHT)
TAG_EXTERIOR, TAG_INTERIOR, TAG_PERIMETER, TAG_TAMPER = "exterior", "interior", "perimeter", "tamper"

NIGHT_MULTIPLIER = 1.5


@dataclass(frozen=True)
class Rule:
    """A scoring rule: what it is called, what it is tagged, points per mode."""

    id: str
    tag: str
    points: Mapping[str, float]
    description: str = ""

    def points_for(self, mode: str, night: bool = False) -> float:
        """Return the points this rule scores in ``mode``, by day or at night.

        At night the family or guests at home are in bed, so the rule scores its night column; an empty house keeps
        its own. Exterior rules count 1.5 times at night, whoever is home.
        """
        base = float(self.points[NIGHT if night and mode in OCCUPIED else mode])
        if night and self.tag == TAG_EXTERIOR:
            base *= NIGHT_MULTIPLIER
        return base


def _rule(rule_id: str, tag: str, pts: tuple[float, ...], description: str) -> Rule:
    return Rule(rule_id, tag, dict(zip(MODES, pts, strict=True)), description)


DEFAULT_RULES: dict[str, Rule] = {
    r.id: r
    for r in (
        # Points are (vacant, guest, service, family, night). With anyone trusted at home and awake, SIEM stays quiet
        # about what happens in the house, which is what the house is for, and only speaks up about lock trouble.
        # Night with the family or guests home (they are in bed) watches the yard, doors and windows like an empty
        # house, but the coordinator lets a door or the yard count only when nobody was up first, and the inside only
        # right after an entry that counted.
        _rule("exterior_door_opened", TAG_EXTERIOR, (40, 0, 0, 0, 40), "An exterior door or window opened"),
        _rule("gate_opened", TAG_EXTERIOR, (30, 0, 0, 0, 30), "A gate opened"),
        _rule("outbuilding_opened", TAG_EXTERIOR, (30, 0, 0, 0, 30), "A shed, storage box or the like outside the house opened"),
        _rule("door_csi_motion", TAG_EXTERIOR, (5, 0, 0, 0, 5), "Someone was at a door that did not open"),  # see CORROBORATING
        _rule("exterior_occupied", TAG_EXTERIOR, (10, 0, 0, 0, 10), "Someone is outside"),
        _rule("interior_occupied", TAG_INTERIOR, (50, 0, 0, 0, 50), "Someone is in a room"),
        _rule("interior_door_opened", TAG_INTERIOR, (40, 0, 0, 0, 40), "A fridge, cabinet, drawer or closet opened"),
        _rule("light_physical", TAG_INTERIOR, (45, 0, 0, 0, 45), "A light was turned on at the switch"),
        # Appliances, water and power only back up other signs: a fridge, a water heater or an ice maker runs on its
        # own, so on their own they never open an incident, and they score low (see CORROBORATING).
        _rule("appliance_on", TAG_INTERIOR, (15, 0, 0, 0, 15), "An appliance turned on"),
        _rule("water_flow", TAG_INTERIOR, (15, 0, 0, 0, 15), "Water is running"),
        _rule("load_residual", TAG_INTERIOR, (10, 0, 0, 0, 0), "The house is drawing power nothing explains"),
        # Break glass: someone opened a door with a key. It escalates at once, to alarm in an empty house or at night with
        # everyone in bed, to deter with the family home and awake; the coordinator adds what it takes to get there, so
        # these points are the least it scores. Guests and service people are expected to have a key. A lock turned by
        # hand with someone up inside is the thumb-turn and scores nothing. 0 in a mode turns break glass off there.
        _rule("manual_unlock", TAG_PERIMETER, (80, 0, 0, 50, 80), "A door was unlocked with a key"),
        _rule("pin_not_allowed", TAG_PERIMETER, (30, 30, 30, 20, 20), "A lock was unlocked with a code that is disabled"),
        _rule("keypad_lockout", TAG_PERIMETER, (40, 40, 40, 30, 30), "A keypad locked out after bad codes"),
        # Below verify: one sensor dropping out is usually a battery or the Wi-Fi. Several going together add up to a
        # verify (see OFFLINE_MORE_SHARE), and an outage that began while the house was empty is
        # told after an hour.
        _rule("sensor_offline", TAG_TAMPER, (15, 0, 0, 0, 0), "A sensor went offline"),
        # A whole hub going silent at once (a Zigbee or Z-Wave stick, a bridge): every sensor on it is blind, which is
        # when nothing else can score. A deter in an empty house, a verify at night with people home; with anyone
        # trusted up and about it is their maintenance, or a power cut they can see.
        _rule("hub_offline", TAG_TAMPER, (50, 0, 0, 0, 30), "A hub went offline with all its sensors"),
        # Someone probing the house again after the last few days had other incidents in an empty house or at night:
        # casing it. Scores the house suspicion (see core/suspicion.py), up to these points: a door in an empty house
        # at night is an alarm on its own after a week of visits, a gate a deter.
        _rule("return_visit", TAG_PERIMETER, (30, 0, 0, 0, 30), "Someone was back at the house after other visits in the last few days"),
    )
}

# Rules that say someone may be inside the house.
INSIDE_EVIDENCE: frozenset[str] = frozenset(
    {"exterior_door_opened", "interior_occupied", "interior_door_opened", "light_physical", "manual_unlock", "pin_not_allowed"}
)
# Rules that only back up other signs: they never open an incident, and add to one only once it holds one of the rules
# they need. Appliances, water and power switch themselves on, so they need someone inside first. A Wi-Fi motion
# sensor at a door is easily fooled, so it needs someone seen, a gate, a door or a lock first.
CORROBORATING: dict[str, frozenset[str]] = {
    "appliance_on": INSIDE_EVIDENCE,
    "water_flow": INSIDE_EVIDENCE,
    "load_residual": INSIDE_EVIDENCE,
    "door_csi_motion": INSIDE_EVIDENCE | {"gate_opened", "outbuilding_opened", "exterior_occupied", "keypad_lockout"},
}
# More sensors going offline in the same incident, after the first: two thirds as much again, once.
OFFLINE_MORE_SHARE = 2 / 3

SUPPRESSOR_FAMILY_ARRIVAL = -60.0
SUPPRESSOR_LET_IN = -40.0
SUPPRESSOR_DESCRIPTIONS = {
    "family_arrival": "A resident arrived home",
    "guest_arrival": "A guest arrived",
    "let_in": "Someone was let in, with a code or from Home Assistant",
}


def describe(rules: Mapping[str, Rule], rule_id: str) -> str:
    """Return the plain description of a rule or suppressor."""
    rule = rules.get(rule_id)
    return rule.description if rule else SUPPRESSOR_DESCRIPTIONS.get(rule_id, rule_id)


@dataclass(frozen=True)
class Chain:
    """A pair of rules that, fired in order within a window, amplify the second."""

    id: str
    first: frozenset[str]
    second: frozenset[str] | None
    factor: float

    def matches(self, previous: Iterable[str], rule_id: str) -> bool:
        """Return True when ``rule_id`` follows one of ``previous`` in this chain."""
        if self.second is not None and rule_id not in self.second:
            return False
        return any(p in self.first for p in previous)


DEFAULT_CHAINS: tuple[Chain, ...] = (
    Chain("entry_then_occupied", frozenset({"exterior_door_opened", "door_csi_motion"}), frozenset({"interior_occupied"}), 1.5),
    Chain("gate_then_entry", frozenset({"gate_opened"}), frozenset({"exterior_door_opened", "door_csi_motion"}), 1.5),
    Chain("occupied_then_activity", frozenset({"interior_occupied"}), frozenset({"light_physical", "appliance_on", "interior_door_opened"}), 1.5),
    Chain("manual_unlock_then_any", frozenset({"manual_unlock"}), None, 2.0),
    Chain("hub_offline_then_entry", frozenset({"hub_offline"}), frozenset({"exterior_door_opened", "door_csi_motion", "interior_occupied"}), 1.5),
)
# Signs of someone probing the outside of the house. One of them in an empty house or at night, with the house
# suspicion raised by earlier incidents, scores return_visit.
PROBING: frozenset[str] = frozenset(
    {"gate_opened", "outbuilding_opened", "door_csi_motion", "exterior_door_opened", "manual_unlock", "pin_not_allowed", "keypad_lockout"}
)
# The same sensor going off again soon counts for less each time, across incidents: REPEAT_FACTOR to the power of how
# many times it went off lately, each of those counting half as much every HABITUATION_HALF_LIFE_S. A presence sensor
# picking up the neighbours every five minutes is one sign repeated, and fades to nothing; a door opened once this
# morning counts nearly in full again by evening. Someone in a room also goes by the rule within an incident: motion
# in three rooms from one pet is one sign too (down to REPEAT_FLOOR). A second door is new evidence, and counts in
# full. Break glass sets its own points, and offline sensors already count once. Someone outside is the exception: it
# counts once per ten minutes at most, and someone who stays out there is meant to build up, slowly, to a verify and
# no further.
REPEAT_FACTOR = 0.5
HABITUATION_HALF_LIFE_S = 3600.0
REPEAT_FLOOR = 0.125
REPEAT_EXEMPT: frozenset[str] = frozenset({"manual_unlock", "sensor_offline", "hub_offline", "return_visit", "exterior_occupied"})
REPEAT_BY_RULE: frozenset[str] = frozenset({"interior_occupied"})


def chain_factor(chains: Iterable[Chain], previous: Iterable[str], rule_id: str) -> float:
    """Return the strongest chain multiplier for ``rule_id`` given earlier rules."""
    previous = list(previous)
    return max((c.factor for c in chains if c.matches(previous, rule_id)), default=1.0)


@dataclass
class EngineSettings:
    """Tunables of the scoring engine. Half-life, thresholds and chain factors can be changed in the options flow."""

    half_life_min: float = 15.0
    thresholds: dict[str, float] = field(default_factory=lambda: {"verify": 20.0, "deter": 50.0, "alarm": 80.0})
    chain_factors: dict[str, float] = field(default_factory=lambda: {c.id: c.factor for c in DEFAULT_CHAINS})
    chain_window_s: float = 300.0
    join_window_s: float = 300.0
    close_after_s: float = 1800.0
    close_below: float = 5.0
    # An incident holds a tier this long after its score was last at it, then steps down one tier at a time.
    tier_hold_min: float = 30.0
    timeline_cap: int = 10
    publish_interval_s: float = 30.0
    publish_delta: float = 1.0

    def chains(self) -> tuple[Chain, ...]:
        """Return the default chains with this settings' factors applied."""
        return tuple(Chain(c.id, c.first, c.second, float(self.chain_factors.get(c.id, c.factor))) for c in DEFAULT_CHAINS)


class RuleConfigError(ValueError):
    """Raised when a rule or engine configuration is not usable."""


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RuleConfigError(f"{what} must be a number, got {value!r}")
    if value < 0:
        raise RuleConfigError(f"{what} must not be negative")
    return float(value)


def validate_rule_config(config: Mapping[str, Mapping[str, Any]] | None, base: Mapping[str, Rule] = DEFAULT_RULES) -> dict[str, Rule]:
    """Merge point overrides ``{rule_id: {"points": {mode: pts}}}`` onto ``base``.

    Unknown rules and modes are rejected, and every override must carry a
    value for every mode so a half-edited rule cannot silently score zero.
    """
    rules = dict(base)
    for rule_id, entry in (config or {}).items():
        if rule_id not in base:
            raise RuleConfigError(f"unknown rule {rule_id!r}")
        points = entry.get("points") if isinstance(entry, Mapping) else None
        if not isinstance(points, Mapping):
            raise RuleConfigError(f"rule {rule_id!r} has no points")
        if unknown := set(points) - set(MODES):
            raise RuleConfigError(f"rule {rule_id!r} has unknown modes {sorted(unknown)}")
        if missing := set(MODES) - set(points):
            raise RuleConfigError(f"rule {rule_id!r} is missing points for {sorted(missing)}")
        merged = {mode: _number(points[mode], f"{rule_id}.{mode}") for mode in MODES}
        rules[rule_id] = Rule(rule_id, base[rule_id].tag, merged, base[rule_id].description)
    return rules


def validate_settings(config: Mapping[str, Any] | None) -> EngineSettings:
    """Build :class:`EngineSettings` from a stored options mapping."""
    settings = EngineSettings()
    config = config or {}
    if "half_life_min" in config:
        settings.half_life_min = _number(config["half_life_min"], "half_life_min") or settings.half_life_min
    if "tier_hold_min" in config:
        settings.tier_hold_min = _number(config["tier_hold_min"], "tier_hold_min")
    for tier in ("verify", "deter", "alarm"):
        if tier in config:
            settings.thresholds[tier] = _number(config[tier], tier)
    if list(settings.thresholds.values()) != sorted(settings.thresholds.values()):
        raise RuleConfigError("thresholds must increase from verify to alarm")
    for chain in DEFAULT_CHAINS:
        if chain.id in config:
            settings.chain_factors[chain.id] = _number(config[chain.id], chain.id)
    return settings
