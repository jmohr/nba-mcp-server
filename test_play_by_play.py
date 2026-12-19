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
from play_by_play import Feed, FeedCache, Filters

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
        self.assertTrue(cursor.startswith("pb2."))
        self.assertEqual(older["next_cursor"], cursor)
        idle = await self.call(cursor=cursor)
        self.assertEqual(idle["new_events"], 0)
        self.assertEqual(idle["next_cursor"], cursor)
        self.assertFalse(idle["history_changed"])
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
        first = await self.call()
        cursor = first["next_cursor"]
        snapshot = first["snapshot_id"]
        self.request.reset_mock()
        for args in [
            {"cursor": "malformed"},
            {"cursor": cursor[:-1] + ("0" if cursor[-1] != "0" else "1")},
            {"snapshot_id": "malformed"},
            {"snapshot_id": snapshot, "cursor": cursor},
            {"snapshot_id": snapshot, "since_action_number": 8},
            {"snapshot_id": snapshot, "game_id": OTHER},
            {"snapshot_id": snapshot, "scoring_only": True},
            {"snapshot_id": snapshot, "player_id": 123},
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
            result = await self.call(cursor=cursor)
            self.assertEqual(numbers(result), [14])
            self.assertFalse(result["history_changed"])

    async def test_revision_of_consumed_history_is_advisory(self):
        cursor = (await self.call())["next_cursor"]
        for actions in [
            [play(2, description="edited"), play(8), play(5)],
            [play(2), play(8), play(5, edited="hidden metadata")],
            [play(2), play(4), play(8), play(5)],
            [play(8), play(2), play(5)],
            [play(2), play(5)],
        ]:
            with self.subTest(actions=actions):
                self.actions = actions + [play(3)]
                self.update()
                result = await self.call(cursor=cursor)
                self.assertTrue(result["history_changed"])
                self.assertFalse(result["resync_required"])
                self.assertEqual(numbers(result), [3])
                idle = await self.call(cursor=result["next_cursor"])
                self.assertFalse(idle["history_changed"])
                self.assertEqual(idle["new_events"], 0)

    async def test_exact_anchor_accepts_lower_numbers_and_idle_corrections(self):
        self.actions = [play(134), play(136)]
        self.update()
        first = await self.call()
        self.actions.append(play(135))
        self.update()
        delta = await self.call(cursor=first["next_cursor"])
        self.assertEqual(numbers(delta), [135])
        self.assertEqual(delta["last_action_number"], 135)
        self.assertFalse(delta["history_changed"])
        self.actions.insert(0, play(381))
        self.update()
        revised = await self.call(cursor=delta["next_cursor"])
        self.assertTrue(revised["history_changed"])
        self.assertEqual(revised["new_events"], 0)
        self.assertNotEqual(revised["next_cursor"], delta["next_cursor"])

    async def test_missing_or_ambiguous_anchor_requires_resync(self):
        cursor = (await self.call())["next_cursor"]
        for actions, code in [
            ([play(2), play(8), play(9)], "anchor_missing"),
            ([play(5), play(8), play(5)], "anchor_ambiguous"),
        ]:
            self.actions = actions
            self.update()
            result = await self.call(cursor=cursor)
            self.assertTrue(result["resync_required"])
            self.assertEqual(result["reason_code"], code)
            self.assertIsNone(result["next_cursor"])

    async def test_empty_feed_and_real_action_zero_are_distinct(self):
        self.actions = []
        self.update()
        first = await self.call()
        self.actions = [play(0), play(2)]
        self.update()
        zero = await self.call(cursor=first["next_cursor"], limit=1)
        self.assertEqual(numbers(zero), [0])
        self.assertEqual(numbers(await self.call(cursor=zero["next_cursor"])), [2])
        self.actions = [play(2)]
        self.update()
        missing = await self.call(cursor=zero["next_cursor"])
        self.assertEqual(missing["reason_code"], "anchor_missing")

    async def test_legacy_cursor_upgrades_only_with_matching_prefix(self):
        original = Feed(GAME, {"game": {"actions": self.actions}})
        old = f"pb1.{Filters().scope(GAME)}.3.{original.prefixes[3]}"
        self.actions.append(play(3))
        self.update()
        result = await self.call(cursor=old)
        self.assertEqual(numbers(result), [3])
        self.assertTrue(result["next_cursor"].startswith("pb2."))
        self.actions[0] = play(2, description="edited")
        self.update()
        stale = await self.call(cursor=old)
        self.assertTrue(stale["resync_required"])
        self.assertEqual(stale["reason_code"], "legacy_history_changed")

    async def test_snapshot_pages_stay_frozen_while_updates_move_forward(self):
        self.actions = [play(n) for n in range(1, 44)] + [play(64)]
        self.actions.extend(play(n, clock=str(n)) for n in range(69, 88))
        self.update()
        first = await self.call(period=1)
        self.assertEqual(first["total"], 63)
        self.assertEqual(numbers(first)[-1], 64)
        self.actions[42] = play(43, description="corrected")
        self.actions.append(play(88, clock="new"))
        self.update()
        live = await self.call(cursor=first["next_cursor"], period=1)
        self.assertEqual(numbers(live), [88])
        self.assertTrue(live["history_changed"])
        self.assertNotIn("snapshot_id", live)
        self.clock.return_value += 10
        older = await self.call(
            snapshot_id=first["snapshot_id"],
            period=1,
            offset=first["next_offset"],
            limit=30,
            detail="full",
        )
        self.assertEqual(numbers(older), list(range(43, 13, -1)))
        self.assertEqual(older["rows"][0]["description"], "Event 43")
        for key in (
            "total",
            "latest",
            "snapshot_id",
            "next_cursor",
            "last_action_number",
        ):
            self.assertEqual(older[key], first[key])
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual((await self.call())["total"], 64)

    async def test_snapshot_expires_without_refetch_or_sliding_deadline(self):
        with patch.object(nba, "play_feeds", FeedCache(0, snapshot_seconds=10)):
            first = await self.call(limit=1)
            args = {"snapshot_id": first["snapshot_id"], "offset": 1}
            self.clock.return_value += 9
            self.assertEqual(numbers(await self.call(**args)), [8, 2])
            self.clock.return_value += 1
            expired = await self.call(**args)
            self.assertTrue(expired["resync_required"])
            self.assertEqual(expired["reason_code"], "snapshot_expired")
            self.request.assert_called_once()
            self.assertEqual((await self.call(cursor=first["next_cursor"]))["rows"], [])

    async def test_snapshot_count_is_bounded(self):
        first = await self.call()
        for _ in range(32):
            last = await self.call()
        expired = await self.call(snapshot_id=first["snapshot_id"])
        self.assertEqual(expired["reason_code"], "snapshot_expired")
        self.assertEqual(await self.call(snapshot_id=last["snapshot_id"]), last)
        self.request.assert_called_once()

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
            "os.environ",
            NBA_MCP_LIVE_CACHE_SECONDS="0",
            NBA_MCP_PBP_DEFAULT_LIMIT="12",
            NBA_MCP_PBP_SNAPSHOT_SECONDS="60",
        ):
            settings = ResponseSettings.from_env()
        self.assertEqual(settings.pbp_default_limit, 12)
        self.assertEqual(settings.pbp_snapshot_seconds, 60)
        cache = FeedCache(settings.live_cache_seconds)
        load = Mock(return_value={"game": {"actions": []}})
        cache.get(GAME, load)
        cache.get(GAME, load)
        self.assertEqual(load.call_count, 2)
        with self.assertRaises(ValidationError):
            ResponseSettings(live_cache_seconds=-1)
        with self.assertRaises(ValidationError):
            ResponseSettings(pbp_default_limit=0)
        with self.assertRaises(ValidationError):
            ResponseSettings(pbp_snapshot_seconds=0)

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
