"""Sensors that dropped out: when each went, whether it counted, and whether anyone was told.

Kept across restarts, so a sensor that was already dead before Home Assistant restarted is not news again after it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

# A hub is down when this share of its sensors is unavailable, and only a hub with this many sensors counts as one.
HUB_DOWN_SHARE = 0.8
HUB_MIN_SENSORS = 4


class OfflineTracker:
    """Track each sensor's current outage, from when it went unavailable until it reports again.

    An outage counts once, after ``grace_s`` (a reload or restart passes quietly), and the same sensor counts at most
    once per ``rescore_s`` however often it drops out. After ``tell_s`` it is worth telling someone, once per
    outage, but only if it went while the house was empty: a sensor that died while people were home is a repair job,
    which the digest lists, not a sign of someone breaking in.
    """

    def __init__(self, grace_s: float, rescore_s: float, tell_s: float) -> None:
        """Count outages after ``grace_s``, at most once per ``rescore_s``; tell after ``tell_s``."""
        self.grace_s, self.rescore_s, self.tell_s = grace_s, rescore_s, tell_s
        self.since: dict[str, float] = {}
        self._counted: set[str] = set()
        self._told: set[str] = set()
        self._last_counted: dict[str, float] = {}
        # Hubs counted as down, until most of their sensors are back.
        self.hubs: set[str] = set()

    def hubs_down(self, groups: Mapping[str, Iterable[str]], now: float, grace_s: float) -> tuple[list[str], set[str]]:
        """Return the hubs newly down, to count once, and the sensors on every hub that is down.

        A hub is down when at least HUB_DOWN_SHARE of its sensors have been unavailable for ``grace_s``; it is back once
        fewer than half are. Only hubs with HUB_MIN_SENSORS or more sensors count: a device with a sensor or two of its own
        going offline is that device, not a hub.
        """
        new: list[str] = []
        covered: set[str] = set()
        for hub, sensors in groups.items():
            members = set(sensors)
            if len(members) < HUB_MIN_SENSORS:
                self.hubs.discard(hub)
                continue
            out = {e for e in members if e in self.since and now - self.since[e] >= grace_s}
            unavailable = {e for e in members if e in self.since}
            if len(out) >= HUB_DOWN_SHARE * len(members):
                if hub not in self.hubs:
                    self.hubs.add(hub)
                    new.append(hub)
            elif len(unavailable) < len(members) / 2:
                self.hubs.discard(hub)
            if hub in self.hubs:
                covered |= unavailable
        self.hubs &= set(groups)
        return new, covered

    def went_offline(self, entity_id: str, at: float) -> bool:
        """Start an outage at ``at`` unless one is already running; return True when it is new."""
        if entity_id in self.since:
            return False
        self.since[entity_id] = at
        return True

    def back(self, entity_id: str) -> bool:
        """End an outage: the sensor reported again, or is gone for good. Return True when there was one."""
        self._counted.discard(entity_id)
        self._told.discard(entity_id)
        return self.since.pop(entity_id, None) is not None

    def keep_only(self, entity_ids: Iterable[str]) -> None:
        """Forget every sensor not in ``entity_ids``: no longer configured."""
        keep = set(entity_ids)
        for entity_id in [e for e in self.since if e not in keep]:
            self.back(entity_id)
        self._last_counted = {e: at for e, at in self._last_counted.items() if e in keep}

    def due(self, now: float) -> list[str]:
        """Return the sensors to count now: past the grace period, not counted in this outage, nor in the last hour."""
        due = [e for e, since in self.since.items() if e not in self._counted and now - since >= self.grace_s]
        self._counted.update(due)
        due = [e for e in due if now - self._last_counted.get(e, -1e12) >= self.rescore_s]
        self._last_counted.update(dict.fromkeys(due, now))
        return due

    def stale(self, now: float, empty_since: float | None) -> list[str]:
        """Return the sensors to tell someone about now, once per outage; ``empty_since`` is when the house emptied."""
        empty_since = -1e12 if empty_since is None else empty_since
        stale = [e for e, since in self.since.items() if e not in self._told and now - since >= self.tell_s and since >= empty_since]
        self._told.update(stale)
        return stale

    def offline(self, now: float) -> list[tuple[str, float]]:
        """Return the sensors unavailable past the grace period, with when they went, longest first."""
        return sorted(((e, since) for e, since in self.since.items() if now - since >= self.grace_s), key=lambda item: item[1])

    def as_dict(self) -> dict[str, Any]:
        """Return what a restart must not forget."""
        return {
            "since": dict(self.since), "counted": sorted(self._counted), "told": sorted(self._told), "last_counted": dict(self._last_counted),
            "hubs": sorted(self.hubs),
        }

    def restore(self, data: Mapping[str, Any] | None) -> None:
        """Pick up from :meth:`as_dict`, ignoring anything malformed."""
        data = data or {}

        def stamps(key: str) -> dict[str, float]:
            raw = data.get(key)
            if not isinstance(raw, Mapping):
                return {}
            return {str(e): float(at) for e, at in raw.items() if isinstance(at, (int, float)) and not isinstance(at, bool)}

        def names(key: str) -> set[str]:
            raw = data.get(key)
            return {str(e) for e in raw} if isinstance(raw, list) else set()

        self.since, self._last_counted = stamps("since"), stamps("last_counted")
        self._counted, self._told = names("counted") & set(self.since), names("told") & set(self.since)
        self.hubs = names("hubs")
