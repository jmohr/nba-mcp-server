"""Read-only NBA statistics and live games over MCP stdio."""

import re
from datetime import date
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from nba_api.live.nba import endpoints as live
from nba_api.stats import endpoints as stats
from nba_api.stats.library.parameters import Season
from nba_api.stats.static import teams
from pydantic import AfterValidator, Field
from requests.exceptions import RequestException, Timeout

from roster import default_cache, normalize

mcp = MCPServer("nba_mcp_server")
rosters = default_cache()
TIMEOUT = 30


def _season_for_year(year: str) -> str:
    return f"{year}-{(int(year) + 1) % 100:02d}"


def _validate_season(value: str) -> str:
    if value != _season_for_year(value[:4]):
        raise ValueError("Use consecutive season years, e.g. 2025-26.")
    return value


Row = dict[str, Any]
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
    """Keep raw payloads for live, bio and career tools; normalize stats tables by name."""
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


@mcp.tool()
def nba_live_scoreboard() -> Row:
    """Get today's live or latest scoreboard, including game IDs for other live tools."""
    return _fetch(live.ScoreBoard, raw=True)


@mcp.tool()
def nba_live_boxscore(game_id: GameId) -> Row:
    """Get the live team and player box score. Keep leading zeros in the game ID."""
    return _fetch(live.BoxScore, raw=True, game_id=game_id)


@mcp.tool()
def nba_live_play_by_play(game_id: GameId) -> Row:
    """Get chronological live actions for a 10-digit NBA game ID."""
    return _fetch(live.PlayByPlay, raw=True, game_id=game_id)


@mcp.tool()
def nba_list_todays_games(game_date: date, league_id: str = "00") -> Row:
    """Get the ScoreboardV3 schedule and line scores for any date (YYYY-MM-DD)."""
    return _fetch(stats.ScoreboardV3, game_date=str(game_date), league_id=league_id)


