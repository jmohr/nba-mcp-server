"""Snapshot browsing and stateless, correction-aware NBA live updates."""

import json
import re
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock
from time import monotonic

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult

from config import Detail
from responses import Row, page, single

_CURSOR = re.compile(r"pb1\.([0-9a-f]{16})\.(0|[1-9][0-9]{0,8})\.([0-9a-f]{24})")


@dataclass(frozen=True)
class Filters:
    period: int | None = None
    player_id: int | None = None
    team_id: int | None = None
    scoring_only: bool = False

    def scope(self, game_id: str) -> str:
        # Bind the cursor to selection, not presentation (limit and detail).
        keys = [game_id, self.period, self.player_id, self.team_id, self.scoring_only]
        return sha256(json.dumps(keys).encode()).hexdigest()[:16]

    def matches(self, action: Row) -> bool:
        if self.period is not None and str(action.get("period")) != str(self.period):
            return False
        if self.team_id is not None and str(action.get("teamId")) != str(self.team_id):
            return False
        if self.player_id is not None:
            participants = action.get("personIdsFilter") or []
            if str(action.get("personId")) != str(self.player_id) and not any(
                str(pid) == str(self.player_id) for pid in participants
            ):
                return False
        return not self.scoring_only or str(action.get("shotResult")).lower() == "made"


class Feed:
    def __init__(self, game_id: str, data: Row):
        game = data.get("game")
        if not isinstance(game, dict) or game.get("gameId", game_id) != game_id:
            raise ToolError("NBA.com did not return the requested game.")
        actions = game.get("actions")
        if not isinstance(actions, list) or not all(
            isinstance(a, dict)
            and re.fullmatch(r"[0-9]{1,12}", str(a.get("actionNumber")))
            for a in actions
        ):
            raise ToolError("NBA.com returned invalid play-by-play data.")
        self.actions = tuple(actions)
        self.metadata = {k: v for k, v in game.items() if k != "actions"}
        self.metadata["meta"] = data.get("meta")

        # Action numbers can go backwards. Preserve feed order and fingerprint
        # each consumed prefix so a later insert, deletion or edit is detectable.
        digest = sha256(game_id.encode())
        self.prefixes = [digest.hexdigest()[:24]]
        for action in actions:
            digest.update(
                json.dumps(action, sort_keys=True, separators=(",", ":")).encode()
            )
            self.prefixes.append(digest.hexdigest()[:24])

    def after(self, action_number: int) -> int:
        matches = [
            i + 1
            for i, a in enumerate(self.actions)
            if int(a["actionNumber"]) == action_number
        ]
        if not matches and action_number == 0:
            return 0
        if len(matches) != 1:
            raise ToolError(
                "Action number missing or ambiguous. Request a fresh snapshot without since_action_number."
            )
        return matches[0]


@dataclass
class _Slot:
    lock: Lock = field(default_factory=Lock)
    feed: Feed | None = None
    expires: float = 0


class FeedCache:
    """Bounded, process-local snapshots. Only calls for the same game wait on I/O."""

    def __init__(self, seconds: int):
        self.seconds = seconds
        self._slots: OrderedDict[str, _Slot] = OrderedDict()
        self._lock = Lock()

    def get(self, game_id: str, fetch: Callable[[], Row]) -> Feed:
        if not self.seconds:
            return Feed(game_id, fetch())
        with self._lock:
            slot = self._slots.get(game_id)
            if slot is None:
                slot = self._slots[game_id] = _Slot()
                if len(self._slots) > 32:
                    self._slots.popitem(last=False)
            else:
                self._slots.move_to_end(game_id)
        with slot.lock:
            if slot.feed is None or monotonic() >= slot.expires:
                # Never extend the lifetime of a failed or invalid response.
                slot.feed = Feed(game_id, fetch())
                slot.expires = monotonic() + self.seconds
            return slot.feed


def read_plays(
    game_id: str,
    *,
    cache: FeedCache,
    fetch: Callable[[], Row],
    detail: Detail,
    limit: int,
    offset: int,
    cursor: str | None,
    since_action_number: int | None,
    filters: Filters,
) -> CallToolResult:
    updates = cursor is not None or since_action_number is not None
    if cursor is not None and since_action_number is not None:
        raise ToolError("Use cursor or since_action_number, not both.")
    if updates and offset:
        raise ToolError("Offset is for browsing history only. Omit it for updates.")

    scope = filters.scope(game_id)
    start = 0
    fingerprint = None
    if cursor is not None:
        match = _CURSOR.fullmatch(cursor)
        if not match:
            raise ToolError("Invalid cursor. Use next_cursor from a previous response.")
        if match[1] != scope:
            raise ToolError(
                "Cursor game or filters changed. Request a fresh snapshot without a cursor."
            )
        start = int(match[2])
        fingerprint = match[3]

    feed = cache.get(game_id, fetch)
    actions = feed.actions
    if fingerprint is not None:
        if start > len(actions) or feed.prefixes[start] != fingerprint:
            return single(
                {
                    "gameId": game_id,
                    "resync_required": True,
                    "reason": "Earlier plays changed or cursor is stale. Request a fresh snapshot without a cursor.",
                    "next_cursor": None,
                }
            )
    elif since_action_number is not None:
        start = feed.after(since_action_number)

    indices = [i for i in range(start, len(actions)) if filters.matches(actions[i])]
    if not updates:
        indices.reverse()

    def continuation(count: int) -> Row:
        # A snapshot starts tracking at the live edge, independently of older
        # pages. For updates, never step past a matching event that didn't fit.
        end = (
            indices[count - 1] + 1 if updates and count < len(indices) else len(actions)
        )
        result = {
            "next_cursor": f"pb1.{scope}.{end}.{feed.prefixes[end]}",
            "last_action_number": int(actions[end - 1]["actionNumber"])
            if end
            else None,
        }
        if updates:
            result.update(new_events=count, next_offset=None)
        return result

    metadata = dict(feed.metadata) if detail == "full" else {}
    metadata.update(gameId=game_id, mode="updates" if updates else "snapshot")
    if actions:
        metadata["latest"] = {
            k: actions[-1][k]
            for k in ("period", "clock", "scoreHome", "scoreAway")
            if k in actions[-1]
        }
    return page(
        [actions[i] for i in indices],
        detail,
        limit,
        offset,
        compact="actionNumber period clock teamTricode description scoreHome scoreAway",
        extra="actionType subType personId playerName",
        metadata=metadata,
        page_metadata=continuation,
    )
