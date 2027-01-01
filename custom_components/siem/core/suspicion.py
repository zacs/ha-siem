"""House suspicion: what the last few days add up to, the slow layer under the fast score.

The score works in minutes: a door, then someone inside, then a light. It halves every 15 minutes, so what happened
last night is gone by morning. Suspicion works in days, the way an IT SIEM keeps risk against a host for a day or a
week (risk-based alerting). Every incident in an empty house or at night adds to it when it closes, once for each kind
of sign it held: someone outside, a gate or shed, a door or window, someone inside, a lock, sensors offline. A kind
counts once per incident however often it fired, and each kind has a ceiling, so variety adds up and volume doesn't:
a gate one night, the shed the next and a door handle the one after add up to a lot. Someone merely seen outside adds
nothing on their own, since the fox in the yard every night is seen outside too; only alongside another kind of sign.

Suspicion never raises an alert by itself: something has to happen now. It is carried into the next incident that has
someone probing the house or inside it, as ``return_visit``, worth up to the suspicion itself: after a week of casing,
a door in an empty house at night is an alarm on its own.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# Kinds of sign, and the rules behind each.
KIND_OUTSIDE, KIND_PERIMETER, KIND_ENTRY, KIND_INSIDE, KIND_LOCK, KIND_OUTAGE = "outside", "perimeter", "entry", "inside", "lock", "outage"
KIND_OF_RULE: dict[str, str] = {
    "exterior_occupied": KIND_OUTSIDE,
    "gate_opened": KIND_PERIMETER,
    "outbuilding_opened": KIND_PERIMETER,
    "door_csi_motion": KIND_PERIMETER,
    "exterior_door_opened": KIND_ENTRY,
    "interior_occupied": KIND_INSIDE,
    "interior_door_opened": KIND_INSIDE,
    "light_physical": KIND_INSIDE,
    "appliance_on": KIND_INSIDE,
    "water_flow": KIND_INSIDE,
    "load_residual": KIND_INSIDE,
    "manual_unlock": KIND_LOCK,
    "pin_not_allowed": KIND_LOCK,
    "keypad_lockout": KIND_LOCK,
    "sensor_offline": KIND_OUTAGE,
    "hub_offline": KIND_OUTAGE,
}
# What one incident with the kind adds. Someone merely seen outside adds little, and nothing alone: it is the fox as
# often as not.
KIND_POINTS: dict[str, float] = {
    KIND_OUTSIDE: 5.0,
    KIND_PERIMETER: 15.0,
    KIND_ENTRY: 20.0,
    KIND_INSIDE: 20.0,
    KIND_LOCK: 20.0,
    KIND_OUTAGE: 10.0,
}
# A kind never holds more than twice what one incident adds: the same thing every night saturates, variety keeps adding.
KIND_CEILING = 2.0
SUSPICION_CAP = 100.0
# Suspicion halves every two days: a week of visits adds up, a single odd night is mostly gone by the weekend.
SUSPICION_HALF_LIFE_S = 2 * 86400.0
# Below this it isn't carried into an incident.
SUSPICION_MIN = 5.0
# Other kinds of sign worth this much keep a sensor from being turned down as chatty: it isn't alone.
DAMP_SHIELD = 10.0


def kinds_of(rule_ids: Iterable[str]) -> set[str]:
    """Return the kinds of sign the rules stand for."""
    return {KIND_OF_RULE[r] for r in rule_ids if r in KIND_OF_RULE}


class Suspicion:
    """How suspicious the last few days have been, by kind of sign, fading by itself."""

    def __init__(self) -> None:
        """Start calm."""
        self._levels: dict[str, float] = {}
        self._at = 0.0

    def _decay(self, now: float) -> None:
        if now <= self._at:
            return
        keep = 0.5 ** ((now - self._at) / SUSPICION_HALF_LIFE_S)
        self._levels = {k: v * keep for k, v in self._levels.items() if v * keep >= 0.1}
        self._at = now

    def levels(self, now: float) -> dict[str, float]:
        """Return each kind's level now."""
        self._decay(now)
        return dict(self._levels)

    def level(self, now: float, exclude: Iterable[str] = ()) -> float:
        """Return the suspicion now, capped, leaving out the kinds in ``exclude``."""
        exclude = set(exclude)
        return min(SUSPICION_CAP, sum(v for k, v in self.levels(now).items() if k not in exclude))

    def add(self, kinds: Iterable[str], now: float) -> dict[str, float]:
        """Add one incident's kinds of sign; return what each kind actually went up by."""
        self._decay(now)
        added: dict[str, float] = {}
        kinds = set(kinds)
        if not kinds - {KIND_OUTSIDE}:
            return added
        for kind in sorted(kinds):
            if kind not in KIND_POINTS:
                continue
            old = self._levels.get(kind, 0.0)
            new = min(old + KIND_POINTS[kind], KIND_POINTS[kind] * KIND_CEILING)
            if new > old:
                self._levels[kind] = new
                added[kind] = round(new - old, 2)
        return added

    def remove(self, added: Mapping[str, float], since: float, now: float) -> None:
        """Take back what an incident added at ``since``, as it has faded since: a label said it was nothing."""
        self._decay(now)
        keep = 0.5 ** (max(now - since, 0.0) / SUSPICION_HALF_LIFE_S)
        for kind, points in added.items():
            if kind in self._levels:
                value = self._levels[kind] - points * keep
                if value >= 0.1:
                    self._levels[kind] = value
                else:
                    del self._levels[kind]

    def as_dict(self) -> dict[str, Any]:
        """Return what to store."""
        return {"at": self._at, "levels": dict(self._levels)}

    def restore(self, data: Mapping[str, Any] | None) -> None:
        """Pick up what was stored, ignoring anything garbled."""
        data = data or {}
        at, levels = data.get("at"), data.get("levels")
        if not isinstance(at, (int, float)) or isinstance(at, bool) or not isinstance(levels, Mapping):
            return
        self._at = float(at)
        self._levels = {
            k: min(float(v), KIND_POINTS[k] * KIND_CEILING)
            for k, v in levels.items()
            if k in KIND_POINTS and isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
        }

    def seed_from_visits(self, visits: Iterable[Iterable[float]], now: float) -> None:
        """Before 0.0.8 SIEM remembered only visits, someone probing the house; each was at least a gate or a shed."""
        for _, ended in sorted(visits, key=lambda v: v[1]):
            if now - ended < 7 * 86400:
                self.add([KIND_PERIMETER], ended)
        self._decay(now)