@mcp.tool()
def nba_search_players(
    name: str,
    active_only: bool = False,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> list[Row]:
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
    return matches[:limit]


@mcp.tool()
def nba_list_active_players(team_name: str | None = None) -> list[Row]:
    """List rostered players, optionally by team. Check roster_source and roster_as_of for freshness."""
    team = _team_id(team_name) if team_name is not None else None
    rows = rosters.lookup()
    if team is None:
        return rows
    if not any(row.get("team_id") for row in rows):
        raise ToolError("Team assignments unavailable. Refresh the roster when online.")
    return [row for row in rows if row.get("team_id") == team]


@mcp.tool()
def nba_refresh_roster() -> Row:
    """Refresh the NBA roster now. If refreshed is false, the prior data is still in use."""
    return rosters.refresh()


@mcp.tool()
def nba_common_player_info(player_id: NBAId) -> Row:
    """Get player bio, team and draft information. Find IDs with nba_search_players."""
    return _fetch(stats.CommonPlayerInfo, raw=True, player_id=str(player_id))


@mcp.tool()
def nba_player_career_stats(
    player_id: NBAId, per_mode: Literal["PerGame", "Totals", "Per36"] = "PerGame"
) -> Row:
    """Get career and season statistics, including regular season and playoffs."""
    return _fetch(
        stats.PlayerCareerStats, raw=True, player_id=str(player_id), per_mode36=per_mode
    )


@mcp.tool()
def nba_player_season_stats(
    player_id: NBAId,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
    measure_type: Literal["Base", "Advanced"] = "Base",
    per_mode: PerMode = "PerGame",
) -> list[Row]:
    """Get a player's season line. Use Advanced for ratings, usage and true shooting."""
    return _fetch(
        stats.PlayerDashboardByGeneralSplits,
        player_id=str(player_id),
        season=season,
        season_type_playoffs=season_type,
        per_mode_detailed=per_mode,
        measure_type_detailed=measure_type,
    )["OverallPlayerDashboard"]


@mcp.tool()
def nba_player_shooting_splits(
    player_id: NBAId,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
) -> Row:
    """Get season shooting totals and percentages by shot distance, area and type."""
    return _fetch(
        stats.PlayerDashboardByShootingSplits,
        player_id=str(player_id),
        season=season,
        season_type_playoffs=season_type,
    )


@mcp.tool()
def nba_player_game_logs(
    player_id: NBAId,
    date_range: Annotated[list[date], Field(min_length=2, max_length=2)],
    season_type: SeasonType = "Regular Season",
) -> list[Row]:
    """Get player game lines between two inclusive YYYY-MM-DD dates, newest first."""
    return _games("P", player_id, season_type, dates=date_range)


@mcp.tool()
def nba_player_recent_averages(
    player_id: NBAId,
    last_n: Literal[5, 10, 20] = 5,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
) -> Row:
    """Average the last N player appearances in one season. GP is the actual sample size."""
    games = _games("P", player_id, season_type, season_nullable=season)[:last_n]
    result: Row = {
        "PLAYER_ID": int(player_id),
        "GP": len(games),
        "LAST_N": last_n,
        "SEASON": season,
    }
    if not games:
        return result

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
    return result


@mcp.tool()
def nba_player_head_to_head(
    player_id: NBAId,
    opponent_player_id: NBAId,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
) -> list[Row]:
    """Pair game lines for opposing players. These are not individual defensive assignments."""
    if str(player_id) == str(opponent_player_id):
        raise ToolError("Choose two different players.")
    first = _games("P", player_id, season_type, season_nullable=season)
    second = _games("P", opponent_player_id, season_type, season_nullable=season)
    opponents = {row["GAME_ID"]: row for row in second}
    return [
        {"player": row, "opponent": other}
        for row in first
        if (other := opponents.get(row["GAME_ID"]))
        and other["TEAM_ID"] != row["TEAM_ID"]
    ]


@mcp.tool()
def nba_team_game_logs_by_name(
    team_name: str,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
) -> list[Row]:
    """Get a team's season schedule of played games and results by name or abbreviation."""
    rows = _fetch(
        stats.TeamGameLogs,
        team_id_nullable=str(_team_id(team_name)),
        season_nullable=season,
        season_type_nullable=season_type,
    )["TeamGameLogs"]
    columns = ("TEAM_ID", "GAME_ID", "GAME_DATE", "MATCHUP", "WL")
    return [{key: row[key] for key in columns} for row in rows]


@mcp.tool()
def nba_fetch_game_results(
    team_id: NBAId,
    dates: Annotated[list[date], Field(min_length=1)],
    season_type: SeasonType = "Regular Season",
) -> list[Row]:
    """Get team game stats from the earliest to latest date inclusive (YYYY-MM-DD)."""
    return _games("T", team_id, season_type, dates=dates)


@mcp.tool()
def nba_team_head_to_head(
    team_name: str,
    opponent_name: str,
    season: NBASeason = Season.default,
    season_type: SeasonType = "Regular Season",
) -> list[Row]:
    """Get head-to-head games from the first team's perspective, including WL and margin."""
    team, opponent = _team_id(team_name), _team_id(opponent_name)
    if team == opponent:
        raise ToolError("Choose two different teams.")
    return _games(
        "T",
        team,
        season_type,
        vs_team_id_nullable=str(opponent),
        season_nullable=season,
    )


@mcp.tool()
def nba_team_standings(
    season: NBASeason = Season.default, season_type: SeasonType = "Regular Season"
) -> list[Row]:
    """Get win-loss records, conference playoff seeds, league and division ranks."""
    return _fetch(stats.LeagueStandingsV3, season=season, season_type=season_type)[
        "Standings"
    ]


@mcp.tool()
def nba_team_stats_by_name(
    team_name: str,
    season_type: SeasonType = "Regular Season",
    per_mode: PerMode = "PerGame",
) -> list[Row]:
    """Get year-by-year team statistics by unambiguous name or abbreviation."""
    return _fetch(
        stats.TeamYearByYearStats,
        team_id=_team_id(team_name),
        per_mode_simple=per_mode,
        season_type_all_star=season_type,
    )["TeamStats"]


@mcp.tool()
def nba_all_teams_stats(
    years: Annotated[list[Year], Field(min_length=1)] | None = None,
    season_type: SeasonType = "Regular Season",
) -> list[Row]:
    """Get standings across multiple season start years (YYYY), defaulting to this season."""
    rows = []
    for year in years or [Season.default[:4]]:
        standings = nba_team_standings(_season_for_year(year), season_type)
        rows.extend({**row, "Season": year} for row in standings)
    return rows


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
) -> list[Row]:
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
    columns = ("PLAYER_ID", "PLAYER_NAME", "TEAM_ABBREVIATION", "GP", stat, rank)
    return [{key: row[key] for key in columns} for row in eligible[:limit]]


if __name__ == "__main__":
    mcp.run(transport="stdio")
