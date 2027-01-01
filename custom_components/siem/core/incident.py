"""Incident lifecycle: open, join, close, chains, suppressors, labels."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
import secrets
from typing import Any

from .rules import HABITUATION_HALF_LIFE_S, REPEAT_BY_RULE, REPEAT_EXEMPT, REPEAT_FACTOR, REPEAT_FLOOR, EngineSettings, Rule, chain_factor
from .scoring import MIN_CONTRIBUTION, TIER_NONE, TIERS, Contribution, compute_score, contribution_value, tier_for, tier_rank, top_contributors
from .weights import LABELS, apply_label, effective_weight, top_sources

EVENT_OPENED = "opened"
EVENT_TIER_CHANGED = "tier_changed"
EVENT_CLOSED = "closed"
EVENT_LABELLED = "labelled"
INCIDENT_EVENT_TYPES: tuple[str, ...] = (EVENT_OPENED, EVENT_TIER_CHANGED, EVENT_CLOSED, EVENT_LABELLED)


def new_incident_id() -> str:
    """Return eight hex characters, never all digits.

    Home Assistant templates turn a value that looks like a number into a number, so an automation matching an
    all-digit id in event_data would compare 56594040 with SIEM's "56594040" and never match.
    """
    while (incident_id := secrets.token_hex(4)).isdigit():
        pass
    return incident_id


@dataclass
class Incident:
    """A cluster of correlated events and everything scored against it."""

    id: str
    started: float
    mode: str
    room: str | None = None
    # It was night when it opened: with the family or guests home, they were in bed.
    night: bool = False
    person: str | None = None
    contributions: list[Contribution] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    last_event: float = 0.0
    closed: float | None = None
    labels: list[str] = field(default_factory=list)
    peak_score: float = 0.0
    tier: str = TIER_NONE
    peak_tier: str = TIER_NONE
    low_since: float | None = None
    notified_score: float | None = None
    # When the score was last at the incident's tier, or the tier last stepped down: it holds for the tier hold from then.
    tier_at: float = 0.0
    # A suppressor (someone arriving or let in) explained the incident: its tier follows the score down at once.
    release: bool = False
    # What the incident added to the house suspicion when it closed, by kind of sign: a label saying it was nothing takes it back.
    suspicion_added: dict[str, float] = field(default_factory=dict)

    def explained_since(self, at: float) -> bool:
        """Return True when a suppressor (someone arriving or let in) came in at or after ``at``."""
        return any(c.points < 0 and c.at >= at for c in self.contributions)

    def rule_ids(self) -> list[str]:
        """Return the distinct positive rules in this incident, in order."""
        return list(dict.fromkeys(c.rule_id for c in self.contributions if c.points > 0))

    def source_points(self) -> dict[str, float]:
        """Return the points each sensor added, before decay and weights: which sensors drove the incident.

        A sign with no one sensor behind it (several sensors offline at once) is keyed by its rule.
        """
        points: dict[str, float] = {}
        for c in self.contributions:
            if c.points > 0:
                key = c.entity_id or c.rule_id
                points[key] = round(points.get(key, 0.0) + c.points, 1)
        return points

    def source_counts(self) -> dict[str, int]:
        """Return how many times each sensor added points."""
        counts: dict[str, int] = {}
        for c in self.contributions:
            if c.points > 0 and c.entity_id:
                counts[c.entity_id] = counts.get(c.entity_id, 0) + 1
        return counts

    def entity_ids(self) -> list[str]:
        """Return the distinct entities that added points to this incident, in the order they first did."""
        return list(dict.fromkeys(c.entity_id for c in self.contributions if c.points > 0 and c.entity_id))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Incident:
        """Rebuild a stored incident, without its contributions, for labelling and describing it after a restart."""
        fields = ("id", "started", "mode", "night", "room", "person", "closed", "tier", "peak_tier", "peak_score")
        # 0.0.4 stored night with someone home as "bedtime"; before it, night with the family home was a mode.
        data = {"night": data.get("bedtime"), **data}
        if data.get("mode") == "night":
            data = {**data, "mode": "family", "night": True}
        incident = cls(**{k: data[k] for k in fields if data.get(k) is not None})
        incident.labels, incident.timeline = list(data.get("labels") or []), list(data.get("timeline") or [])
        incident.suspicion_added = {k: float(v) for k, v in (data.get("suspicion_added") or {}).items() if isinstance(v, (int, float))}
        return incident

    def snapshot(self) -> dict[str, Any]:
        """Return everything needed to carry on with the open incident after a restart, contributions included."""
        data = self.as_dict()
        data.update(
            contributions=[{**c.as_dict(), "points": c.points, "multiplier": c.multiplier} for c in self.contributions],
            last_event=self.last_event, low_since=self.low_since, notified_score=self.notified_score, tier_at=self.tier_at, release=self.release,
        )
        return data

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> Incident:
        """Rebuild the open incident a restart interrupted."""
        incident = cls.from_dict(data)
        incident.contributions = [
            Contribution(c["rule"], float(c["points"]), float(c["at"]), c.get("entity_id"), c.get("room"), c.get("detail") or "", float(c.get("multiplier", 1.0)))
            for c in data.get("contributions") or []
        ]
        incident.last_event = float(data.get("last_event") or incident.started)
        incident.low_since = data.get("low_since")
        incident.notified_score = data.get("notified_score")
        incident.tier_at = float(data.get("tier_at") or incident.started)
        incident.release = bool(data.get("release"))
        return incident

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly summary for storage and the digest."""
        data = {k: getattr(self, k) for k in ("id", "started", "closed", "mode", "night", "room", "person", "tier", "peak_tier")}
        data.update(
            labels=list(self.labels), timeline=list(self.timeline), rules=self.rule_ids(), entities=self.entity_ids(), sources=self.source_points(),
            peak_score=round(self.peak_score, 1), suspicion_added=dict(self.suspicion_added),
        )
        return data


