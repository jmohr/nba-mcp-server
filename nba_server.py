"""Read-only NBA statistics and live games over MCP stdio."""

import re
from datetime import date
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from nba_api.live.nba import endpoints as live
from nba_api.stats import endpoints as stats
from nba_api.stats.library.parameters import Season
from nba_api.stats.static import teams
from pydantic import AfterValidator, Field
from requests.exceptions import RequestException, Timeout

from config import Detail, Limit, Offset, settings
from play_by_play import FeedCache, Filters, read_plays
from responses import Row, page, single
from roster import default_cache, normalize

mcp = MCPServer(
    "nba_mcp_server",
    instructions=(
        "Read compact/standard rows in columns order. Use full for all fields, "
        "not all pages. When has_more is true and more rows are needed, repeat "
        "the same query with offset=next_offset. For play-by-play history also "
        "pass snapshot_id. For live updates use cursor=next_cursor instead, "
        "keeping the same game and filters."
    ),
)
rosters = default_cache()
play_feeds = FeedCache(settings.live_cache_seconds, settings.pbp_snapshot_seconds)
TIMEOUT = 30


def _season_for_year(year: str) -> str:
    return f"{year}-{(int(year) + 1) % 100:02d}"


def _validate_season(value: str) -> str:
    if value != _season_for_year(value[:4]):
        raise ValueError("Use consecutive season years, e.g. 2025-26.")
    return value


NBAId = (
    Annotated[str, Field(pattern=r"^[1-9][0-9]*$")]
    | Annotated[int, Field(gt=0, strict=True)]
)
GameId = Annotated[str, Field(pattern=r"^[0-9]{10}$")]
Year = Annotated[str, Field(pattern=r"^[0-9]{4}$")]
NBASeason = Annotated[
    str, Field(pattern=r"^[0-9]{4}-[0-9]{2}$"), AfterValidator(_validate_season)
]
SeasonType = Literal["Regular Season", "Playoffs", "Pre Season", "PlayIn", "All Star"]
PerMode = Literal["PerGame", "Totals"]


def _fetch(endpoint, *, raw: bool = False, **kwargs) -> Row:
    """Keep raw live feeds; normalize stats tables by name."""
    try:
        response = endpoint(timeout=TIMEOUT, **kwargs)
        data = response.get_dict() if raw else response.get_normalized_dict()
    except Timeout as exc:
        raise ToolError("NBA.com timed out. Try again later.") from exc
    except RequestException as exc:
        raise ToolError("Could not reach NBA.com. Try again later.") from exc
    except (ValueError, KeyError, IndexError) as exc:
        raise ToolError(
            "Unexpected NBA.com response. Check the inputs or retry later."
        ) from exc
    if not data:
        raise ToolError("NBA.com returned an empty response. Try again later.")
    return data


def _team_id(name: str) -> int:
    name = name.strip()
    if not name:
        raise ToolError("Provide a team name or abbreviation.")
    by_code = teams.find_team_by_abbreviation(re.escape(name))
    if by_code:
        return by_code["id"]
    matches = teams.find_teams_by_full_name(re.escape(name))
    if not matches:
        raise ToolError(f"No NBA team found for '{name}'.")
    if len(matches) > 1:
        choices = ", ".join(team["full_name"] for team in matches)
        raise ToolError(f"Ambiguous team name. Choose one of: {choices}.")
    return matches[0]["id"]


def _games(
    mode: Literal["P", "T"],
    target_id: NBAId,
    season_type: SeasonType,
    *,
    dates: list[date] | None = None,
    **filters,
) -> list[Row]:
    target = str(target_id)
    if mode == "P":
        key = "PLAYER_ID"
        filters["player_id_nullable"] = target
    else:
        key = "TEAM_ID"
        filters["team_id_nullable"] = target
    start, end = (str(min(dates)), str(max(dates))) if dates is not None else ("", "")
    rows = _fetch(
        stats.LeagueGameFinder,
        player_or_team_abbreviation=mode,
        season_type_nullable=season_type,
        date_from_nullable=start,
        date_to_nullable=end,
        **filters,
    )["LeagueGameFinderResults"]
    # Never present team totals as a player's box score, even if a filter was ignored.
    if any(str(row.get(key)) != target for row in rows):
        raise ToolError(f"NBA.com returned game logs that do not match {key} {target}.")
    if dates:
        rows = [row for row in rows if start <= row["GAME_DATE"][:10] <= end]
    return sorted(rows, key=lambda row: row["GAME_DATE"], reverse=True)


