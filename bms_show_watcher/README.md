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
for configured dates that are selectable. A compact synopsis summary is stored
per watch in `docs/synopsis_state.json`: movie title, genre, censor, release
date, duration, advertised languages/formats, and the booking selector's
language/format/event-code options (including selector analytics). The full
response is discarded, and saved synopsis data is not used to skip the request
on the next run. Override this path with `BMS_SYNOPSIS_STATE_FILE`.

State is stored per watch, then language, then format. Each format has a
`shows` dictionary and a separate `autolock_ntfy` list of show keys, as agreed.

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

Optional environment settings: `BMS_REGION_CODE`, `BMS_REGION_SLUG`,
`BMS_LATITUDE`, `BMS_LONGITUDE`, `BMS_GEOHASH`, `BMS_REQUEST_DELAY`,
`BMS_SYNOPSIS_CACHE_SECONDS`, `NTFY_URL`, and `NTFY_AUTOLOCK_TOPIC`.

The package sends standard new-show/status/price alerts to `NTFY_TOPIC` and
Telegram when `TELEGRAM_BOT_TOKEN` plus `GROUP_CHAT_ID` (or
`TELEGRAM_CHAT_ID`) are configured. Telegram replies use the watch's existing
`message_thread_id`. Format topics are created only when a matching show has a
Telegram alert to send, and their names use the synopsis movie title. Existing
topic names are updated when they differ. Opted-in autolock links go to
`NTFY_AUTOLOCK_TOPIC`.

This watcher reads showtimes and sends alerts. It does not reserve or lock
seats; the separate Termux worker remains responsible for that. This first
replacement pass keeps the watch sync and notifications, but it does not yet
recreate the old watch-expiry cleanup/topic-management features.
