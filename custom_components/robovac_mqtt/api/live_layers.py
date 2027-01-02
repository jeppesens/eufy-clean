"""Which map layers a robot has told us completely.

The older X8 map file holds the grid only. Zones, walls and room settings arrive on
the live stream, and a write replaces all of them, so one is allowed only while the
stored set is known.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .legacy_parser import _decode_raw_json
from .tuya_mqtt import (
    MMI_BAN_MOP_ZONES,
    MMI_CUSTOM_ROOM,
    MMI_FORBIDDEN_ZONES,
    MMI_VIRTUAL_WALL,
)

ZONE_LAYERS = frozenset({MMI_FORBIDDEN_ZONES, MMI_VIRTUAL_WALL, MMI_BAN_MOP_ZONES})
ROOM_LAYERS = frozenset({MMI_CUSTOM_ROOM})
TRACKED_LAYERS = ZONE_LAYERS | ROOM_LAYERS

# DPS 124 methods, by the layers another client changes with them.
_EDITS = {
    **dict.fromkeys(("setNogoZones", "setForbiddenZone", "setVirtualWall"), ZONE_LAYERS),
    **dict.fromkeys(("customRooms", "mergeRooms", "divideRoom", "resetRooms"), ROOM_LAYERS),
    **dict.fromkeys(
        ("loadMap", "resetMap", "replaceMap", "restoreMap", "deleteMap"), TRACKED_LAYERS
    ),
}


class LiveLayers:
    """Follows the marker and data frames of the tracked channels.

    A burst starts with an empty marker on every channel, then sends the channels
    that hold data and ends with the dock pose. A channel still without data at the
    dock pose is empty.
    """

    def __init__(self) -> None:
        self.known: set[int] = set()
        self._pending: set[int] = set()
        self._last_op: str | None = None
        # After a restart the next report may hide operations that came before it.
        self._gap = False
        self._switched = False

    def start(self, value: Any) -> None:
        """Begin from the DPS 124 value held once the stored state is read.

        A value other than the stored one hides every operation before it, so
        nothing stored counts as known any more.
        """
        value = value if isinstance(value, str) else None
        if self._last_op is None:
            self._last_op = value or ""
        elif value is None:
            self._gap = True
        elif value != self._last_op:
            self._last_op = value
            self.forget()

    def interrupted(self) -> None:
        """The stream reconnected: frames of a running burst may be lost."""
        self._pending.clear()

    def marker(self, channel: int) -> None:
        """An empty frame: the channel is about to be sent, or holds nothing."""
        if channel in TRACKED_LAYERS:
            self._pending.add(channel)

    def data(self, channel: int, complete: bool) -> None:
        """A frame with content; ``complete`` if every record was read."""
        if channel not in TRACKED_LAYERS:
            return
        self._pending.discard(channel)
        if complete:
            self.known.add(channel)
        else:
            self.known.discard(channel)

    def end_of_burst(self) -> set[int]:
        """The dock pose arrived: the channels that turned out to be empty."""
        empty, self._pending = self._pending, set()
        self.known |= empty
        return empty

    def forget(self, channels: frozenset[int] = TRACKED_LAYERS) -> None:
        """What is stored may have changed since it was read."""
        self.known -= channels
        self._pending -= channels

    def map_operation(self, value: Any, *, own_methods: Sequence[str | None]) -> int | None:
        """Follow DPS 124, which repeats its last value until the next operation.

        ``own_methods`` are the operations of this client without an answer yet.
        Returns the index of the one this report answers, else None.
        """
        if not isinstance(value, str):
            return None
        gap, self._gap = self._gap, False
        if value == self._last_op:
            return None
        first, self._last_op = self._last_op is None, value
        if first:
            return None
        if gap:
            self.forget()
            return None
        doc = _decode_raw_json(value)
        method = doc.get("method") if doc else None
        if doc is None or not isinstance(method, str):
            return None
        own = own_methods.index(method) if method in own_methods else None
        # A refused edit of ours leaves the robot with something else than we hold.
        if method in _EDITS and (own is None or doc.get("result") == "F"):
            self.forget(_EDITS[method])
            self._switched |= method == "loadMap" and doc.get("result") != "F"
        return own

    def take_map_switch(self) -> bool:
        """Whether the robot loaded another map since the last call."""
        switched, self._switched = self._switched, False
        return switched

    def dump(self) -> dict[str, Any]:
        """The state to keep across a restart."""
        return {"known": sorted(self.known), "last_op": self._last_op}

    def restore(self, stored: dict[str, Any]) -> None:
        """Take back what ``dump`` returned."""
        self.known = set(stored.get("known") or ()) & TRACKED_LAYERS
        self._last_op = stored.get("last_op")
