# NBA MCP Server

A local, read-only [Model Context Protocol](https://modelcontextprotocol.io/) server for NBA statistics, historical games and live scores. It uses [nba_api](https://github.com/swar/nba_api) to query NBA.com. No API key or subscription is required. This is an unofficial project.

## Run locally

Already have the Docker image? Skip the Python setup and go to [Cherry Studio with Docker](#cherry-studio-with-docker) or the [Docker alternative](#docker-alternative).

For a direct install, use Python 3.13 from the cloned repository:

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest -v
```

The tests run offline. They exercise the NBA response parsers and start a real MCP subprocess for tool discovery and player search.

Your MCP client launches the server over **stdio**. There is no port to expose or background service to start. Running `.venv/bin/python nba_server.py` by hand will wait silently for MCP requests.

### Client configuration

For clients that use `mcpServers`, such as Claude Desktop, replace both paths below with absolute paths to your checkout and restart the client:

```json
{
  "mcpServers": {
    "nba": {
      "command": "/absolute/path/to/nba-mcp-server/.venv/bin/python",
      "args": ["/absolute/path/to/nba-mcp-server/nba_server.py"]
    }
  }
}
```

For a TOML-based MCP configuration such as Codex, the equivalent entry is:

```toml
[mcp_servers.nba]
command = "/absolute/path/to/nba-mcp-server/.venv/bin/python"
args = ["/absolute/path/to/nba-mcp-server/nba_server.py"]
```

### Docker alternative

Instead of installing Python locally, build the image with `docker build -t nba-mcp-server .`. Configure your client to launch a disposable container with stdin open, without a TTY:

```json
{
  "mcpServers": {
    "nba": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "-v", "nba-mcp-roster:/cache", "nba-mcp-server"]
    }
  }
}
```

### Cherry Studio with Docker

Start Docker Desktop. For a new install or after updating this checkout, build the image from the repository root:

```sh
docker build -t nba-mcp-server:local-test .
```

If you already built this version as `latest`, change the last argument below to `nba-mcp-server:latest`. For an existing Cherry Studio setup, edit the server's arguments instead of importing a second copy, then disable and re-enable it.

In Cherry Studio Desktop, open **Settings → MCP → MCP Servers → Add → Import from JSON**. Paste this configuration and confirm:

```json
{
  "mcpServers": {
    "nba": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--pull=never", "-v", "nba-mcp-roster:/cache", "nba-mcp-server:local-test"]
    }
  }
}
```

Enable **nba** and check that its **Tools** tab lists 21 tools. Under **Work**, open your Agent's menu, choose **Edit → MCP**, and enable **nba** for that Agent. Send a new message: “Use `nba_search_players` to find LeBron James's player ID.” The expected ID is `2544`.

Cherry Studio starts the container over stdio. No port, server URL or manually started container is needed. `--pull=never` uses only the local image; live scores and stats still need internet access. If Cherry Studio can't find Docker on macOS, replace `"docker"` with the absolute path printed by `command -v docker`, such as `"/usr/local/bin/docker"`.

See [Cherry Studio's MCP guide](https://www.cherryai.com/docs/en/advanced-basic/extensions/mcp/) for more on enabling tools.

## Response format, detail and budgets

**Client migration:** By default, parse `content[0].text` as JSON. Each successful call returns one minified text block, without the duplicate `structuredContent` copy. Tools that previously returned a list or raw NBA feed now return pages. This is a change to the response shape, not the tool names. The two small summaries, `nba_refresh_roster` and `nba_player_recent_averages`, return single objects without paging controls.

For the other 19 tools, choose `detail` per call or set a server default:

| Detail | What's included |
| --- | --- |
| `compact` (default) | Essential fields, with one `columns` header shared by all rows. |
| `standard` | The same table with additional fields, such as division ranks and streaks for standings. |
| `full` | All record fields as JSON objects in `rows`, including nested data. Still paginated. |

For example, call `nba_list_active_players` with `{"team_name":"DEN","detail":"compact","limit":1}`. A response might look like:

```json
{
  "roster_source": "cache",
  "roster_as_of": "2026-12-18T19:30:04+00:00",
  "detail": "compact",
  "total": 18,
  "offset": 0,
  "columns": ["id", "full_name", "team_abbreviation"],
  "rows": [[203999, "Nikola Jokić", "DEN"]],
  "returned": 1,
  "has_more": true,
  "next_offset": 1
}
```

For ordinary pages, when `has_more` is true, repeat the same request with `offset` set to `next_offset`. Don't advance by the requested `limit`: the character budget may fit fewer records. Offsets are zero-based. Live pages can shift as plays arrive. For [play-by-play updates](#following-a-live-game), use `next_cursor` instead.

For multi-table stats, the `table` field identifies each record's source. Use `full` for auxiliary tables such as career rankings, available seasons and date-specific broadcasters. Full box scores have separate game, team and player records. `total` counts records in the selected view, not necessarily games.

### Following a live game

Ask your assistant: “Show the last five scoring plays. Keep the cursor and, when I ask for an update, show only new scoring plays.” The server responds to requests; it doesn't poll in the background.

Start with `nba_live_play_by_play` and a game ID from `nba_live_scoreboard`:

```json
{"game_id":"0022400408","scoring_only":true,"limit":5}
```

This returns a **snapshot**, newest first. `has_more` and `next_offset` refer to **older history**. You don't have to read it to start tracking the game. Every snapshot's `next_cursor` points to the end of the feed at the time of that snapshot.

For the next call, replace the placeholder with the exact `next_cursor` from the last response:

```json
{"game_id":"0022400408","scoring_only":true,"cursor":"<next_cursor>"}
```

**Updates** return only matching events after the cursor, oldest first. If `has_more` is true, pass the new `next_cursor` again to catch up. Never combine an update with a nonzero offset. `new_events` counts the rows on this page; `total` counts all matches after the supplied cursor. Save the latest cursor even when `new_events` is zero: the feed may have advanced past nonmatching events. `latest` describes the game at the end of the feed, not necessarily the last event in this page.

Keep the same game and filters between calls. You can change `limit` and `detail`. To change a filter, start a fresh snapshot.

| Optional filter | Meaning |
| --- | --- |
| `period` | 1–4 for regulation, 5 for first overtime, 6 for second overtime, etc. |
| `player_id` | Primary player or another participant listed by NBA.com in `personIdsFilter`. |
| `team_id` | Team assigned to the event by NBA.com. |
| `scoring_only` | Only made shots, including free throws. Defaults to `false`. |

Cursors are stateless and work across server restarts. If earlier events are edited, inserted, removed or reordered, the server returns `resync_required: true` instead of silently skipping a correction. Start a new snapshot without the cursor and recheck relevant history. A malformed cursor or a different game/filter combination returns a tool error.

If you only have an action number, pass `since_action_number` **instead of** `cursor`. This resumes after the exact event in feed order, not after every numerically smaller ID. The anchor must be unique. Use `0` to start at the beginning when there's no action numbered zero. `last_action_number` is the unfiltered position represented by the cursor. Prefer cursors to detect corrections.

NBA.com still supplies the entire game on each cache miss. The server shares the unfiltered feed across queries for the same game for five seconds by default, then refreshes on the next request. The in-memory cache holds up to 32 games per server process. Failed requests are not cached or reported as an empty update.

### Server defaults

| Environment variable | Default | Allowed values |
| --- | --- | --- |
| `NBA_MCP_DEFAULT_DETAIL` | `compact` | `compact`, `standard`, `full` |
| `NBA_MCP_MAX_RESPONSE_CHARS` | `12000` | Positive integer. Counts the JSON text, including page metadata, in UTF-16 units. |
| `NBA_MCP_DEFAULT_PAGE_SIZE` | `100` | 1 to 1000. Search defaults to 20 and league leaders to 10; both cap `limit` at 100. Play-by-play has its own setting. |
| `NBA_MCP_PBP_DEFAULT_LIMIT` | `20` | 1 to 1000. Maximum plays per snapshot or update unless overridden by `limit`. |
| `NBA_MCP_LIVE_CACHE_SECONDS` | `5` | Nonnegative integer. Seconds to reuse a play-by-play feed. Set to `0` to disable caching. |
| `NBA_MCP_RESPONSE_FORMAT` | `text` | `text` or `structured`. The latter also sends the same object in `structuredContent` for clients that require it. It does not restore the old schemas. |

The budget applies to the combined payload, including both copies and the separating newline in structured mode. It excludes JSON-RPC framing. Pages end at whole records. If even one record plus its metadata cannot fit, the tool reports an error instead of cutting the JSON or returning an unusable continuation. Try `compact` or increase the budget.

Settings are validated at startup. For Docker, add each `-e` and its value as separate arguments **before** the image name. For example, to use standard detail and a 10,000-character budget with Cherry Studio:

```json
["run", "--rm", "-i", "--pull=never", "-v", "nba-mcp-roster:/cache",
 "-e", "NBA_MCP_DEFAULT_DETAIL=standard", "-e", "NBA_MCP_MAX_RESPONSE_CHARS=10000",
 "nba-mcp-server:local-test"]
