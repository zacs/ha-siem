"""Per-rule weights and the label adjustments that move them."""

from __future__ import annotations

from collections.abc import Iterable, MutableMapping

DEFAULT_WEIGHT = 1.0
WEIGHT_FLOOR = 0.3
WEIGHT_CAP = 1.5
# Rules a label may lower but not raise past this. One sensor going offline must stay below verify whatever the label
# history: it is in a real break-in only as a bystander, and "real" on that incident is about the other signs.
RULE_WEIGHT_CAPS = {"sensor_offline": DEFAULT_WEIGHT}

LABEL_FALSE_ALARM, LABEL_THATS_ME, LABEL_GUEST, LABEL_REAL = "false_alarm", "thats_me", "guest", "real"
LABELS: tuple[str, ...] = (LABEL_FALSE_ALARM, LABEL_THATS_ME, LABEL_GUEST, LABEL_REAL)
LABEL_NAMES = {LABEL_FALSE_ALARM: "False alarm", LABEL_THATS_ME: "That's me", LABEL_GUEST: "Guest", LABEL_REAL: "Real"}
# Only labels about the sensors move weights. "That's me" and "guest" say the sensors were right and
# presence detection missed someone; lowering the weights for that would blunt the next real intrusion.
LABEL_FACTORS = {LABEL_FALSE_ALARM: 0.9, LABEL_REAL: 1.1}


def weight_for(weights: MutableMapping[str, float] | None, rule_id: str) -> float:
    """Return the weight of ``rule_id``, 1.0 when it was never adjusted."""
    return float((weights or {}).get(rule_id, DEFAULT_WEIGHT))


def ceiling(rule_id: str) -> float:
    """Return the highest weight labels may give ``rule_id``."""
    return min(WEIGHT_CAP, RULE_WEIGHT_CAPS.get(rule_id, WEIGHT_CAP))


def apply_label(
    weights: MutableMapping[str, float], rule_ids: Iterable[str], label: str
) -> dict[str, tuple[float, float]]:
    """Multiply every rule in ``rule_ids`` by the label's factor, clamped.

    Returns ``{rule_id: (old, new)}`` for the rules that actually moved so the
    digest can report weight changes. Labels without a factor move nothing.
    """
    if label not in LABELS:
        raise ValueError(f"unknown label {label!r}")
    factor = LABEL_FACTORS.get(label, 1.0)
    changes: dict[str, tuple[float, float]] = {}
    for rule_id in dict.fromkeys(rule_ids):
        old = weight_for(weights, rule_id)
        new = round(min(ceiling(rule_id), max(WEIGHT_FLOOR, old * factor)), 4)
        if new != old:
            weights[rule_id] = new
            changes[rule_id] = (old, new)
    return changes


def reset_weights(weights: MutableMapping[str, float]) -> None:
    """Return every rule to weight 1.0."""
    weights.clear()
