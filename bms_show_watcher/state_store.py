"""JSON state helpers. Autolock dedupe is deliberately format-scoped."""

import json
import os
from pathlib import Path


def load_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path, state):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)


def ensure_format_state(state, watch_uid, language, fmt):
    watch = state.setdefault(str(watch_uid), {})
    languages = watch.setdefault("languages", {})
    language_state = languages.setdefault(language, {})
    formats = language_state.setdefault("formats", {})
    format_state = formats.setdefault(fmt, {})
    format_state.setdefault("shows", {})
    format_state.setdefault("autolock_ntfy", [])
    return format_state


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
    """Store a show and return its first-sighting or availability/price changes."""
    shows = format_state.setdefault("shows", {})
    previous = shows.get(show.key)
    is_new = previous is None
    old_categories = {
        str(item.get("name", "")).casefold(): item
        for item in (previous or {}).get("categories", [])
    }
    current_categories = {
        str(item.get("name", "")).casefold(): item for item in show.categories
    }
    changes = []
    if is_new:
        changes.append("NEW")
    else:
        for key, current in current_categories.items():
            old = old_categories.get(key)
            if not old:
                continue
            old_status = str(old.get("availability", "")).casefold()
            new_status = str(current.get("availability", "")).casefold()
            if old_status and new_status and old_status != new_status:
                if any(word in old_status for word in ("sold", "unavailable", "fast", "limited")) and not any(
                    word in new_status for word in ("sold", "unavailable")
                ):
                    changes.append("RESTOCKED")
                else:
                    changes.append("STATUS")
            if str(old.get("price", "")) != str(current.get("price", "")):
                changes.append("PRICE")
    record = show.to_dict()
    record["first_seen"] = (previous or {}).get("first_seen", timestamp)
    record["last_seen"] = timestamp
    record["alerted"] = (previous or {}).get("alerted", False)
    shows[show.key] = record
    return changes, record


def mark_alerted(record, timestamp):
    record["alerted"] = True
    record["alerted_at"] = timestamp


def was_autolock_notified(format_state, show_key):
    return show_key in format_state.setdefault("autolock_ntfy", [])


def mark_autolock_notified(format_state, show_key):
    sent = format_state.setdefault("autolock_ntfy", [])
    if show_key not in sent:
        sent.append(show_key)
