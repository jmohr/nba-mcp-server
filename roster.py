"""On-demand NBA roster snapshots, shared by search and active-player tools."""

import logging
import os
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock

from nba_api.stats.endpoints import CommonAllPlayers
from nba_api.stats.library.parameters import Season
from nba_api.stats.static import players
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    model_validator,
)
from requests.exceptions import RequestException

TTL = timedelta(hours=6)
RETRY_DELAY = timedelta(minutes=5)
log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def normalize(name: str) -> str:
    return "".join(
        c
        for c in unicodedata.normalize("NFD", name.casefold())
        if not unicodedata.combining(c)
    )


class Player(BaseModel):
    # Accept both NBA column names and the compact, normalized cache format.
    model_config = ConfigDict(validate_by_name=True, str_strip_whitespace=True)

    id: PositiveInt = Field(validation_alias="PERSON_ID")
    full_name: str = Field(validation_alias="DISPLAY_FIRST_LAST", min_length=1)
    last_first: str | None = Field(None, validation_alias="DISPLAY_LAST_COMMA_FIRST")
    is_active: bool = Field(validation_alias="ROSTERSTATUS")
    team_id: int | None = Field(None, validation_alias="TEAM_ID")
    team_abbreviation: str | None = Field(None, validation_alias="TEAM_ABBREVIATION")

    def as_row(self) -> dict:
        last, comma, first = (self.last_first or "").partition(",")
        if not comma:
            first, _, last = self.full_name.rpartition(" ")
        return {
            "id": self.id,
            "full_name": self.full_name,
            "first_name": first.strip(),
            "last_name": last.strip(),
            "is_active": self.is_active,
            "team_id": self.team_id or None,
            "team_abbreviation": self.team_abbreviation or None,
        }


class Snapshot(BaseModel):
    season: str
    fetched_at: AwareDatetime
    roster: list[Player]

    @model_validator(mode="after")
    def check_roster(self):
        if not any(p.is_active for p in self.roster):
            raise ValueError("No active players in roster")
        if len({p.id for p in self.roster}) != len(self.roster):
            raise ValueError("Duplicate player IDs in roster")
        return self

    def fresh(self, now: datetime) -> bool:
        return (
            self.season == Season.default
            and timedelta(0) <= now - self.fetched_at < TTL
        )

    @classmethod
    def download(cls):
        data = CommonAllPlayers(
            is_only_current_season=1, season=Season.default, timeout=10
        ).get_normalized_dict()
        return cls(
            season=Season.default, fetched_at=_now(), roster=data["CommonAllPlayers"]
        )


class RosterCache:
    def __init__(self, directory: Path, *, offline: bool = False):
        self.path = directory / "roster.json"
        self.offline = offline
        self._lock = Lock()
        self._snapshot: Snapshot | None = None
        self._retry_at: datetime | None = None
        self._saved = False

    def _load(self) -> Snapshot | None:
        try:
            return Snapshot.model_validate_json(self.path.read_bytes())
        except (OSError, ValueError):
            return None

    def _save(self, snapshot: Snapshot) -> None:
        # Readers in other containers see either the old file or the complete new one.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.path.parent) as tmp:
            staged = Path(tmp) / "roster.json"
            staged.write_text(snapshot.model_dump_json(), encoding="utf-8")
            staged.replace(self.path)

    def _get(self, *, force: bool = False) -> tuple[Snapshot | None, str]:
        with self._lock:
            now = _now()
            if self._snapshot is None or not self._snapshot.fresh(now):
                disk = self._load()
                if disk and (
                    not self._snapshot or disk.fetched_at > self._snapshot.fetched_at
                ):
                    self._snapshot = disk
                    self._saved = True
            cached = self._snapshot
            fresh = cached is not None and cached.fresh(now)
            fallback = (
                "bundled" if cached is None else ("cache" if fresh else "stale_cache")
            )
            backing_off = self._retry_at is not None and now < self._retry_at
            if self.offline or (not force and (fresh or backing_off)):
                return cached, fallback

            try:
                snapshot = Snapshot.download()
            except (
                RequestException,
                ValueError,
                LookupError,
                TypeError,
                AttributeError,
            ) as exc:
                self._retry_at = _now() + RETRY_DELAY
                log.warning(
                    "Roster refresh failed (%s); using %s", type(exc).__name__, fallback
                )
                return cached, fallback

            self._snapshot = snapshot
            self._retry_at = None
            try:
                self._save(snapshot)
                self._saved = True
            except OSError:
                self._saved = False
                log.warning("Roster cache is not writable; using memory only")
            return snapshot, "nba.com"

    def refresh(self) -> dict:
        snapshot, source = self._get(force=True)
        return {
            "refreshed": source == "nba.com",
            "source": source,
            "offline": self.offline,
            "persisted": self._saved,
            "season": snapshot.season if snapshot else None,
            "fetched_at": snapshot.fetched_at.isoformat() if snapshot else None,
            "active_count": sum(p.is_active for p in snapshot.roster)
            if snapshot
            else len(players.get_active_players()),
        }

    def lookup(self, query: str = "", *, active_only: bool = True) -> list[dict]:
        snapshot, source = self._get()
        needle = normalize(query)
        current = {p.id: p for p in snapshot.roster} if snapshot else {}
        rows = [
            p.as_row()
            for p in current.values()
            if (not active_only or p.is_active) and needle in normalize(p.full_name)
        ]
        # Live IDs win. In particular, a player missing from the current season
        # must not stay active just because the bundled database still says so.
        if not snapshot or not active_only:
            for player in players.get_players():
                if player["id"] in current or needle not in normalize(
                    player["full_name"]
                ):
                    continue
                if snapshot:
                    player["is_active"] = False
                if not active_only or player["is_active"]:
                    rows.append(player)
        as_of = snapshot.fetched_at.isoformat() if snapshot else None
        for row in rows:
            row["roster_source"] = source
            row["roster_as_of"] = as_of
        return rows


def default_cache() -> RosterCache:
    directory = os.getenv("NBA_MCP_CACHE_DIR", "~/.cache/nba-mcp-server")
    return RosterCache(
        Path(directory).expanduser(), offline=os.getenv("NBA_MCP_ROSTER_OFFLINE") == "1"
    )
