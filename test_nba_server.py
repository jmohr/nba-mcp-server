"""Offline regression tests. Exercise the installed NBA parsers and MCP SDK."""

import json
import sys
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from nba_api.stats.library.http import NBAStatsHTTP, NBAStatsResponse
from requests.exceptions import Timeout

import nba_server as nba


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
                "date_range": ["2024-12-25", "2024-12-24"],
            },
        )
        self.assertEqual(self.params["PlayerOrTeam"], "P")
        self.assertEqual(self.params["PlayerID"], "2544")
        self.assertEqual(self.params["DateFrom"], "2024-12-24")
        self.assertEqual(self.params["DateTo"], "2024-12-25")
        self.assertEqual(
            result.structured_content["result"], [game(25, PTS=31), game(24, PTS=17)]
        )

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
        self.assertEqual(nba.nba_fetch_game_results("1610612747", [day])[0]["PTS"], 115)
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
            [row["score"] for row in result.structured_content["LineScore"]], [126, 124]
        )

    def test_recent_averages_use_last_appearances_and_weight_shots(self):
        rows = [game(1, PTS=100, FGM=40, FGA=40, FTA=1, FTM=1)]
        rows.extend(game(i, PTS=2, FGM=1, FGA=1, FTA=0, FTM=0) for i in range(2, 6))
        rows.append(game(10, PTS=4, FGM=2, FGA=6, FTA=0, FTM=0))
        self.request.return_value = table("LeagueGameFinderResults", rows)
        result = nba.nba_player_recent_averages(2544, season="2024-25")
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
            self.assertEqual(result, [{"OFF_RATING": 112.7}])
            self.assertEqual(
                dashboard.call_args.kwargs["measure_type_detailed"], "Advanced"
            )
            self.assertEqual(dashboard.call_args.kwargs["season"], "2024-25")

    def test_shooting_splits_include_area_and_distance(self):
        with patch.object(
            nba.stats, "PlayerDashboardByShootingSplits", autospec=True
        ) as dashboard:
            splits = {"ShotAreaPlayerDashboard": [], "Shot5FTPlayerDashboard": []}
            dashboard.return_value.get_normalized_dict.return_value = splits
            self.assertEqual(
                nba.nba_player_shooting_splits(2544, "2024-25", "Playoffs"), splits
            )
            self.assertEqual(
                dashboard.call_args.kwargs["season_type_playoffs"], "Playoffs"
            )

    def test_short_or_empty_sample(self):
        for rows in ([], [game(1, PTS=25)]):
            with self.subTest(rows=rows):
                self.request.return_value = table("LeagueGameFinderResults", rows)
                result = nba.nba_player_recent_averages(2544, last_n=20)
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
        pairs = nba.nba_player_head_to_head(2544, "201939")
        self.assertEqual(
            pairs, [{"player": game(2), "opponent": game(2, 201939, 1610612744)}]
        )

    def test_team_matchups_resolve_abbreviations_and_opponent(self):
        self.request.return_value = table("LeagueGameFinderResults", [])
        self.assertEqual(nba.nba_team_head_to_head("LAL", "Warriors"), [])
        self.assertEqual(self.params["TeamID"], "1610612747")
        self.assertEqual(self.params["VsTeamID"], "1610612744")

    def test_standings_convert_season_start_years(self):
        self.request.return_value = table("Standings", [{"TeamID": 1}])
        rows = nba.nba_all_teams_stats(["1999", "2025"])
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
        self.assertEqual(leaders, [rows[2]])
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


class SearchAndProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_literal_accent_insensitive_and_active_search(self):
        self.assertEqual(nba.nba_search_players("Jokic")[0]["id"], 203999)
        self.assertEqual(nba.nba_search_players(".*"), [])
        self.assertTrue(nba.nba_search_players("Michael Jordan"))
        self.assertEqual(nba.nba_search_players("Michael Jordan", active_only=True), [])

    async def test_stdio_discovery_and_call(self):
        server = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).with_name("nba_server.py"))],
        )
        async with Client(server) as client:
            tools = (await client.list_tools()).tools
            names = {tool.name for tool in tools}
            self.assertTrue(
                {"nba_search_players", "nba_player_game_logs", "nba_live_scoreboard"}
                <= names
            )
            result = await client.call_tool(
                "nba_search_players", {"name": "LeBron James"}
            )
            self.assertFalse(result.is_error)
            self.assertEqual(result.structured_content["result"][0]["id"], 2544)