@dataclass(frozen=True)
class IncidentEvent:
    """A lifecycle transition the adapter publishes on ``event.siem_incident``."""

    kind: str
    incident: Incident
    tier: str
    previous_tier: str = TIER_NONE


class IncidentEngine:
    """Own the current incident and score events against it."""

    def __init__(
        self,
        rules: Mapping[str, Rule],
        settings: EngineSettings,
        weights: MutableMapping[str, float],
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Score with ``rules`` and ``weights`` under ``settings``."""
        self.rules = rules
        self.settings = settings
        self.weights = weights
        self._chains = settings.chains()
        self._new_id = id_factory or new_incident_id
        self.current: Incident | None = None
        self.recent: deque[Incident] = deque(maxlen=20)
        self._pending: list[IncidentEvent] = []
        self._last_publish: tuple[float, float, str] | None = None
        # How used SIEM is to each sensor going off: one for every time it did, halving every hour. Kept across incidents.
        self._habituation: dict[str, tuple[float, float]] = {}
        # Why the last add scored nothing, when it was the sensor going off again too soon.
        self.skipped: str | None = None

    @property
    def last_incident(self) -> Incident | None:
        """Return the open incident, else the most recently closed one."""
        return self.find(None)

    def find(self, incident_id: str | None) -> Incident | None:
        """Return the incident with ``incident_id``, or the last one when None."""
        candidates = ([self.current] if self.current else []) + list(reversed(self.recent))
        return next((i for i in candidates if incident_id is None or i.id == incident_id), None)

    def score(self, now: float) -> float:
        """Return the live score of the open incident, 0 when there is none."""
        if self.current is None:
            return 0.0
        return compute_score(self.current.contributions, self.weights, now, self.settings.half_life_min)

    def top_contributors(self, now: float, limit: int = 5) -> list[dict[str, Any]]:
        """Return the rules driving the current score."""
        if self.current is None:
            return []
        return top_contributors(self.current.contributions, self.weights, now, self.settings.half_life_min, limit)

    def score_joined(self, now: float, at: float) -> float:
        """Return the score at ``at`` of the incident a rule scored ``now`` would join, 0 when it would open a new one."""
        if not self._joinable(now):
            return 0.0
        return compute_score(self.current.contributions, self.weights, at, self.settings.half_life_min)

    def _joinable(self, now: float) -> bool:
        current = self.current
        # An incident still holding a tier is still going on, however low its score has decayed.
        return current is not None and (
            now - current.last_event <= self.settings.join_window_s or self.score(now) >= self.settings.close_below or current.tier != TIER_NONE
        )

    def habituation(self, key: str, now: float) -> float:
        """Return how many times ``key`` went off lately, each one halving in weight every hour."""
        level, at = self._habituation.get(key, (0.0, now))
        level *= 0.5 ** (max(now - at, 0.0) / HABITUATION_HALF_LIFE_S)
        if level < 0.01:
            self._habituation.pop(key, None)
            return 0.0
        return level

    def live_tier(self, now: float) -> str:
        """Return the tier the open incident's score is at now, without the hold."""
        return tier_for(self.score(now), self.settings.thresholds) if self.current is not None else TIER_NONE

    def open_with(self, rule_ids: Iterable[str], now: float) -> bool:
        """Return True when the incident a rule scored ``now`` would join already has points from one of ``rule_ids``."""
        rule_ids = set(rule_ids)
        return self._joinable(now) and any(c.points > 0 and c.rule_id in rule_ids for c in self.current.contributions)

    def _incident_for(self, now: float, mode: str, night: bool, room: str | None, allow_open: bool) -> Incident | None:
        current = self.current
        if current is not None:
            if self._joinable(now):
                return current
            self._close(current, now)
        if not allow_open:
            return None
        incident = Incident(self._new_id(), now, mode, room, night=night, last_event=now)
        self.current = incident
        self._pending.append(IncidentEvent(EVENT_OPENED, incident, TIER_NONE))
        return incident

    def _append(self, incident: Incident, contribution: Contribution, now: float, extend: bool = True) -> None:
        incident.contributions.append(contribution)
        if extend:
            incident.last_event = now
        if len(incident.timeline) < self.settings.timeline_cap:
            incident.timeline.append(contribution.as_dict())

    def add(
        self,
        rule_id: str,
        *,
        mode: str,
        now: float,
        night: bool = False,
        entity_id: str | None = None,
        room: str | None = None,
        detail: str = "",
        points: float | None = None,
        allow_open: bool = True,
    ) -> Contribution | None:
        """Score ``rule_id`` against the open incident, opening one if needed.

        ``points`` overrides the per-mode selection when a caller has already
        shaped them (room corroboration does). At ``night`` the family or
        guests are in bed and the rule scores its night points. Chain
        multipliers apply when an earlier rule of the chain fired inside the
        chain window. Returns None when the rule scores nothing in this mode
        or no incident may open.
        """
        if rule_id not in self.rules:
            raise ValueError(f"unknown rule {rule_id!r}")
        self.skipped = None
        base = self.rules[rule_id].points_for(mode, night) if points is None else points
        if base <= 0:
            return None
        # The same sensor going off again soon counts for less each time, across incidents: half after once, a quarter
        # after twice, getting back to full as it stays quiet (the count halves every hour). A presence sensor that
        # picks up the neighbours every five minutes fades to nothing instead of holding an incident open forever.
        repeat = 1.0
        if rule_id not in REPEAT_EXEMPT and entity_id:
            level = self.habituation(entity_id, now)
            self._habituation[entity_id] = (level + 1, now)
            repeat = REPEAT_FACTOR**level
            if base * repeat < MIN_CONTRIBUTION:
                self.skipped = f"it went off {level:.0f} times or so in the last hours; SIEM is used to it"
                return None
        incident = self._incident_for(now, mode, night, room, allow_open)
        if incident is None:
            return None
        # A chain is one thing leading to another: the first rule must have come before this rule first scored in the
        # incident. Someone already in a room when a door sensor fires did not come in through it.
        first_own = min((c.at for c in incident.contributions if c.points > 0 and c.rule_id == rule_id), default=now)
        previous = [
            c.rule_id
            for c in incident.contributions
            if c.points > 0 and c.rule_id != rule_id and now - c.at <= self.settings.chain_window_s and c.at <= first_own
        ]
        factor = chain_factor(self._chains, previous, rule_id)
        # A sign repeated in the same incident counts for less each time: one sensor going on and on is one sign.
        # Someone in a room goes by the rule as well: motion in three rooms from one pet is one sign.
        if rule_id in REPEAT_BY_RULE:
            others = sum(1 for c in incident.contributions if c.points > 0 and c.rule_id == rule_id and c.entity_id != entity_id)
            repeat *= max(REPEAT_FLOOR, REPEAT_FACTOR**others)
        factor *= repeat
        contribution = Contribution(rule_id, base * factor, now, entity_id, room, detail, factor)
        self._append(incident, contribution, now)
        if incident.room is None and room:
            incident.room = room
        return contribution

    def suppress(self, rule_id: str, points: float, *, now: float, detail: str = "", person: str | None = None, explain_s: float = 0.0) -> Contribution | None:
        """Apply a negative contribution to the open incident, if any.

        With ``explain_s`` the suppressor is at least as large as everything scored in the ``explain_s`` seconds
        before it: a resident arriving home explains the activity that led up to the arrival.
        """
        incident = self.current
        if incident is None:
            return None
        recent = sum(
            contribution_value(c.points, effective_weight(self.weights, c.rule_id, c.entity_id), now - c.at, self.settings.half_life_min)
            for c in incident.contributions
            if c.points > 0 and now - c.at <= explain_s
        )
        contribution = Contribution(rule_id, -max(abs(points), recent), now, None, None, detail)
        self._append(incident, contribution, now, extend=False)
        incident.release = True
        if person:
            incident.person = person
        return contribution

    def _close(self, incident: Incident, now: float) -> None:
        incident.closed = now
        self.recent.append(incident)
        self.current = None
        self._pending.append(IncidentEvent(EVENT_CLOSED, incident, incident.tier, incident.tier))

    def snapshot(self, now: float) -> dict[str, Any]:
        """Return the open incident and how used SIEM is to each sensor, to carry on with after a restart."""
        return {
            "saved": now,
            "current": self.current.snapshot() if self.current is not None else None,
            "habituation": {k: [level, at] for k, (level, at) in self._habituation.items()},
        }

    def restore(self, data: Mapping[str, Any] | None, now: float, max_gap_s: float) -> bool:
        """Carry on with what a restart interrupted, when SIEM was down no longer than ``max_gap_s``; return True when an incident was restored.

        An incident left longer than that has run its course: it comes back only to be closed, with its closing announced.
        Time the incident spent with SIEM down counts as quiet time, as it would have had SIEM been running.
        """
        data = data or {}
        for key, value in (data.get("habituation") or {}).items():
            if isinstance(value, list) and len(value) == 2 and all(isinstance(v, (int, float)) for v in value):
                self._habituation[key] = (float(value[0]), float(value[1]))
        snapshot = data.get("current")
        if not isinstance(snapshot, Mapping):
            return False
        try:
            incident = Incident.from_snapshot(dict(snapshot))
        except (KeyError, TypeError, ValueError):
            return False
        if incident.closed is not None:
            return False
        self.current = incident
        saved = data.get("saved")
        if not isinstance(saved, (int, float)) or now - saved > max_gap_s:
            self._close(incident, now)
            return False
        return True

    def close_open(self, now: float) -> list[IncidentEvent]:
        """Close the open incident now, as Home Assistant stops or SIEM reloads, and return the events to announce."""
        if self.current is not None:
            self._close(self.current, now)
        events, self._pending = self._pending, []
        return events

    def evaluate(self, now: float) -> list[IncidentEvent]:
        """Advance time: emit opened/tier/closed events and close stale incidents."""
        events, self._pending = self._pending, []
        incident = self.current
        if incident is None:
            return events
        score = self.score(now)
        incident.peak_score = max(incident.peak_score, score)
        tier = self._held_tier(incident, tier_for(score, self.settings.thresholds), now)
        if tier != incident.tier:
            events.append(IncidentEvent(EVENT_TIER_CHANGED, incident, tier, incident.tier))
            incident.tier = tier
            if tier_rank(tier) > tier_rank(incident.peak_tier):
                incident.peak_tier = tier
        if score < self.settings.close_below and tier == TIER_NONE:
            if incident.low_since is None:
                incident.low_since = now
            elif now - incident.low_since >= self.settings.close_after_s:
                self._close(incident, now)
                events.extend(self._pending)
                self._pending = []
        else:
            incident.low_since = None
        return events

    def _held_tier(self, incident: Incident, live: str, now: float) -> str:
        """Return the incident's tier: up with the score at once, down one tier per tier hold, or with the score once explained.

        Nobody has to answer an incident, so it fades back by itself; but slowly, so an intruder who stands still, or a
        sensor they put out of action, doesn't bring an alarm down in minutes.
        """
        if tier_rank(live) >= tier_rank(incident.tier) or incident.release:
            incident.release = False
            incident.tier_at = now
            return live
        if now - incident.tier_at < self.settings.tier_hold_min * 60:
            return incident.tier
        incident.tier_at = now
        return TIERS[max(tier_rank(live), tier_rank(incident.tier) - 1)]

    def label(self, label: str, incident_id: str | None = None) -> tuple[Incident, dict[str, tuple[float, float]]]:
        """Attach ``label`` to an incident and adjust the weights of the sensors that drove it."""
        if label not in LABELS:
            raise ValueError(f"unknown label {label!r}")
        incident = self.find(incident_id)
        if incident is None:
            raise LookupError("no incident to label")
        incident.labels.append(label)
        return incident, apply_label(self.weights, top_sources(incident.source_points()), label)

    def should_publish(self, now: float, score: float, tier: str) -> bool:
        """Rate-limit state publishing: tier changes now, else 30 s and 1 point."""
        last = self._last_publish
        if last is not None and tier == last[2] and (now - last[0] < self.settings.publish_interval_s or abs(score - last[1]) < self.settings.publish_delta):
            return False
        self._last_publish = (now, score, tier)
        return True
