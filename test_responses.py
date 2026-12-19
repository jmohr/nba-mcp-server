"""Offline contract tests for MCP tool serialization and page boundaries."""

import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mcp import Client, StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

import nba_server as nba
from config import ResponseSettings
from responses import page, single


def combined_size(result):
    # Recreate Cherry Studio's concatenation independently of the formatter.
    parts = [item.text for item in result.content]
    if result.structured_content is not None:
        parts.append(
            json.dumps(
                result.structured_content, separators=(",", ":"), ensure_ascii=False
            )
        )
    return len("\n".join(parts).encode("utf-16-le")) // 2


class ResponseTests(unittest.TestCase):
    def test_configuration_errors_are_not_silently_ignored(self):
        for variable, value in [
            ("DEFAULT_DETAIL", "summary"),
            ("RESPONSE_FORMAT", "invalid"),
            ("MAX_RESPONSE_CHARS", "0"),
            ("DEFAULT_PAGE_SIZE", "-2"),
        ]:
            with (
                self.subTest(variable=variable),
                patch.dict(os.environ, {"NBA_MCP_" + variable: value}),
                self.assertRaises(ValidationError),
            ):
                ResponseSettings.from_env()

    def test_pages_fit_both_formats_without_losing_records(self):
        rows = [
            {"id": i, "name": 'Jokić "quoted" 🏀' * (i % 3 + 1), "nested": {"n": i}}
            for i in range(51)
        ]
        for fmt in ("text", "structured"):
            config = ResponseSettings(response_format=fmt, max_response_chars=710)
            with self.subTest(fmt=fmt), patch("responses.settings", config):
                received = []
                offset = 0
                while True:
                    result = page(rows, "full", 20, offset)
                    self.assertEqual(len(result.content), 1)
                    self.assertLessEqual(combined_size(result), 710)
                    data = json.loads(result.content[0].text)
                    self.assertEqual(
                        result.structured_content, data if fmt == "structured" else None
                    )
                    self.assertEqual(data["total"], len(rows))
                    self.assertEqual(data["offset"], len(received))
                    self.assertEqual(data["returned"], len(data["rows"]))
                    self.assertGreater(data["returned"], 0)
                    self.assertLess(data["returned"], 20)
                    received.extend(data["rows"])
                    if not data["has_more"]:
                        self.assertIsNone(data["next_offset"])
                        break
                    offset = data["next_offset"]
                    self.assertEqual(offset, len(received))
                self.assertEqual(received, rows)

    def test_exact_budget_and_oversized_record(self):
        rows = [{"description": "🏀" * 100}]
        for fmt in ("text", "structured"):
            config = ResponseSettings(response_format=fmt)
            with patch("responses.settings", config):
                size = combined_size(page(rows, "full", 1, 0))
            with patch(
                "responses.settings",
                ResponseSettings(response_format=fmt, max_response_chars=size),
            ):
                self.assertEqual(combined_size(page(rows, "full", 1, 0)), size)
            with patch(
                "responses.settings",
                ResponseSettings(response_format=fmt, max_response_chars=size - 1),
            ):
                with self.assertRaisesRegex(ToolError, "complete record"):
                    page(rows, "full", 1, 0)
                with self.assertRaisesRegex(ToolError, "NBA_MCP_MAX_RESPONSE_CHARS"):
                    single({"data": "a" * 1000})

    def test_missing_columns_are_aligned_across_pages(self):
        rows = [{"name": "a"}, {"name": "b", "score": 0, "unknown": 9}]
        for offset, expected in [(0, ["a", None]), (1, ["b", 0])]:
            result = page(
                rows, "standard", 1, offset, compact="name", extra="score name"
            )
            data = json.loads(result.content[0].text)
            self.assertEqual(data["columns"], ["name", "score"])
            self.assertEqual(data["rows"], [expected])

    def test_empty_results_and_offsets(self):
        empty = json.loads(page([], "compact", 10, 0).content[0].text)
        self.assertEqual(empty["rows"], [])
        self.assertFalse(empty["has_more"])
        self.assertIsNone(empty["next_offset"])
        with self.assertRaises(ToolError):
            page([], "compact", 1, 1)


class MCPResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_compact_bio_skips_season_directory_but_full_retains_it(self):
        info = {
            "CommonPlayerInfo": [{"PERSON_ID": 2544, "POSITION": "Forward"}],
            "AvailableSeasons": [{"SEASON_ID": "22024"}],
        }
        with patch.object(nba, "_fetch", return_value=info):
            compact = await nba.mcp.call_tool(
                "nba_common_player_info", {"player_id": 2544}
            )
            full = await nba.mcp.call_tool(
                "nba_common_player_info", {"player_id": 2544, "detail": "full"}
            )
        self.assertEqual(json.loads(compact.content[0].text)["total"], 1)
        self.assertEqual(
            json.loads(full.content[0].text)["rows"][1],
            {"table": "AvailableSeasons", "SEASON_ID": "22024"},
        )

    async def test_boxscore_players_page_separately_from_team_totals(self):
        player = {
            "personId": 1,
            "name": "Player",
            "statistics": {"points": 20, "steals": 2},
        }
        team = {
            "teamTricode": "DEN",
            "score": 99,
            "players": [player],
            "statistics": {"points": 99},
        }
        game = {"gameId": "0022400408", "homeTeam": team, "awayTeam": {"score": 90}}
        with patch.object(nba, "_fetch", return_value={"game": game}):
            args = {"game_id": game["gameId"]}
            compact = await nba.mcp.call_tool("nba_live_boxscore", args)
            data = json.loads(compact.content[0].text)
            self.assertEqual(data["homeScore"], 99)
            self.assertEqual(data["rows"], [["DEN", 1, "Player", 20]])
            full = await nba.mcp.call_tool(
                "nba_live_boxscore", dict(args, detail="full", offset=2, limit=2)
            )
            data = json.loads(full.content[0].text)
            self.assertEqual(data["rows"][0]["team"]["statistics"], {"points": 99})
            self.assertNotIn("players", data["rows"][0]["team"])
            self.assertEqual(data["rows"][1]["player"], player)

    async def test_standings_levels_and_pagination(self):
        rows = [
            {"TeamName": f"Team {i}", "WINS": i, "LeagueRank": 30 - i, "Other": i}
            for i in range(30)
        ]
        with patch.object(nba, "_standings", return_value=rows):
            for detail in ("compact", "standard", "full"):
                result = await nba.mcp.call_tool(
                    "nba_team_standings", {"detail": detail, "limit": 7, "offset": 7}
                )
                self.assertFalse(result.is_error)
                self.assertEqual(len(result.content), 1)
                self.assertIsNone(result.structured_content)
                text = result.content[0].text
                self.assertNotIn("\n", text)
                data = json.loads(text)
                self.assertEqual(data["next_offset"], 14)
                self.assertEqual(data["total"], 30)
                if detail == "full":
                    self.assertEqual(data["rows"], rows[7:14])
                else:
                    self.assertEqual(
                        data["rows"][0],
                        ["Team 7", 7] if detail == "compact" else ["Team 7", 7, 23],
                    )
            multi = await nba.mcp.call_tool(
                "nba_all_teams_stats",
                {"years": ["2023", "2024"], "limit": 2, "offset": 29},
            )
            data = json.loads(multi.content[0].text)
            self.assertEqual(data["total"], 60)
            self.assertEqual([r[0] for r in data["rows"]], ["2023", "2024"])

    async def test_invalid_controls_fail_before_fetch(self):
        with patch.object(nba, "_fetch") as fetch:
            for args in [{"limit": 0}, {"offset": -1}, {"detail": "verbose"}]:
                with self.assertRaises(ToolError):
                    await nba.mcp.call_tool("nba_team_standings", args)
            fetch.assert_not_called()

    async def test_roster_metadata_and_no_implicit_truncation(self):
        players = [
            {
                "id": i,
                "full_name": f"Name {i:03}",
                "first_name": "Name",
                "last_name": f"{i:03}",
                "team_abbreviation": "DEN",
                "roster_as_of": "2026-12-18T00:00:00Z",
                "roster_source": "cache",
            }
            for i in reversed(range(526))
        ]
        with patch.object(nba.rosters, "lookup", return_value=players):
            result = await nba.mcp.call_tool("nba_list_active_players", {})
            text = result.content[0].text
            self.assertEqual(text.count("roster_as_of"), 1)
            data = json.loads(text)
            self.assertEqual(data["total"], 526)
            self.assertEqual(data["returned"], 100)
            self.assertEqual(data["next_offset"], 100)
            self.assertTrue(data["has_more"])
            self.assertEqual(data["rows"][0], [0, "Name 000", "DEN"])
            self.assertEqual(data["rows"][-1][0], 99)
            page_two = await nba.mcp.call_tool(
                "nba_list_active_players",
                {"offset": data["next_offset"], "detail": "standard", "limit": 3},
            )
            rows = json.loads(page_two.content[0].text)["rows"]
            self.assertEqual([row[0] for row in rows], [100, 101, 102])
            self.assertIn("roster_as_of", players[0])

    async def test_live_plays_are_whole_records_and_full_detail_pages(self):
        actions = [
            {"actionNumber": i, "description": "x" * 100, "extra": [i]}
            for i in range(534)
        ]
        with patch.object(nba, "_fetch", return_value={"game": {"actions": actions}}):
            result = await nba.mcp.call_tool(
                "nba_live_play_by_play", {"game_id": "0022400408"}
            )
            data = json.loads(result.content[0].text)
            self.assertEqual(data["returned"], 20)
            self.assertEqual(data["total"], 534)
            self.assertEqual(data["rows"][0], [533, "x" * 100])
            full = await nba.mcp.call_tool(
                "nba_live_play_by_play",
                {"game_id": "0022400408", "detail": "full", "limit": 500},
            )
            self.assertLessEqual(combined_size(full), 12000)
            data = json.loads(full.content[0].text)
            self.assertEqual(data["rows"], actions[::-1][: data["next_offset"]])

    async def test_structured_mode_and_env_defaults_over_stdio(self):
        with TemporaryDirectory() as tmp:
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).with_name("nba_server.py"))],
                env={
                    "NBA_MCP_ROSTER_OFFLINE": "1",
                    "NBA_MCP_CACHE_DIR": tmp,
                    "NBA_MCP_RESPONSE_FORMAT": "structured",
                    "NBA_MCP_DEFAULT_DETAIL": "full",
                    "NBA_MCP_DEFAULT_PAGE_SIZE": "7",
                    "NBA_MCP_MAX_RESPONSE_CHARS": "900",
                },
            )
            async with Client(params) as client:
                tools = {t.name: t for t in (await client.list_tools()).tools}
                props = tools["nba_list_active_players"].input_schema["properties"]
                self.assertEqual(props["detail"]["default"], "full")
                self.assertEqual(props["limit"]["default"], 7)
                result = await client.call_tool("nba_list_active_players", {})
                self.assertFalse(result.is_error)
                self.assertLessEqual(combined_size(result), 900)
                self.assertEqual(
                    result.structured_content, json.loads(result.content[0].text)
                )
                self.assertEqual(result.structured_content["detail"], "full")
                self.assertLess(result.structured_content["returned"], 7)
                override = await client.call_tool(
                    "nba_list_active_players", {"detail": "compact"}
                )
                self.assertEqual(override.structured_content["detail"], "compact")
                self.assertIn("columns", override.structured_content)
