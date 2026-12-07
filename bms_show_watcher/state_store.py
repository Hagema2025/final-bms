"""JSON state helpers. Autolock dedupe is deliberately format-scoped."""

import json
import os
from pathlib import Path


def load_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return migrate_state_schema(data) if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def migrate_state_schema(state):
    """Move legacy format-level show records under their show date."""
    for watch_state in state.values():
        for language_state in watch_state.get("languages", {}).values():
            for format_state in language_state.get("formats", {}).values():
                if "dates" in format_state:
                    continue
                old_shows = format_state.pop("shows", {})
                old_autolock = format_state.pop("autolock_ntfy", [])
                dates = {}
                for show_key, show in old_shows.items():
                    date = str(show.get("date") or str(show_key).split("|", 1)[0])
                    date_state = dates.setdefault(date, {"shows": {}, "autolock_ntfy": []})
                    date_state["shows"][show_key] = show
                for show_key in old_autolock:
                    date = str(show_key).split("|", 1)[0]
                    dates.setdefault(date, {"shows": {}, "autolock_ntfy": []})[
                        "autolock_ntfy"
                    ].append(show_key)
                format_state["dates"] = dates
    return state


def save_state(path, state):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)


def prune_expired_dates(state, today):
    """Drop saved show records and autolock keys for dates before today (IST)."""
    changed = False
    for watch_state in state.values():
        for language_state in watch_state.get("languages", {}).values():
            for format_state in language_state.get("formats", {}).values():
                dates = format_state.setdefault("dates", {})
                expired_dates = [
                    date for date in dates
                    if str(date).isdigit() and int(date) < today
                ]
                for date in expired_dates:
                    dates.pop(date, None)
                    changed = True
    return changed


def prune_past_shows(format_state, date, is_future):
    """Remove today's saved shows once their start time has passed."""
    shows = format_state.setdefault("shows", {})
    expired_keys = [
        key for key, show in shows.items()
        if str(show.get("date", "")) == str(date) and not is_future(show)
    ]
    for key in expired_keys:
        shows.pop(key, None)
    if expired_keys:
        expired = set(expired_keys)
        format_state["autolock_ntfy"] = [
            key for key in format_state.setdefault("autolock_ntfy", [])
            if key not in expired
        ]
    return len(expired_keys)


def remove_saved_show(state, record):
    """Remove a show record by object identity after its pending alert is delivered."""
    for watch_state in state.values():
        for language_state in watch_state.get("languages", {}).values():
            for format_state in language_state.get("formats", {}).values():
                for date_state in format_state.get("dates", {}).values():
                    shows = date_state.get("shows", {})
                    for key, saved in list(shows.items()):
                        if saved is record:
                            shows.pop(key, None)
                            date_state["autolock_ntfy"] = [
                                sent_key for sent_key in date_state.get("autolock_ntfy", [])
                                if sent_key != key
                            ]
                            return True
    return False


def ensure_format_state(state, watch_uid, language, fmt, date):
    watch = state.setdefault(str(watch_uid), {})
    languages = watch.setdefault("languages", {})
    language_state = languages.setdefault(language, {})
    formats = language_state.setdefault("formats", {})
    format_state = formats.setdefault(fmt, {})
    dates = format_state.setdefault("dates", {})
    date_state = dates.setdefault(str(date), {})
    date_state.setdefault("shows", {})
    date_state.setdefault("autolock_ntfy", [])
    return date_state


def record_show(format_state, show, timestamp):
    """Upsert show details and return True only on the first sighting."""
    shows = format_state.setdefault("shows", {})
    is_new = show.key not in shows
    previous = shows.get(show.key, {})
    record = show.to_dict()
    record["first_seen"] = previous.get("first_seen", timestamp)
    record["last_seen"] = timestamp
    record["alerted"] = previous.get("alerted", False)
    shows[show.key] = record
    return is_new, record