```

In the manual Arguments field, enter one argument per line without quotes, commas or leading spaces. Restart the server after changing settings. No rebuild is needed for environment changes.

## Roster sync and offline access

The first player search or roster lookup fetches the current season from NBA.com's `CommonAllPlayers` endpoint. Both tools reuse the snapshot for six hours. The next lookup after expiry triggers a refresh, not a background job. A roster change doesn't require a new package or image.

Ask “Use `nba_refresh_roster`, then list the players on the Nuggets” to force an update. Check `refreshed`, `active_count`, `fetched_at` (UTC) and `persisted` in the refresh result. A successful fetch still works in memory if the cache directory isn't writable.

Search and roster results include `roster_source` and `roster_as_of` once per nonempty page. If NBA.com times out or returns invalid data, the server keeps the last valid snapshot and waits five minutes before retrying automatically. Manual refresh bypasses this delay.

| Source | What it means |
| --- | --- |
| `nba.com` | The lookup just fetched a new roster. |
| `cache` | A recent snapshot was reused. |
| `stale_cache` | The saved roster is expired or from a previous season. Team assignments may be outdated. |
| `bundled` | No usable snapshot. The installed nba_api directory supplies player IDs and active flags, but not team assignments or a fetch timestamp. |

The Docker examples mount the named volume `nba-mcp-roster` at `/cache` so `roster.json` survives `--rm` and image rebuilds. For direct Python installs the file is `~/.cache/nba-mcp-server/roster.json`; set `NBA_MCP_CACHE_DIR` to change the directory. Set `NBA_MCP_ROSTER_OFFLINE=1` to skip all roster requests, including manual refresh (in Docker, insert `"-e", "NBA_MCP_ROSTER_OFFLINE=1"` before the image name). Other NBA.com tools still require a connection.

## Try it

Ask your client: “Find Nikola Jokic, then compare his last 10 regular-season appearances in 2024-25 with his full-season averages.” For a live game, ask: “Which games are in progress? Show me the box score for the closest one.”

Player and team IDs accept numbers or digit strings. **Game IDs must be 10-digit strings** to preserve leading zeros. Dates use `YYYY-MM-DD`. Seasons use `YYYY-YY` (e.g. `2024-25`) and default to the season reported by nba_api at startup. Season type defaults to `Regular Season`; pass `Playoffs` for postseason data.

## Tool reference

| Player tool | What it returns |
| --- | --- |
| `nba_search_players` | IDs for a literal full or partial `name`. Ignores case and accents. Optional `active_only` and `limit` (default 20). |
| `nba_list_active_players` | Rostered players, optionally filtered by `team_name` (e.g. `DEN`). Roster status does not indicate availability for a particular game. |
| `nba_refresh_roster` | Force a roster update and report its source, timestamp, active count and cache status. |
| `nba_common_player_info` | Bio, current team and draft data for a `player_id`. |
| `nba_player_career_stats` | Season and career tables. Choose `PerGame`, `Totals` or `Per36` for `per_mode`. |
| `nba_player_season_stats` | One season's line. Set `measure_type` to `Advanced` for ratings, usage and true shooting. |
| `nba_player_shooting_splits` | Shooting by distance, court area and shot type. |
| `nba_player_game_logs` | Player lines between two inclusive dates in `date_range`, newest first. |
| `nba_player_recent_averages` | Last 5, 10 or 20 appearances (`last_n`) within the selected season and season type. |
| `nba_player_head_to_head` | Paired game lines for `player_id` and `opponent_player_id` on opposing teams, not defensive assignments. |

| Team and league tool | What it returns |
| --- | --- |
| `nba_team_game_logs_by_name` | Season results by `team_name`, e.g. `Lakers` or `LAL`. |
| `nba_fetch_game_results` | Team lines for `team_id` between the earliest and latest values in `dates`, inclusive. |
| `nba_team_head_to_head` | Games against `opponent_name` from the perspective of `team_name`. |
| `nba_team_standings` | Season records, conference seeds and division and league rankings. |
| `nba_team_stats_by_name` | Year-by-year franchise stats in `PerGame` or `Totals` mode. |
| `nba_all_teams_stats` | Standings for season start `years`, e.g. `["2023", "2024"]`. |
| `nba_league_leaders` | Top players by `stat` (default `PTS`), with `per_mode`, `min_games` and `limit` filters. Uses dashboard ranks, not official minimum-qualification rules. |

| Game tool | What it returns |
| --- | --- |
| `nba_live_scoreboard` | Today's or latest scoreboard, with game IDs. |
| `nba_live_boxscore` | Live team and player stats for a `game_id`. |
| `nba_live_play_by_play` | Latest plays, older history, or chronological updates by cursor. Supports period, player, team and scoring filters. |
| `nba_list_todays_games` | Schedule and scores for any `game_date`. Uses ScoreboardV3; read `GameHeader` and `LineScore` using `gameId`. |

## Data and troubleshooting

Player search combines current-season records with the historical nba_api directory. Current status and team assignments take precedence over the bundled data. Roster sync uses a 10-second request timeout; other NBA.com requests use 30 seconds. A player matchup uses two requests; multi-season standings use one per year. Retry later or narrow the query if needed.

Recent averages count **player appearances**, not team games. Check `GP` for the actual sample size. Shooting percentages divide total makes by total attempts and are null when there were no attempts. Empty game lists mean no matches. Outside of the roster fallback, invalid inputs and upstream failures are reported as MCP tool errors rather than rows of statistics.

## License

MIT
