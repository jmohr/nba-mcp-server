"""Frozen history pages and stateless, action-anchored NBA live updates."""

import json
import re
import secrets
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

_LEGACY = re.compile(r"pb1\.([0-9a-f]{16})\.(0|[1-9][0-9]{0,8})\.([0-9a-f]{24})")
_CURSOR = re.compile(
    r"pb2\.([0-9a-f]{16})\.(start|0|[1-9][0-9]{0,11})\.([0-9a-f]{24})\.([0-9a-f]{12})"
)


def _encode_cursor(scope: str, anchor: int | None, fingerprint: str) -> str:
    # Distinguish an empty feed from a real action 0. The checksum detects
    # transcription mistakes independently of legitimate feed revisions.
    position = "start" if anchor is None else str(anchor)
    body = f"pb2.{scope}.{position}.{fingerprint}"
    return f"{body}.{sha256(body.encode()).hexdigest()[:12]}"


@dataclass(frozen=True)
class _Cursor:
    anchor: int | None
    fingerprint: str
    legacy_offset: int | None = None

    @classmethod
    def parse(cls, token: str, scope: str):
        match = _CURSOR.fullmatch(token) or _LEGACY.fullmatch(token)
        if not match:
            raise ToolError("Invalid cursor. Use next_cursor from a previous response.")
        if match[1] != scope:
            raise ToolError(
                "Cursor game or filters changed. Request a fresh snapshot without a cursor."
            )
        if match.re is _LEGACY:
            return cls(None, match[3], legacy_offset=int(match[2]))
        anchor = None if match[2] == "start" else int(match[2])
        if token != _encode_cursor(scope, anchor, match[3]):
            raise ToolError("Invalid cursor checksum. Copy next_cursor exactly.")
        return cls(anchor, match[3])


def _resync(game_id: str, code: str, reason: str) -> CallToolResult:
    return single(
        {
            "gameId": game_id,
            "resync_required": True,
            "reason_code": code,
            "reason": f"{reason} Start over without cursor, snapshot_id or offset.",
            "next_cursor": None,
        }
    )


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

    def positions_after(self, action_number: int) -> list[int]:
        return [
            i + 1
            for i, a in enumerate(self.actions)
            if int(a["actionNumber"]) == action_number
        ]


@dataclass
class _Slot:
    lock: Lock = field(default_factory=Lock)
    feed: Feed | None = None
    expires: float = 0


class FeedCache:
    """Bounded, process-local snapshots. Only calls for the same game wait on I/O."""

    def __init__(self, seconds: int, snapshot_seconds: int = 120):
        self.seconds = seconds
        self.snapshot_seconds = snapshot_seconds
        self._slots: OrderedDict[str, _Slot] = OrderedDict()
        self._snapshots: OrderedDict[str, tuple[float, str, Feed]] = OrderedDict()
        self._lock = Lock()

    def pin(self, snapshot_id: str, scope: str, feed: Feed) -> None:
        # Refreshes replace, never mutate, a Feed. Keep a reference, not a copy.
        with self._lock:
            now = monotonic()
            while self._snapshots:
                expires, _, _ = next(iter(self._snapshots.values()))
                if expires > now and len(self._snapshots) < 32:
                    break
                self._snapshots.popitem(last=False)
            self._snapshots[snapshot_id] = (now + self.snapshot_seconds, scope, feed)

    def pinned(self, snapshot_id: str, scope: str) -> Feed | None:
        if not re.fullmatch(r"s1\.[0-9a-f]{24}", snapshot_id):
            raise ToolError("Invalid snapshot_id. Copy snapshot_id from a snapshot.")
        with self._lock:
            item = self._snapshots.get(snapshot_id)
            if item is None:
                return None
            expires, saved_scope, feed = item
            if monotonic() >= expires:
                del self._snapshots[snapshot_id]
                return None
            if saved_scope != scope:
                raise ToolError(
                    "Snapshot game or filters changed. Start a new snapshot."
                )
            return feed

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
    snapshot_id: str | None = None,
) -> CallToolResult:
    updates = cursor is not None or since_action_number is not None
    if cursor is not None and since_action_number is not None:
        raise ToolError("Use cursor or since_action_number, not both.")
    if updates and offset:
        raise ToolError("Offset is for browsing history only. Omit it for updates.")
    if updates and snapshot_id is not None:
        raise ToolError("Omit snapshot_id for live updates.")

    scope = filters.scope(game_id)
    parsed = _Cursor.parse(cursor, scope) if cursor is not None else None
    if snapshot_id is not None:
        feed = cache.pinned(snapshot_id, scope)
        if feed is None:
            return _resync(
                game_id, "snapshot_expired", "Snapshot expired or no longer available."
            )
    else:
        feed = cache.get(game_id, fetch)

    actions = feed.actions
    start = 0
    anchor = parsed.anchor if parsed else since_action_number
    if parsed and parsed.legacy_offset is not None:
        # pb1 has no action ID. Upgrade only if the old prefix still matches.
        start = parsed.legacy_offset
        if start > len(actions) or feed.prefixes[start] != parsed.fingerprint:
            return _resync(
                game_id, "legacy_history_changed", "Legacy cursor history changed."
            )
    elif anchor is not None:
        positions = feed.positions_after(anchor)
        if since_action_number == 0 and not positions:
            positions = [0]
        if parsed is None and len(positions) != 1:
            raise ToolError(
                "Action number missing or ambiguous. Request a fresh snapshot without since_action_number."
            )
        if not positions:
            return _resync(game_id, "anchor_missing", "Cursor action is missing.")
        if len(positions) > 1:
            return _resync(game_id, "anchor_ambiguous", "Cursor action is ambiguous.")
        start = positions[0]

    indices = [i for i in range(start, len(actions)) if filters.matches(actions[i])]
    if not updates:
        indices.reverse()

    def continuation(count: int) -> Row:
        # A snapshot starts tracking at the live edge, independently of older
        # pages. For updates, never step past a matching event that didn't fit.
        end = (
            indices[count - 1] + 1 if updates and count < len(indices) else len(actions)
        )
        last = int(actions[end - 1]["actionNumber"]) if end else None
        result = {
            "next_cursor": _encode_cursor(scope, last, feed.prefixes[end]),
            "last_action_number": last,
        }
        if updates:
            result.update(new_events=count, next_offset=None)
        return result

    metadata = dict(feed.metadata) if detail == "full" else {}
    metadata.update(gameId=game_id, mode="updates" if updates else "snapshot")
    if updates:
        metadata["resync_required"] = False
        if parsed is not None:
            metadata["history_changed"] = feed.prefixes[start] != parsed.fingerprint
    else:
        metadata["snapshot_id"] = snapshot_id or f"s1.{secrets.token_hex(12)}"
    if actions:
        metadata["latest"] = {
            k: actions[-1][k]
            for k in ("period", "clock", "scoreHome", "scoreAway")
            if k in actions[-1]
        }
    result = page(
        [actions[i] for i in indices],
        detail,
        limit,
        offset,
        compact="actionNumber period clock teamTricode description scoreHome scoreAway",
        extra="actionType subType personId playerName",
        metadata=metadata,
        page_metadata=continuation,
    )
    if not updates and snapshot_id is None:
        cache.pin(metadata["snapshot_id"], scope, feed)
    return result