def record_change(format_state, show, timestamp):
    """Store a show and return its summary changes and category-level details."""
    shows = format_state.setdefault("shows", {})
    previous = shows.get(show.key)
    was_removed = bool(previous and previous.get("removed"))
    if was_removed:
        previous = None
    is_new = previous is None
    old_categories = {
        str(item.get("name", "")).casefold(): item
        for item in (previous or {}).get("categories", [])
    }
    current_categories = {
        str(item.get("name", "")).casefold(): item for item in show.categories
    }
    changes = []
    category_changes = []
    show_changes = []
    if is_new:
        changes.append("NEW")
        show_changes.append({"type": "NEW"})
        category_changes.extend({
            "name": item.get("name", ""),
            "type": "NEW",
            "old_price": "",
            "price": item.get("price", ""),
            "old_status": "",
            "status": item.get("availability", ""),
        } for item in show.categories)
    else:
        old_time = str(previous.get("time", "")).strip()
        new_time = str(show.time or "").strip()
        if old_time and new_time and old_time != new_time:
            changes.append("TIME_CHANGED")
            show_changes.append({"type": "TIME_CHANGED", "old_time": old_time, "time": new_time})

        for key, current in current_categories.items():
            old = old_categories.get(key)
            if not old:
                category_changes.append({
                    "name": current.get("name", ""),
                    "type": "NEW",
                    "old_price": "",
                    "price": current.get("price", ""),
                    "old_status": "",
                    "status": current.get("availability", ""),
                })
                changes.append("NEW")
                continue
            old_status = str(old.get("availability", "")).casefold()
            new_status = str(current.get("availability", "")).casefold()
            if old_status and new_status and old_status != new_status:
                if any(word in old_status for word in ("sold", "unavailable", "fast", "limited")) and not any(
                    word in new_status for word in ("sold", "unavailable")
                ):
                    change_type = "RESTOCKED"
                else:
                    change_type = "STATUS"
                changes.append(change_type)
                category_changes.append({
                    "name": current.get("name", ""),
                    "type": change_type,
                    "old_price": old.get("price", ""),
                    "price": current.get("price", ""),
                    "old_status": old.get("availability", ""),
                    "status": current.get("availability", ""),
                })
            if str(old.get("price", "")) != str(current.get("price", "")):
                changes.append("PRICE")
                category_changes.append({
                    "name": current.get("name", ""),
                    "type": "PRICE",
                    "old_price": old.get("price", ""),
                    "price": current.get("price", ""),
                    "old_status": old.get("availability", ""),
                    "status": current.get("availability", ""),
                })
        for key, old in old_categories.items():
            if key not in current_categories:
                changes.append("CATEGORY_REMOVED")
                category_changes.append({
                    "name": old.get("name", ""),
                    "type": "CATEGORY_REMOVED",
                    "old_price": old.get("price", ""),
                    "price": "",
                    "old_status": old.get("availability", ""),
                    "status": "",
                })
    record = show.to_dict()
    record["first_seen"] = (previous or {}).get("first_seen", timestamp)
    record["last_seen"] = timestamp
    record["alerted"] = (previous or {}).get("alerted", False)
    record["missing_count"] = 0
    record["removed"] = False
    if previous and previous.get("pending_alerts"):
        record["pending_alerts"] = previous["pending_alerts"]
    elif was_removed and shows[show.key].get("pending_alerts"):
        record["pending_alerts"] = shows[show.key]["pending_alerts"]
    shows[show.key] = record
    return changes, record, category_changes, show_changes


def record_missing_shows(
    format_state, date, current_keys, timestamp, alert_channels, should_track=None, confirmations=3
):
    """Mark shows absent from successful snapshots and queue one removal alert."""
    queued = []
    shows = format_state.setdefault("shows", {})
    for show_key, record in list(shows.items()):
        if record.get("date") != date or record.get("removed"):
            continue
        if show_key in current_keys:
            record["missing_count"] = 0
            continue
        if should_track and not should_track(record):
            record["missing_count"] = 0
            continue
        record["missing_count"] = int(record.get("missing_count", 0)) + 1
        if record["missing_count"] < confirmations or record.get("removal_alerted"):
            continue
        record["removed"] = True
        record["removed_at"] = timestamp
        if not alert_channels:
            shows.pop(show_key, None)
            continue
        categories = record.get("categories", [])
        event = {
            "changes": ["SHOW_REMOVED"],
            "show": {**record},
            "category_changes": [
                {
                    "name": category.get("name", ""),
                    "type": "SHOW_REMOVED",
                    "old_price": category.get("price", ""),
                    "price": category.get("price", ""),
                    "old_status": category.get("availability", ""),
                    "status": category.get("availability", ""),
                }
                for category in categories
            ],
            "show_changes": [],
            "channels": list(alert_channels),
        }
        pending = record.setdefault("pending_alerts", [])
        pending.append(event)
        queued.append((record, event))
    return queued


def mark_alerted(record, timestamp):
    record["alerted"] = True
    record["alerted_at"] = timestamp


def was_autolock_notified(format_state, show_key):
    return show_key in format_state.setdefault("autolock_ntfy", [])


def mark_autolock_notified(format_state, show_key):
    sent = format_state.setdefault("autolock_ntfy", [])
    if show_key not in sent:
        sent.append(show_key)