def _score(game: Row) -> Row:
    summary = {
        key: game.get(key)
        for key in ("gameId", "gameStatusText", "period", "gameClock", "gameTimeUTC")
    }
    for side in ("away", "home"):
        team = game.get(side + "Team") or {}
        summary[side] = team.get("teamTricode")
        summary[side + "Score"] = team.get("score")
    return summary


@mcp.tool()
def nba_live_scoreboard(
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get today's live or latest scoreboard, including game IDs for other live tools."""
    data = _fetch(live.ScoreBoard, raw=True)
    board = data["scoreboard"]
    games = board["games"]
    metadata = {"gameDate": board.get("gameDate")}
    if detail == "full":
        metadata.update({k: v for k, v in board.items() if k != "games"})
        metadata["meta"] = data.get("meta")
    else:
        games = [
            {**_score(game), "gameLeaders": game.get("gameLeaders")} for game in games
        ]
    return page(
        games,
        detail,
        limit,
        offset,
        compact="gameId away awayScore home homeScore gameStatusText period gameClock gameTimeUTC",
        extra="gameLeaders",
        metadata=metadata,
    )


@mcp.tool()
def nba_live_boxscore(
    game_id: GameId,
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get the live team and player box score. Keep leading zeros in the game ID."""
    data = _fetch(live.BoxScore, raw=True, game_id=game_id)
    game = data["game"]
    rows = []
    if detail == "full":
        # Page team totals independently so headers don't exhaust the budget.
        rows.append(
            {
                "section": "game",
                "meta": data.get("meta"),
                "game": {
                    k: v for k, v in game.items() if k not in ("homeTeam", "awayTeam")
                },
            }
        )
    for side in ("awayTeam", "homeTeam"):
        team = game.get(side) or {}
        if detail == "full":
            rows.append(
                {
                    "section": side,
                    "team": {k: v for k, v in team.items() if k != "players"},
                }
            )
        for player in team.get("players", []):
            if detail == "full":
                rows.append({"section": side, "player": player})
            else:
                rows.append(
                    {
                        **player,
                        **(player.get("statistics") or {}),
                        "team": team.get("teamTricode"),
                    }
                )
    return page(
        rows,
        detail,
        limit,
        offset,
        compact="team personId name minutes points reboundsTotal assists",
        extra="starter oncourt steals blocks turnovers plusMinusPoints",
        metadata=_score(game),
    )


@mcp.tool()
def nba_live_play_by_play(
    game_id: GameId,
    detail: Detail = settings.default_detail,
    limit: Limit = settings.pbp_default_limit,
    offset: Offset = 0,
    cursor: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
    since_action_number: Annotated[int, Field(ge=0)] | None = None,
    period: Annotated[int, Field(ge=1)] | None = None,
    player_id: NBAId | None = None,
    team_id: NBAId | None = None,
    scoring_only: bool = False,
    snapshot_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
) -> CallToolResult:
    """Newest first. For older pages pass snapshot_id and offset=next_offset.
    For live updates use only cursor=next_cursor with the same game and filters.
    Updates follow feed order; while has_more, continue with next_cursor.
    history_changed flags revisions, not a restart. If resync_required, start
    fresh without cursor, snapshot_id or offset. Alternatively resume after
    an exact since_action_number.
    """
    return read_plays(
        game_id,
        cache=play_feeds,
        fetch=lambda: _fetch(live.PlayByPlay, raw=True, game_id=game_id),
        detail=detail,
        limit=limit,
        offset=offset,
        cursor=cursor,
        since_action_number=since_action_number,
        snapshot_id=snapshot_id,
        filters=Filters(
            period=period,
            player_id=int(player_id) if player_id is not None else None,
            team_id=int(team_id) if team_id is not None else None,
            scoring_only=scoring_only,
        ),
    )


@mcp.tool()
def nba_list_todays_games(
    game_date: date,
    league_id: str = "00",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get the ScoreboardV3 schedule and line scores for any date (YYYY-MM-DD)."""
    data = _fetch(stats.ScoreboardV3, game_date=str(game_date), league_id=league_id)
    if detail != "full":
        data = {k: data[k] for k in ("GameHeader", "LineScore")}
    return page(
        _tables(data),
        detail,
        limit,
        offset,
        compact="table gameId gameStatusText gameTimeUTC teamTricode score",
        extra="gameStatus period gameClock teamId teamName wins losses",
        metadata={"gameDate": str(game_date), "leagueId": league_id},
    )


def _roster_page(
    rows: list[Row], detail: Detail, limit: int, offset: int, *, search: bool
) -> CallToolResult:
    metadata = {}
    if rows:
        for key in ("roster_source", "roster_as_of"):
            metadata[key] = rows[0][key]
        rows = [{k: v for k, v in row.items() if k not in metadata} for row in rows]
    return page(
        rows,
        detail,
        limit,
        offset,
        compact="id full_name team_abbreviation" + (" is_active" if search else ""),
        extra="team_id first_name last_name",
        metadata=metadata,
    )


@mcp.tool()
def nba_search_players(
    name: str,
    active_only: bool = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    offset: Offset = 0,
    detail: Detail = settings.default_detail,
) -> CallToolResult:
    """Find current and historical players by literal name, ignoring case and accents."""
    query = name.strip()
    if not query:
        raise ToolError("Provide a player name.")
    matches = rosters.lookup(query, active_only=active_only)
    exact = normalize(query)
    matches.sort(
        key=lambda p: (
            normalize(p["full_name"]) != exact,
            not p["is_active"],
        )
    )
    return _roster_page(matches, detail, limit, offset, search=True)


@mcp.tool()
def nba_list_active_players(
    team_name: str | None = None,
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """List rostered players by surname, optionally by team. Follow next_offset for more."""
    team = _team_id(team_name) if team_name is not None else None
    rows = rosters.lookup()
    if team is not None:
        if not any(row.get("team_id") for row in rows):
            raise ToolError(
                "Team assignments unavailable. Refresh the roster when online."
            )
        rows = [row for row in rows if row.get("team_id") == team]
    rows.sort(
        key=lambda p: (normalize(p["last_name"]), normalize(p["first_name"]), p["id"])
    )
    return _roster_page(rows, detail, limit, offset, search=False)


@mcp.tool()
def nba_refresh_roster() -> CallToolResult:
    """Refresh the NBA roster now. If refreshed is false, the prior data is still in use."""
    return single(rosters.refresh())


def _tables(data: Row) -> list[Row]:
    """Preserve the source table for each record when paging multiple result sets."""
    return [{"table": name, **row} for name, rows in data.items() for row in rows]


BOX_STATS = "MIN PTS REB AST"
BOX_EXTRA = "STL BLK TOV FGM FGA FG_PCT FG3M FG3A FG3_PCT FTM FTA FT_PCT PLUS_MINUS"
GAME_FIELDS = "GAME_ID GAME_DATE MATCHUP WL " + BOX_STATS


@mcp.tool()
def nba_common_player_info(
    player_id: NBAId,
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get player bio, team and draft information. Find IDs with nba_search_players."""
    data = _fetch(stats.CommonPlayerInfo, player_id=str(player_id))
    if detail != "full":
        data = {k: v for k, v in data.items() if k != "AvailableSeasons"}
    return page(
        _tables(data),
        detail,
        limit,
        offset,
        compact="table PERSON_ID DISPLAY_FIRST_LAST POSITION TEAM_ABBREVIATION DRAFT_YEAR DRAFT_NUMBER TimeFrame PTS REB AST",
        extra="JERSEY HEIGHT WEIGHT BIRTHDATE COUNTRY SCHOOL ROSTERSTATUS",
    )


@mcp.tool()
def nba_player_career_stats(
    player_id: NBAId,
    per_mode: Literal["PerGame", "Totals", "Per36"] = "PerGame",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get career and season statistics, including regular season and playoffs."""
    data = _fetch(
        stats.PlayerCareerStats, player_id=str(player_id), per_mode36=per_mode
    )
    if detail != "full":
        data = {k: v for k, v in data.items() if not k.startswith("SeasonRankings")}
    return page(
        _tables(data),
        detail,
        limit,
        offset,
        compact="table SEASON_ID TEAM_ABBREVIATION GP " + BOX_STATS,
        extra="GS PLAYER_AGE " + BOX_EXTRA,
        metadata={"player_id": player_id, "per_mode": per_mode},
    )


@mcp.tool()
def nba_player_season_stats(
    player_id: NBAId,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    measure_type: Literal["Base", "Advanced"] = "Base",
    per_mode: PerMode = "PerGame",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get a player's season line. Use Advanced for ratings, usage and true shooting."""
    rows = _fetch(
        stats.PlayerDashboardByGeneralSplits,
        player_id=str(player_id),
        season=season,
        season_type_playoffs=season_type,
        per_mode_detailed=per_mode,
        measure_type_detailed=measure_type,
    )["OverallPlayerDashboard"]
    return page(
        rows,
        detail,
        limit,
        offset,
        compact="GP W L OFF_RATING DEF_RATING NET_RATING USG_PCT TS_PCT " + BOX_STATS,
        extra="PACE PIE AST_PCT REB_PCT EFG_PCT " + BOX_EXTRA,
        metadata={"player_id": player_id, "season": season, "per_mode": per_mode},
    )


@mcp.tool()
def nba_player_shooting_splits(
    player_id: NBAId,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get season shooting totals and percentages by shot distance, area and type."""
    data = _fetch(
        stats.PlayerDashboardByShootingSplits,
        player_id=str(player_id),
        season=season,
        season_type_playoffs=season_type,
    )
    return page(
        _tables(data),
        detail,
        limit,
        offset,
        compact="table GROUP_VALUE PLAYER_NAME FGM FGA FG_PCT",
        extra="GROUP_SET FG3M FG3A FG3_PCT EFG_PCT BLKA",
        metadata={"player_id": player_id, "season": season},
    )


@mcp.tool()
def nba_player_game_logs(
    player_id: NBAId,
    date_range: Annotated[list[date], Field(min_length=2, max_length=2)],
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get player game lines between two inclusive YYYY-MM-DD dates, newest first."""
    return page(
        _games("P", player_id, season_type, dates=date_range),
        detail,
        limit,
        offset,
        compact=GAME_FIELDS,
        extra=BOX_EXTRA,
        metadata={"player_id": player_id},
    )


@mcp.tool()
def nba_player_recent_averages(
    player_id: NBAId,
    last_n: Literal[5, 10, 20] = 5,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
) -> CallToolResult:
    """Average the last N player appearances in one season. GP is the actual sample size."""
    games = _games("P", player_id, season_type, season_nullable=season)[:last_n]
    result: Row = {
        "PLAYER_ID": int(player_id),
        "GP": len(games),
        "LAST_N": last_n,
        "SEASON": season,
    }
    if not games:
        return single(result)

    totals = {}
    for stat in (
        "MIN",
        "PTS",
        "REB",
        "AST",
        "STL",
        "BLK",
        "TOV",
        "FGM",
        "FGA",
        "FG3M",
        "FG3A",
        "FTM",
        "FTA",
    ):
        values = [game.get(stat) for game in games]
        total = None if None in values else sum(values)
        totals[stat] = total
        result[stat] = round(total / len(games), 2) if total is not None else None
    # Percentages use aggregate attempts, not the mean of game percentages.
    for shot in ("FG", "FG3", "FT"):
        makes, attempts = totals[f"{shot}M"], totals[f"{shot}A"]
        result[f"{shot}_PCT"] = (
            round(makes / attempts, 3) if makes is not None and attempts else None
        )
    return single(result)


@mcp.tool()
def nba_player_head_to_head(
    player_id: NBAId,
    opponent_player_id: NBAId,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Pair game lines for opposing players. These are not individual defensive assignments."""
    if str(player_id) == str(opponent_player_id):
        raise ToolError("Choose two different players.")
    first = _games("P", player_id, season_type, season_nullable=season)
    second = _games("P", opponent_player_id, season_type, season_nullable=season)
    opponents = {row["GAME_ID"]: row for row in second}
    pairs = [
        {"player": row, "opponent": other}
        for row in first
        if (other := opponents.get(row["GAME_ID"]))
        and other["TEAM_ID"] != row["TEAM_ID"]
    ]
    if detail != "full":
        fields = (
            GAME_FIELDS + (" " + BOX_EXTRA if detail == "standard" else "")
        ).split()
        pairs = [
            {
                side: {k: row[k] for k in fields if k in row}
                for side, row in pair.items()
            }
            for pair in pairs
        ]
    return page(
        pairs,
        detail,
        limit,
        offset,
        metadata={"player_id": player_id, "opponent_player_id": opponent_player_id},
    )


@mcp.tool()
def nba_team_game_logs_by_name(
    team_name: str,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get a team's season schedule of played games and results by name or abbreviation."""
    rows = _fetch(
        stats.TeamGameLogs,
        team_id_nullable=str(_team_id(team_name)),
        season_nullable=season,
        season_type_nullable=season_type,
    )["TeamGameLogs"]
    return page(
        rows,
        detail,
        limit,
        offset,
        compact="TEAM_ID GAME_ID GAME_DATE MATCHUP WL",
        extra="PTS REB AST PLUS_MINUS",
    )


@mcp.tool()
def nba_fetch_game_results(
    team_id: NBAId,
    dates: Annotated[list[date], Field(min_length=1)],
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get team game stats from the earliest to latest date inclusive (YYYY-MM-DD)."""
    return page(
        _games("T", team_id, season_type, dates=dates),
        detail,
        limit,
        offset,
        compact=GAME_FIELDS + " PLUS_MINUS",
        extra="STL BLK TOV FG_PCT FG3_PCT FT_PCT",
        metadata={"team_id": team_id},
    )


@mcp.tool()
def nba_team_head_to_head(
    team_name: str,
    opponent_name: str,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get head-to-head games from the first team's perspective, including WL and margin."""
    team, opponent = _team_id(team_name), _team_id(opponent_name)
    if team == opponent:
        raise ToolError("Choose two different teams.")
    rows = _games(
        "T",
        team,
        season_type,
        vs_team_id_nullable=str(opponent),
        season_nullable=season,
    )
    return page(
        rows,
        detail,
        limit,
        offset,
        compact=GAME_FIELDS + " PLUS_MINUS",
        extra="STL BLK TOV FG_PCT FG3_PCT FT_PCT",
    )


def _standings(season: str, season_type: SeasonType) -> list[Row]:
    return _fetch(stats.LeagueStandingsV3, season=season, season_type=season_type)[
        "Standings"
    ]


STANDINGS = "TeamName Conference PlayoffRank WINS LOSSES WinPCT ConferenceGamesBack"
STANDINGS_EXTRA = (
    "TeamID TeamCity LeagueRank Division DivisionRank HOME ROAD L10 CurrentStreak"
)


@mcp.tool()
def nba_team_standings(
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get records and conference seeds. Standard adds league and division rankings."""
    return page(
        _standings(season, season_type),
        detail,
        limit,
        offset,
        compact=STANDINGS,
        extra=STANDINGS_EXTRA,
        metadata={"season": season, "season_type": season_type},
    )


@mcp.tool()
def nba_team_stats_by_name(
    team_name: str,
    season_type: SeasonType = "Regular Season",
    per_mode: PerMode = "PerGame",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get year-by-year team statistics by unambiguous name or abbreviation."""
    rows = _fetch(
        stats.TeamYearByYearStats,
        team_id=_team_id(team_name),
        per_mode_simple=per_mode,
        season_type_all_star=season_type,
    )["TeamStats"]
    return page(
        rows,
        detail,
        limit,
        offset,
        compact="YEAR TEAM_NAME WINS LOSSES WIN_PCT PTS REB AST",
        extra="CONF_RANK DIV_RANK " + BOX_EXTRA,
    )


@mcp.tool()
def nba_all_teams_stats(
    years: Annotated[list[Year], Field(min_length=1)] | None = None,
    season_type: SeasonType = "Regular Season",
    detail: Detail = settings.default_detail,
    limit: Limit = settings.default_page_size,
    offset: Offset = 0,
) -> CallToolResult:
    """Get standings across multiple season start years (YYYY), defaulting to this season."""
    rows = []
    for year in years or [Season.default[:4]]:
        standings = _standings(_season_for_year(year), season_type)
        rows.extend({**row, "Season": year} for row in standings)
    return page(
        rows,
        detail,
        limit,
        offset,
        compact="Season " + STANDINGS,
        extra=STANDINGS_EXTRA,
        metadata={"season_type": season_type},
    )


@mcp.tool()
def nba_league_leaders(
    stat: Literal[
        "PTS", "REB", "AST", "STL", "BLK", "FG3M", "FG_PCT", "FG3_PCT", "FT_PCT"
    ] = "PTS",
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    per_mode: PerMode = "PerGame",
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
    min_games: Annotated[int, Field(ge=1)] = 1,
    detail: Detail = settings.default_detail,
    offset: Offset = 0,
) -> CallToolResult:
    """Top players by NBA dashboard rank. Filter by GP; no official qualification minimums."""
    rows = _fetch(
        stats.LeagueDashPlayerStats,
        season=season,
        season_type_all_star=season_type,
        per_mode_detailed=per_mode,
    )["LeagueDashPlayerStats"]
    rank = f"{stat}_RANK"
    eligible = [row for row in rows if row["GP"] >= min_games and row[rank] is not None]
    eligible.sort(key=lambda row: row[rank])
    return page(
        eligible,
        detail,
        limit,
        offset,
        compact=f"PLAYER_ID PLAYER_NAME TEAM_ABBREVIATION GP {stat} {rank}",
        extra="MIN PTS REB AST STL BLK",
        metadata={"stat": stat, "per_mode": per_mode},
    )


if __name__ == "__main__":
    mcp.run(transport="stdio")
