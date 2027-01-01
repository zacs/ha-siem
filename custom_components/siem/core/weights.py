"""Weights: how much each sensor's signs count, moved by labels and by SIEM itself, and drifting back to 1.0.

A weight belongs to a sensor (its entity id), not to a rule: one chatty presence sensor or a door contact that bounces
is turned down without blunting every other sensor of its kind. Weights stored by rule before 0.0.7 still apply, as a
second factor, and drift back like the rest.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, MutableMapping

DEFAULT_WEIGHT = 1.0
# The lowest a sensor's weight goes: an exterior door and then someone inside (40 + 75 at the floor) still reach deter.
WEIGHT_FLOOR = 0.5
WEIGHT_CAP = 1.5
# Rules whose weight may be lowered but never raised past this. One sensor going offline must stay below verify
# whatever the label history: it is in a real break-in only as a bystander, and "real" on that incident is about the
# other signs.
RULE_WEIGHT_CAPS = {"sensor_offline": DEFAULT_WEIGHT}
# Every weight drifts back towards 1.0, halving its distance every 30 days: a sensor turned down for being chatty last
# winter is trusted again once it has been quiet, and nobody has to remember to reset anything.
HEAL_HALF_LIFE_DAYS = 30.0

LABEL_FALSE_ALARM, LABEL_THATS_ME, LABEL_GUEST, LABEL_REAL = "false_alarm", "thats_me", "guest", "real"
LABELS: tuple[str, ...] = (LABEL_FALSE_ALARM, LABEL_THATS_ME, LABEL_GUEST, LABEL_REAL)
LABEL_NAMES = {LABEL_FALSE_ALARM: "False alarm", LABEL_THATS_ME: "That's me", LABEL_GUEST: "Guest", LABEL_REAL: "Real"}
# Only labels about the sensors move weights. "That's me" and "guest" say the sensors were right and
# presence detection missed someone; lowering the weights for that would blunt the next real intrusion.
LABEL_FACTORS = {LABEL_FALSE_ALARM: 0.9, LABEL_REAL: 1.1}
# A label moves only the sensors that drove the incident, not every bystander in it.
LABEL_TOP_SOURCES = 2
# Nobody has to label anything. An incident that closes unlabelled without reaching alarm, mostly one sensor going off
# again and again, turns that sensor down a little: the chatty presence sensor that keeps opening incidents on its own.
# A door that opened once is left alone, however small the incident.
NOISE_FACTOR = 0.95
NOISE_SHARE = 0.5
NOISE_REPEATS = 3


def weight_for(weights: Mapping[str, float] | None, key: str) -> float:
    """Return the stored weight of ``key`` (a sensor, or a rule from before 0.0.7), 1.0 when it was never adjusted."""
    return float((weights or {}).get(key, DEFAULT_WEIGHT))


def ceiling(key: str) -> float:
    """Return the highest weight ``key`` may have."""
    return min(WEIGHT_CAP, RULE_WEIGHT_CAPS.get(key, WEIGHT_CAP))


def effective_weight(weights: Mapping[str, float] | None, rule_id: str, entity_id: str | None) -> float:
    """Return what a contribution of ``rule_id`` from ``entity_id`` is multiplied by: the sensor's weight times the rule's."""
    weight = weight_for(weights, rule_id) * (weight_for(weights, entity_id) if entity_id else DEFAULT_WEIGHT)
    return min(weight, RULE_WEIGHT_CAPS.get(rule_id, weight))


def top_sources(points: Mapping[str, float], limit: int = LABEL_TOP_SOURCES) -> list[str]:
    """Return the sensors with the most points, at most ``limit``."""
    ranked = sorted((e for e, p in points.items() if p > 0), key=lambda e: points[e], reverse=True)
    return ranked[:limit]


def _move(weights: MutableMapping[str, float], keys: Iterable[str], factor: float) -> dict[str, tuple[float, float]]:
    changes: dict[str, tuple[float, float]] = {}
    for key in dict.fromkeys(keys):
        old = weight_for(weights, key)
        new = round(min(ceiling(key), max(WEIGHT_FLOOR, old * factor)), 4)
        if new != old:
            weights[key] = new
            changes[key] = (old, new)
    return changes


def apply_label(weights: MutableMapping[str, float], sources: Iterable[str], label: str) -> dict[str, tuple[float, float]]:
    """Multiply the weight of every sensor in ``sources`` by the label's factor, clamped.

    Returns ``{key: (old, new)}`` for the weights that actually moved so the digest can report them. Labels without a
    factor move nothing.
    """
    if label not in LABELS:
        raise ValueError(f"unknown label {label!r}")
    return _move(weights, sources, LABEL_FACTORS.get(label, 1.0))


def noisy_sources(points: Mapping[str, float], counts: Mapping[str, int]) -> list[str]:
    """Return the sensor that made half or more of an incident's points going off ``NOISE_REPEATS`` times or more, if one did."""
    total = sum(p for p in points.values() if p > 0)
    if total <= 0:
        return []
    return [e for e, p in points.items() if p / total >= NOISE_SHARE and counts.get(e, 0) >= NOISE_REPEATS]


def damp_noise(weights: MutableMapping[str, float], points: Mapping[str, float], counts: Mapping[str, int]) -> dict[str, tuple[float, float]]:
    """Turn down the sensor that made most of a quiet incident, going off ``NOISE_REPEATS`` times or more; return what moved."""
    return _move(weights, noisy_sources(points, counts), NOISE_FACTOR)


def heal(weights: MutableMapping[str, float], days: float) -> None:
    """Move every weight back towards 1.0 by ``days`` worth of drift, dropping those that are back."""
    if days <= 0:
        return
    keep = 0.5 ** (days / HEAL_HALF_LIFE_DAYS)
    for key, value in list(weights.items()):
        new = round(DEFAULT_WEIGHT + (value - DEFAULT_WEIGHT) * keep, 4)
        if abs(new - DEFAULT_WEIGHT) < 0.005:
            del weights[key]
        else:
            weights[key] = new


def reset_weights(weights: MutableMapping[str, float]) -> None:
    """Return every weight to 1.0."""
    weights.clear()
