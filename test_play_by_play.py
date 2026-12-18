"""Offline live-feed scenarios through the real NBA parser and MCP server."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from mcp.server.mcpserver.exceptions import ToolError
from nba_api.library.http import NBAResponse
from nba_api.live.nba.library.http import NBALiveHTTP
from pydantic import ValidationError
from requests.exceptions import Timeout

import nba_server as nba
from config import ResponseSettings
from play_by_play import FeedCache

GAME = "0022400408"
OTHER = "0022400409"


def play(number, **fields):
    return {
        "actionNumber": number,
        "period": 1,
        "description": f"Event {number}",
        **fields,
    }


def numbers(page):
    if page["detail"] == "full":
        return [a["actionNumber"] for a in page["rows"]]
    return [row[page["columns"].index("actionNumber")] for row in page["rows"]]


class PlayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(nba, "play_feeds", FeedCache(5)))
        self.clock = self.enterContext(
            patch("play_by_play.monotonic", return_value=100)
        )
        self.request = self.enterContext(patch.object(NBALiveHTTP, "send_api_request"))
        self.actions = [play(2), play(8), play(5)]
        self.update()

    def update(self, game_id=GAME):
        self.clock.return_value += 5
        data = {"game": {"gameId": game_id, "actions": self.actions}}
        self.request.return_value = NBAResponse(
            json.dumps(data), 200, "https://cdn.nba.com"
        )

    async def call(self, game_id=GAME, **args):
        result = await nba.mcp.call_tool(
            "nba_live_play_by_play", {"game_id": game_id, **args}
        )
        self.assertFalse(result.is_error)
        self.assertEqual(len(result.content), 1)
        return json.loads(result.content[0].text)

    async def test_snapshot_then_idle_then_incremental_in_feed_order(self):
        first = await self.call(limit=2)
        self.assertEqual(numbers(first), [5, 8])
        self.assertEqual(first["next_offset"], 2)
        older = await self.call(offset=first["next_offset"])
        self.assertEqual(numbers(older), [2])
        cursor = first["next_cursor"]
        self.assertEqual(older["next_cursor"], cursor)
        idle = await self.call(cursor=cursor)
        self.assertEqual(idle["new_events"], 0)
        self.assertEqual(idle["next_cursor"], cursor)
        self.assertFalse(idle["has_more"])
        self.request.assert_called_once()

        self.actions.extend([play(17), play(12), play(29)])
        self.update()
        delta = await self.call(cursor=cursor, limit=2)
        self.assertEqual(numbers(delta), [17, 12])
        self.assertEqual(delta["last_action_number"], 12)
        self.assertEqual(delta["new_events"], 2)
        self.assertTrue(delta["has_more"])
        self.assertIsNone(delta["next_offset"])

        # More plays arrive before the client has drained the previous batch.
        self.actions.append(play(30))
        self.update()
        tail = await self.call(cursor=delta["next_cursor"], detail="full")
        self.assertEqual(numbers(tail), [29, 30])
        self.assertFalse(tail["has_more"])
        self.assertEqual((await self.call(cursor=tail["next_cursor"]))["rows"], [])

    async def test_since_action_is_exclusive_not_a_numeric_comparison(self):
        self.assertEqual(numbers(await self.call(since_action_number=8)), [5])
        self.assertEqual(numbers(await self.call(since_action_number=0)), [2, 8, 5])
        with self.assertRaisesRegex(ToolError, "missing or ambiguous"):
            await self.call(since_action_number=4)
        self.actions.append(play(8))
        self.update()
        with self.assertRaisesRegex(ToolError, "ambiguous"):
            await self.call(since_action_number=8)

    async def test_overtime_filters_and_skipped_events(self):
        filters = {"period": 5, "team_id": "123", "player_id": 22, "scoring_only": True}
        initial = await self.call(**filters)
        self.assertEqual(initial["rows"], [])
        self.actions.extend(
            [
                play(20, period=4, teamId=123, personId=22, shotResult="Made"),
                play(21, period=5, teamId=123, personId=22, shotResult="Missed"),
                play(22, period=5, teamId=999, personId=22, shotResult="Made"),
                play(23, period=5, teamId=123, personId=77, shotResult="Made"),
            ]
        )
        self.update()
        skipped = await self.call(cursor=initial["next_cursor"], **filters)
        self.assertEqual(skipped["new_events"], 0)
        self.assertNotEqual(skipped["next_cursor"], initial["next_cursor"])
        self.actions.extend(
            [
                play(
                    24,
                    period=5,
                    teamId=123,
                    personId=77,
                    personIdsFilter=[77, 22],
                    shotResult="Made",
                ),
                play(25, period=5, teamId=123, personId=22, shotResult="Made"),
                play(
                    26, period=5, clock="PT00M00.00S", scoreHome="113", scoreAway="115"
                ),
            ]
        )
        self.update()
        delta = await self.call(cursor=skipped["next_cursor"], **filters)
        self.assertEqual(numbers(delta), [24, 25])
        self.assertEqual(delta["latest"]["scoreAway"], "115")
        self.assertEqual(delta["last_action_number"], 26)
        self.assertEqual(
            (await self.call(cursor=delta["next_cursor"], **filters))["rows"], []
        )

    async def test_invalid_requests_do_not_fetch(self):
        cursor = (await self.call())["next_cursor"]
        self.request.reset_mock()
        for args in [
            {"cursor": "malformed"},
            {"cursor": cursor, "game_id": OTHER},
            {"cursor": cursor, "period": 4},
            {"cursor": cursor, "scoring_only": True},
            {"cursor": cursor, "since_action_number": 8},
            {"offset": 1, "cursor": cursor},
            {"offset": 1, "since_action_number": 8},
            {"since_action_number": -1},
            {"period": 0},
            {"player_id": -1},
        ]:
            with self.subTest(args=args), self.assertRaises(ToolError):
                await self.call(**args)
        self.request.assert_not_called()

    async def test_cursor_survives_restart_and_ignores_object_key_order(self):
        cursor = (await self.call())["next_cursor"]
        self.actions = [dict(reversed(list(a.items()))) for a in self.actions] + [
            play(14)
        ]
        self.update()
        with patch.object(nba, "play_feeds", FeedCache(5)):
            self.assertEqual(numbers(await self.call(cursor=cursor)), [14])

    async def test_revision_of_consumed_history_signals_resync(self):
        cursor = (await self.call())["next_cursor"]
        for actions in [
            [play(2, description="edited"), play(8), play(5)],
            [play(2), play(4), play(8), play(5)],
            [play(8), play(2), play(5)],
            [play(2)],
        ]:
            with self.subTest(actions=actions):
                self.actions = actions
                self.update()
                result = await self.call(cursor=cursor)
                self.assertTrue(result["resync_required"])
                self.assertIsNone(result["next_cursor"])

    async def test_character_budget_advances_only_over_delivered_plays(self):
        self.actions = []
        self.update()
        first = await self.call()
        self.assertIsNone(first["last_action_number"])
        self.actions = [play(n, description="x" * 150) for n in range(1, 16)]
        self.update()
        for fmt in ("text", "structured"):
            config = ResponseSettings(response_format=fmt, max_response_chars=1200)
            with self.subTest(fmt=fmt), patch("responses.settings", config):
                cursor = first["next_cursor"]
                seen = []
                for _ in range(len(self.actions)):
                    result = await nba.mcp.call_tool(
                        "nba_live_play_by_play",
                        {"game_id": GAME, "cursor": cursor, "limit": 100},
                    )
                    text = result.content[0].text
                    page = json.loads(text)
                    self.assertLessEqual(
                        len(text) * (2 if fmt == "structured" else 1) + 1, 1200
                    )
                    self.assertGreater(page["returned"], 0)
                    self.assertLess(page["returned"], len(self.actions))
                    seen.extend(numbers(page))
                    self.assertEqual(page["last_action_number"], seen[-1])
                    cursor = page["next_cursor"]
                    if not page["has_more"]:
                        break
                self.assertEqual(seen, list(range(1, 16)))

    async def test_failed_refresh_is_not_cached_or_reported_as_idle(self):
        cursor = (await self.call())["next_cursor"]
        self.clock.return_value += 5
        self.request.side_effect = Timeout()
        with self.assertRaisesRegex(ToolError, "timed out"):
            await self.call(cursor=cursor)
        self.request.side_effect = None
        self.actions.append(play(10))
        self.update()
        self.assertEqual(numbers(await self.call(cursor=cursor)), [10])
        self.assertEqual(self.request.call_count, 3)


class CacheTests(unittest.TestCase):
    def test_ttl_and_isolation(self):
        cache = FeedCache(5)
        load = Mock(return_value={"game": {"actions": []}})
        with patch("play_by_play.monotonic", return_value=1) as clock:
            first = cache.get(GAME, load)
            self.assertIsNot(first, cache.get(OTHER, load))
            clock.return_value = 5.99
            self.assertIs(first, cache.get(GAME, load))
            clock.return_value = 6
            self.assertIsNot(first, cache.get(GAME, load))
            self.assertEqual(load.call_count, 3)

    def test_cache_config_and_disable(self):
        with patch.dict(
            "os.environ", NBA_MCP_LIVE_CACHE_SECONDS="0", NBA_MCP_PBP_DEFAULT_LIMIT="12"
        ):
            settings = ResponseSettings.from_env()
        self.assertEqual(settings.pbp_default_limit, 12)
        cache = FeedCache(settings.live_cache_seconds)
        load = Mock(return_value={"game": {"actions": []}})
        cache.get(GAME, load)
        cache.get(GAME, load)
        self.assertEqual(load.call_count, 2)
        with self.assertRaises(ValidationError):
            ResponseSettings(live_cache_seconds=-1)
        with self.assertRaises(ValidationError):
            ResponseSettings(pbp_default_limit=0)

    def test_invalid_data_is_not_cached(self):
        cache = FeedCache(5)
        for data in (
            {},
            {"game": {"gameId": OTHER, "actions": []}},
            {"game": {"actions": [{}]}},
        ):
            with self.subTest(data=data), self.assertRaises(ToolError):
                cache.get(GAME, Mock(return_value=data))
        self.assertEqual(cache.get(GAME, lambda: {"game": {"actions": []}}).actions, ())

    def test_concurrent_reads_share_the_same_fetch(self):
        cache = FeedCache(5)
        load = Mock(return_value={"game": {"actions": []}})
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: cache.get(GAME, load), range(10)))
        load.assert_called_once()
        self.assertTrue(all(f is results[0] for f in results))
