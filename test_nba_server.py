"""Offline regression tests. Exercise the installed NBA parsers and MCP SDK."""

import json
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from nba_api.stats.library.http import NBAStatsHTTP, NBAStatsResponse
from requests.exceptions import Timeout

import nba_server as nba
from roster import RosterCache


def payload(result):
    return json.loads(result.content[0].text)


def records(result):
    data = payload(result)
    if "columns" not in data:
        return data["rows"]
    return [dict(zip(data["columns"], row, strict=True)) for row in data["rows"]]


def response(payload):
    return NBAStatsResponse(json.dumps(payload), 200, "https://stats.nba.com")


def table(name, rows):
    headers = list(rows[0]) if rows else []
    return response(
        {
            "resultSets": [
                {
                    "name": name,
                    "headers": headers,
                    "rowSet": [[row[key] for key in headers] for row in rows],
                }
            ]
        }
    )


def game(day, player=2544, team=1610612747, **stats):
    return {
        "GAME_ID": f"{day:010d}",
        "GAME_DATE": f"2024-12-{day:02d}",
        "PLAYER_ID": player,
        "TEAM_ID": team,
        **stats,
    }


class StatsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Mock the HTTP boundary, not the endpoint constructors or normalizers.
        self.request = self.enterContext(patch.object(NBAStatsHTTP, "send_api_request"))

    @property
    def params(self):
        return self.request.call_args.kwargs["parameters"]

    async def test_player_logs_use_player_mode_and_inclusive_dates(self):
        self.request.return_value = table(
            "LeagueGameFinderResults",
            [
                game(24, PTS=17),
                game(25, PTS=31),
                game(26, PTS=12),
            ],
        )
        result = await nba.mcp.call_tool(
            "nba_player_game_logs",
            {
                "player_id": 2544,
                "detail": "full",
                "date_range": ["2024-12-25", "2024-12-24"],
            },
        )
        self.assertEqual(self.params["PlayerOrTeam"], "P")
        self.assertEqual(self.params["PlayerID"], "2544")
        self.assertEqual(self.params["DateFrom"], "2024-12-24")
        self.assertEqual(self.params["DateTo"], "2024-12-25")
        self.assertEqual(records(result), [game(25, PTS=31), game(24, PTS=17)])

    def test_team_total_cannot_be_returned_as_a_player_line(self):
        self.request.return_value = table(
            "LeagueGameFinderResults",
            [
                {"GAME_DATE": "2024-12-25", "TEAM_ID": 1610612747, "PTS": 115},
            ],
        )
        day = date(2024, 12, 25)
        with self.assertRaisesRegex(ToolError, "PLAYER_ID"):
            nba.nba_player_game_logs("2544", [day, day])
        self.assertEqual(
            records(nba.nba_fetch_game_results("1610612747", [day]))[0]["PTS"], 115
        )
        self.assertEqual(self.params["PlayerOrTeam"], "T")
        self.assertEqual(self.params["TeamID"], "1610612747")

    async def test_scoreboard_v3_line_scores(self):
        self.request.return_value = response(
            {
                "scoreboard": {
                    "gameDate": "2025-12-25",
                    "games": [
                        {
                            "gameId": "0022500009",
                            "homeTeam": {"score": 126},
                            "awayTeam": {"score": 124},
                        }
                    ],
                }
            }
        )
        result = await nba.mcp.call_tool(
            "nba_list_todays_games", {"game_date": "2025-12-25"}
        )
        self.assertEqual(self.request.call_args.kwargs["endpoint"], "scoreboardv3")
        self.assertEqual(self.params, {"GameDate": "2025-12-25", "LeagueID": "00"})
        self.assertEqual(
            [row["score"] for row in records(result) if row["table"] == "LineScore"],
            [126, 124],
        )

    def test_recent_averages_use_last_appearances_and_weight_shots(self):
        rows = [game(1, PTS=100, FGM=40, FGA=40, FTA=1, FTM=1)]
        rows.extend(game(i, PTS=2, FGM=1, FGA=1, FTA=0, FTM=0) for i in range(2, 6))
        rows.append(game(10, PTS=4, FGM=2, FGA=6, FTA=0, FTM=0))
        self.request.return_value = table("LeagueGameFinderResults", rows)
        result = payload(nba.nba_player_recent_averages(2544, season="2024-25"))
        self.assertEqual(self.params["Season"], "2024-25")
        self.assertEqual(result["GP"], 5)
        self.assertEqual(result["PTS"], 2.4)
        self.assertEqual(result["FG_PCT"], 0.6)
        self.assertIsNone(result["FT_PCT"])
        self.assertIsNone(result["BLK"])

    def test_advanced_stats_select_overall_season_line(self):
        with patch.object(
            nba.stats, "PlayerDashboardByGeneralSplits", autospec=True
        ) as dashboard:
            dashboard.return_value.get_normalized_dict.return_value = {
                "LocationPlayerDashboard": [{"OFF_RATING": 108.1}],
                "OverallPlayerDashboard": [{"OFF_RATING": 112.7}],
            }
            result = nba.nba_player_season_stats(
                2544, "2024-25", measure_type="Advanced"
            )
            self.assertEqual(records(result), [{"OFF_RATING": 112.7}])
            self.assertEqual(
                dashboard.call_args.kwargs["measure_type_detailed"], "Advanced"
            )
            self.assertEqual(dashboard.call_args.kwargs["season"], "2024-25")

    def test_shooting_splits_include_area_and_distance(self):
        with patch.object(
            nba.stats, "PlayerDashboardByShootingSplits", autospec=True
        ) as dashboard:
            splits = {
                "ShotAreaPlayerDashboard": [{"FGM": 2}],
                "Shot5FTPlayerDashboard": [{"FGM": 5}],
            }
            dashboard.return_value.get_normalized_dict.return_value = splits
            self.assertEqual(
                records(nba.nba_player_shooting_splits(2544, "2024-25", "Playoffs")),
                [
                    {"table": "ShotAreaPlayerDashboard", "FGM": 2},
                    {"table": "Shot5FTPlayerDashboard", "FGM": 5},
                ],
            )
            self.assertEqual(
                dashboard.call_args.kwargs["season_type_playoffs"], "Playoffs"
            )

    def test_short_or_empty_sample(self):
        for rows in ([], [game(1, PTS=25)]):
            with self.subTest(rows=rows):
                self.request.return_value = table("LeagueGameFinderResults", rows)
                result = payload(nba.nba_player_recent_averages(2544, last_n=20))
                self.assertEqual(result["GP"], len(rows))
                self.assertEqual(result.get("PTS"), 25 if rows else None)

    def test_head_to_head_matches_game_ids_and_excludes_teammates(self):
        self.request.side_effect = [
            table("LeagueGameFinderResults", [game(1), game(2), game(3)]),
            table(
                "LeagueGameFinderResults",
                [game(2, 201939, 1610612744), game(3, 201939)],
            ),
        ]
        pairs = records(nba.nba_player_head_to_head(2544, "201939", detail="full"))
        self.assertEqual(
            pairs, [{"player": game(2), "opponent": game(2, 201939, 1610612744)}]
        )

    def test_team_matchups_resolve_abbreviations_and_opponent(self):
        self.request.return_value = table("LeagueGameFinderResults", [])
        self.assertEqual(records(nba.nba_team_head_to_head("LAL", "Warriors")), [])
        self.assertEqual(self.params["TeamID"], "1610612747")
        self.assertEqual(self.params["VsTeamID"], "1610612744")

    def test_standings_convert_season_start_years(self):
        self.request.return_value = table("Standings", [{"TeamID": 1}])
        rows = records(nba.nba_all_teams_stats(["1999", "2025"]))
        seasons = [
            call.kwargs["parameters"]["Season"] for call in self.request.call_args_list
        ]
        self.assertEqual(seasons, ["1999-00", "2025-26"])
        self.assertEqual([row["Season"] for row in rows], ["1999", "2025"])

    def test_league_leaders_use_dashboard_rank_and_filter_games(self):
        rows = [
            {
                "PLAYER_ID": i,
                "PLAYER_NAME": str(i),
                "TEAM_ABBREVIATION": "LAL",
                "GP": games,
                "AST": 10 - i,
                "AST_RANK": i,
            }
            for i, games in [(3, 60), (1, 1), (2, 70)]
        ]
        self.request.return_value = table("LeagueDashPlayerStats", rows)
        leaders = nba.nba_league_leaders("AST", limit=1, min_games=10)
        self.assertEqual(records(leaders), [rows[2]])
        self.assertEqual(
            self.request.call_args.kwargs["endpoint"], "leaguedashplayerstats"
        )

    def test_timeout_is_a_tool_error(self):
        self.request.side_effect = Timeout()
        with self.assertRaisesRegex(ToolError, "timed out"):
            nba.nba_team_standings()
        self.assertEqual(self.request.call_args.kwargs["timeout"], 30)

    async def test_invalid_inputs_are_rejected_before_fetch(self):
        for name, args in [
            ("nba_team_standings", {"season": "2025-27"}),
            ("nba_player_game_logs", {"player_id": 2544, "date_range": ["2024-01-01"]}),
            ("nba_list_todays_games", {"game_date": "2025-02-29"}),
            ("nba_fetch_game_results", {"team_id": "123", "dates": []}),
            ("nba_player_recent_averages", {"player_id": 2544, "last_n": 0}),
            ("nba_team_stats_by_name", {"team_name": "New"}),
            ("nba_search_players", {"name": "  "}),
        ]:
            with self.subTest(name=name), self.assertRaises(ToolError):
                await nba.mcp.call_tool(name, args)
        self.request.assert_not_called()


class RosterTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.cache = RosterCache(self.directory)
        self.enterContext(patch.object(nba, "rosters", self.cache))
        self.clock = self.enterContext(patch("roster._now"))
        self.clock.return_value = datetime(2026, 12, 18, tzinfo=UTC)
        self.request = self.enterContext(patch.object(NBAStatsHTTP, "send_api_request"))
        self.rookie = {
            "PERSON_ID": 9999999,
            "DISPLAY_FIRST_LAST": "Test Róokie",
            "DISPLAY_LAST_COMMA_FIRST": "Róokie, Test",
            "ROSTERSTATUS": "1",
            "TEAM_ID": 1610612747,
            "TEAM_ABBREVIATION": "LAL",
        }
        self.waived = {
            "PERSON_ID": 2544,
            "DISPLAY_FIRST_LAST": "LeBron James",
            "DISPLAY_LAST_COMMA_FIRST": "James, LeBron",
            "ROSTERSTATUS": "0",
            "TEAM_ID": 0,
            "TEAM_ABBREVIATION": "",
        }
        self.request.return_value = table(
            "CommonAllPlayers", [self.rookie, self.waived]
        )

    def test_active_players_normalize_names_and_break_ties_by_id(self):
        names = [
            (7, "Ivica", "Zubac"),
            (4, "Zoe", "Alvarez"),
            (6, "Álex", "Álvarez"),
            (5, "Álex", "Álvarez"),
            (3, "Sergio", "de Larrea"),
            (2, "Tristan", "da Silva"),
            (1, "Ryan", "Conwell"),
        ]
        players = [
            {
                **self.rookie,
                "PERSON_ID": player_id,
                "DISPLAY_FIRST_LAST": f"{first} {last}",
                "DISPLAY_LAST_COMMA_FIRST": f"{last}, {first}",
            }
            for player_id, first, last in names
        ]
        self.request.return_value = table("CommonAllPlayers", players)
        first = nba.nba_list_active_players("LAL", limit=1)
        rest = nba.nba_list_active_players(
            "LAL", offset=payload(first)["next_offset"], detail="standard"
        )
        rows = records(first) + records(rest)
        self.assertEqual([r["id"] for r in rows], [5, 6, 4, 1, 2, 3, 7])
        self.assertEqual(rows[0]["full_name"], "Álex Álvarez")

    def test_current_status_overrides_bundled_roster_and_preserves_history(self):
        page = nba.nba_search_players(
            "test rookie", active_only=True, detail="standard"
        )
        result = records(page)
        self.assertEqual([r["id"] for r in result], [9999999])
        self.assertEqual(result[0]["last_name"], "Róokie")
        self.assertEqual(payload(page)["roster_source"], "nba.com")
        self.assertEqual(
            records(nba.nba_list_active_players("Lakers"))[0]["team_abbreviation"],
            "LAL",
        )
        self.assertEqual(
            records(nba.nba_search_players("LeBron James", active_only=True)), []
        )
        self.assertEqual(records(nba.nba_search_players("Jokic", active_only=True)), [])
        james = records(nba.nba_search_players("LeBron James"))
        self.assertEqual(len(james), 1)
        self.assertFalse(james[0]["is_active"])
        self.assertTrue(records(nba.nba_search_players("Michael Jordan")))
        self.request.assert_called_once()
        params = self.request.call_args.kwargs["parameters"]
        self.assertEqual(params["IsOnlyCurrentSeason"], 1)
        self.assertEqual(params["Season"], nba.Season.default)

    def test_six_hour_cache_survives_restart_and_refreshes_on_demand(self):
        nba.nba_list_active_players()
        self.clock.return_value += timedelta(hours=5, minutes=59)
        restarted = RosterCache(self.directory)
        self.assertEqual(restarted.lookup()[0]["roster_source"], "cache")
        self.request.assert_called_once()
        self.clock.return_value += timedelta(minutes=1)
        self.assertEqual(restarted.lookup()[0]["roster_source"], "nba.com")
        self.assertEqual(self.request.call_count, 2)

    def test_force_refresh_updates_team_before_expiry(self):
        nba.nba_list_active_players()
        traded = dict(self.rookie, TEAM_ID=1610612744, TEAM_ABBREVIATION="GSW")
        self.request.return_value = table("CommonAllPlayers", [traded])
        status = payload(nba.nba_refresh_roster())
        self.assertTrue(status["refreshed"])
        self.assertTrue(status["persisted"])
        self.assertEqual(status["active_count"], 1)
        self.assertEqual(records(nba.nba_list_active_players("LAL")), [])
        self.assertEqual(
            records(nba.nba_list_active_players("GSW"))[0]["id"], traded["PERSON_ID"]
        )
        self.assertEqual(self.request.call_count, 2)

    def test_stale_snapshot_not_replaced_on_timeout_or_bad_response(self):
        nba.nba_list_active_players()
        original = self.cache.path.read_bytes()
        self.clock.return_value += timedelta(days=1)
        self.request.side_effect = Timeout()
        with self.assertLogs("roster", level="WARNING"):
            rows = nba.nba_list_active_players()
        self.assertEqual(payload(rows)["roster_source"], "stale_cache")
        self.assertEqual(records(rows)[0]["id"], 9999999)
        nba.nba_list_active_players()
        self.assertEqual(self.request.call_count, 2)
        self.request.side_effect = None
        for bad in ([], [self.waived], [self.rookie, self.rookie], [{"PERSON_ID": 1}]):
            self.request.return_value = table("CommonAllPlayers", bad)
            with self.subTest(bad=bad), self.assertLogs("roster", level="WARNING"):
                result = payload(nba.nba_refresh_roster())
                self.assertFalse(result["refreshed"])
                self.assertEqual(result["source"], "stale_cache")
                self.assertEqual(self.cache.path.read_bytes(), original)
        self.request.return_value = table("CommonAllPlayers", [self.rookie])
        self.assertTrue(payload(nba.nba_refresh_roster())["refreshed"])

    def test_corrupt_file_and_timeout_fall_back_then_retry(self):
        self.cache.path.write_text("{")
        self.request.side_effect = Timeout()
        with self.assertLogs("roster", level="WARNING"):
            result = nba.nba_search_players("Jokic")
        self.assertEqual(payload(result)["roster_source"], "bundled")
        self.assertEqual(records(result)[0]["id"], 203999)
        with self.assertRaises(ToolError):
            nba.nba_list_active_players("LAL")
        self.request.assert_called_once()
        self.request.side_effect = None
        self.clock.return_value += timedelta(minutes=5)
        self.assertEqual(records(nba.nba_list_active_players())[0]["id"], 9999999)

    def test_offline_restart_uses_even_an_expired_snapshot(self):
        nba.nba_refresh_roster()
        self.clock.return_value += timedelta(days=2)
        offline = RosterCache(self.directory, offline=True)
        self.assertEqual(offline.lookup()[0]["id"], 9999999)
        self.assertEqual(offline.refresh()["source"], "stale_cache")
        self.request.assert_called_once()

    def test_read_only_cache_still_serves_from_memory(self):
        with (
            patch.object(self.cache, "_save", side_effect=PermissionError()),
            self.assertLogs("roster"),
        ):
            status = payload(nba.nba_refresh_roster())
        self.assertTrue(status["refreshed"])
        self.assertFalse(status["persisted"])
        self.assertEqual(records(nba.nba_list_active_players())[0]["id"], 9999999)
        self.request.assert_called_once()

    def test_concurrent_first_lookups_share_one_request(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self.cache.lookup, ["test"] * 4))
        self.assertTrue(all(rows[0]["id"] == 9999999 for rows in results))
        self.request.assert_called_once()


class SearchAndProtocolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cache = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.object(nba, "rosters", RosterCache(Path(self.cache), offline=True))
        )

    def test_literal_accent_insensitive_and_active_search(self):
        self.assertEqual(records(nba.nba_search_players("Jokic"))[0]["id"], 203999)
        self.assertEqual(records(nba.nba_search_players(".*")), [])
        self.assertTrue(records(nba.nba_search_players("Michael Jordan")))
        self.assertEqual(
            records(nba.nba_search_players("Michael Jordan", active_only=True)), []
        )

    async def test_stdio_discovery_and_call(self):
        server = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("nba_server.py"))],
            env={"NBA_MCP_CACHE_DIR": self.cache, "NBA_MCP_ROSTER_OFFLINE": "1"},
        )
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            names = {tool.name for tool in tools}
            self.assertTrue(
                {
                    "nba_search_players",
                    "nba_player_game_logs",
                    "nba_live_scoreboard",
                    "nba_refresh_roster",
                }
                <= names
            )
            status = await client.call_tool("nba_refresh_roster", {})
            self.assertFalse(payload(status)["refreshed"])
            self.assertEqual(payload(status)["source"], "bundled")
            result = await client.call_tool(
                "nba_search_players", {"name": "LeBron James"}
            )
            self.assertFalse(result.is_error)
            self.assertEqual(records(result)[0]["id"], 2544)
