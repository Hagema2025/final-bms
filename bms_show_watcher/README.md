# BMS Show Watcher

This package keeps the show-discovery flow split into small modules:

```text
bms_show_watcher/
  bms_client.py     HTTP calls for synopsis and V5
  config.py         environment settings
  models.py         variant, date, and show records
  notifications.py  ntfy autolock alerts
  parsers.py        synopsis selector, calendar, and V5 show parsers
  regions.py        default region codes and coordinates
  state_store.py    JSON state and deduplication helpers
  watcher.py        one-watch orchestration
  __main__.py       command-line entry point
```

The flow is a fresh synopsis booking-selector request on every run -> one V5
default-date request per matched language -> date-specific V5 requests only
for configured dates that are selectable. Within one runner cycle, overlapping
watches reuse successful synopsis and V5 payloads for the same event, region,
language, and date. Failed or empty responses are never cached; if another
watch later succeeds for a date, the earlier watch gets a catch-up pass for
that date. These responses are fetched fresh again on the next runner cycle.
A reused synopsis response is copied per watch UID before processing, and a
compact synopsis summary is stored per watch in `docs/synopsis_state.json`:
movie title, genre, censor, release
date, duration, advertised languages/formats, and the booking selector's
language/format/event-code options (including selector analytics). The full
response is discarded, and saved synopsis data is not used to skip the request
on the next run. Override this path with `BMS_SYNOPSIS_STATE_FILE`.

State is stored per watch, language, format, and date. Each date contains its
own `shows` dictionary. Each saved show category has an `autolock_ntfy` boolean
so autolock alerts are deduplicated independently by category.

`main.py` is the drop-in launcher. Keep the existing `data/watches.json`,
`.env`, and `data/` / `docs/` folders. Copy `main.py` and the complete
`bms_show_watcher/` folder into the bot project beside those folders, then run
`python main.py` (or `uv run main.py`). The bot's `watches.json` remains the
source of truth; the module writes a normalized checker copy to
`data/bmsWatches.json`. New watcher state is isolated in
`docs/v5_watcher_state.json` so the old state file is left alone.

Optional paths can be overridden with `BMS_WATCHES_FILE`,
`BMS_CHECKER_WATCHES_FILE`, and `BMS_STATE_FILE`.

Run one cycle directly from the repository root:

```powershell
python -m bms_show_watcher --watches data/bmsWatches.json --state data/v5_watcher_state.json
```

To inspect raw screen fields for a movie, run `uv run python inspect_v5_screens.py`,
paste a BookMyShow movie link, and optionally enter a date code. The script
prints each show's `screenAttr` and `attributes` fields and saves the
corresponding raw V5 response under `docs/raw_v5_responses/`.

Optional environment settings: `BMS_REGION_CODE`, `BMS_REGION_SLUG`,
`BMS_LATITUDE`, `BMS_LONGITUDE`, `BMS_GEOHASH`, `BMS_REQUEST_DELAY`,
`BMS_SYNOPSIS_CACHE_SECONDS`, `BMS_REQUEST_RETRIES` (default `3` retries),
`BMS_RETRY_DELAY` (default `5` seconds; retry waits are 5, 10, 15 seconds),
`BUDGET_MAX_PRICE` (default `130`),
`NTFY_URL`, `NTFY_AUTOLOCK_TOPIC`, and `NTFY_ERROR_TOPIC`. API requests wait 5
seconds by default; override that spacing with `BMS_REQUEST_DELAY`.

The package sends standard ntfy alerts to `NTFY_TOPIC` for newly discovered
shows, added or removed categories, removed shows, and showtime changes.
Availability and price changes are sent to Telegram, when
`TELEGRAM_BOT_TOKEN` plus `GROUP_CHAT_ID` (or
`TELEGRAM_CHAT_ID`) are configured. Telegram replies use the watch's existing
`message_thread_id`; that base topic is renamed to the synopsis movie title.
Format topics are created only when a matching show has a Telegram alert to
send, and their names use the synopsis movie title. Existing topic names are
updated when they differ. Opted-in autolock links go to
`NTFY_AUTOLOCK_TOPIC` independently of standard ntfy filtering. For opted-in
shows, each category marked available triggers its own autolock alert once; a
category still marked sold out can alert later when it becomes available. The
ntfy title and body include the category. Every affected
show block lists all of that show's current categories, including unchanged
ones; a removed category is included with ❌. A future show must be absent from
three successful snapshots before a removal alert is queued. Shows are pruned
silently after their start time and past dates are removed from saved state.
The optional `autolock_screens` watch setting restricts an opted-in venue to
matching labels in the V5 screen or format fields; if configured, a label must
match before an autolock ntfy is sent.
The watch setup bot stores a shared seat count in `autolock_seatCount` and
date-specific named time periods in `autolock_showTimings`. Omitted or invalid
seat counts default to 2. For example:

```json
"autolock_seatCount": {
  "ALL": 2
},
"autolock_showTimings": {
  "ALL": {
    "20261218": ["night"],
    "20261219": []
  }
}
```

The bot asks for autolock timing for each selected date: use the watch's
selected periods, skip autolock for that date, or choose different periods.
An empty period list means any time; a missing date in the saved autolock
schedule means autolock is skipped for that date. The watch's regular time
selection also filters shows, so autolock must satisfy both schedules. The
watcher also accepts per-venue `autolock_seatcnt` and `autolock_showTiming`
settings, including explicit `[start, end]` clock ranges.
With a watch's `budget_only` enabled, Telegram still receives all changes, but
a batch is silent when no changed category is priced at or below
`BUDGET_MAX_PRICE`; this only controls Telegram sound. Standard ntfy alerts are
not budget-filtered. Unresolved synopsis/V5 request failures produce one
per-watch summary on `NTFY_ERROR_TOPIC` after overlapping-watch retries; a
failure recovered from another watch's successful shared response is omitted.
An unresolved failure can send an error ntfy on each runner cycle; these alerts
are not suppressed. Each failed date includes the final HTTP/error detail and a
short response title/body excerpt when available.
When all dates in an active watch have passed, its V5 and synopsis state are
cleared, but its `data/bmsWatches.json` entry and topic IDs remain so the bot
can delete the base and variant topics from the expiry button. The expiry alert
is sent once; after the bot removes the checker entry, sync will not restore
the expired watch. Variant topics get an expiry notice with a link to the base
alert. Closed watches are retained for 14 days, then their topics and state are
cleaned up.

This watcher reads showtimes and sends alerts. It does not reserve or lock
seats; the separate Termux worker remains responsible for that. Expired active
watches and retained closed watches have their state and Telegram topics
cleaned up according to the lifecycle rules above.
