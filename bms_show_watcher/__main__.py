"""Run one watcher cycle from a JSON watches file."""

import argparse
import copy
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from .config import Settings
from .bms_client import BmsClient
from .notifications import (
    delete_watch_topics,
    send_failure_ntfy,
    send_watch_expiry_alert,
)
from .state_store import load_state, prune_expired_dates, save_state
from .watcher import run_watch


def _load_watches(path):
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, list):
        result = {}
        for index, watch in enumerate(data):
            key = str(watch.get("uid") or _uid(watch.get("name"), index))
            result[key] = watch
        return result
    if isinstance(data, dict):
        return data
    raise ValueError("Watches JSON must be an object or a list.")


def _uid(name, fallback):
    match = re.search(r"_(\d{10,})", str(name))
    return match.group(1) if match else str(name or fallback).split("_")[0][:40]


def _as_bool(value):
    if isinstance(value, str):
        return value.strip().casefold() not in {"", "0", "false", "no", "off"}
    return bool(value)


def _normalize_watch(watch):
    result = copy.deepcopy(watch)
    raw_dates = result.get("dates", [])
    date_time_map = result.get("date_time_map", {})
    if isinstance(raw_dates, dict):
        date_time_map = {**date_time_map, **raw_dates}
        result["dates"] = list(raw_dates)
    elif isinstance(raw_dates, str):
        result["dates"] = [x.strip() for x in raw_dates.split(",") if x.strip()]
    elif isinstance(raw_dates, (list, tuple)):
        result["dates"] = [str(x).strip() for x in raw_dates if str(x).strip()]
    else:
        result["dates"] = []
    result["date_time_map"] = {
        str(key): [str(item).strip().lower() for item in (value if isinstance(value, list) else [value]) if str(item).strip()]
        for key, value in date_time_map.items()
    } if isinstance(date_time_map, dict) else {}
    for key in ("theatre", "languages", "formats", "time_period"):
        value = result.get(key, [])
        values = value.split(",") if isinstance(value, str) else value
        result[key] = [str(item).strip().lower() for item in values if str(item).strip()] if isinstance(values, (list, tuple)) else []
    result["discover_variants"] = _as_bool(result.get("discover_variants", False))
    result["budget_only"] = _as_bool(result.get("budget_only", False))
    return result


def _all_watch_dates_expired(watch, today):
    dates = [str(value).strip() for value in _normalize_watch(watch).get("dates", [])]
    numeric_dates = [int(value) for value in dates if value.isdigit()]
    return bool(dates) and len(numeric_dates) == len(dates) and all(
        date_code < today for date_code in numeric_dates
    )


def _shared_retry_plans(shared_cache):
    """Return watches whose failed requests were later filled by shared data."""
    plans = {}
    for uid, failures in shared_cache.get("failures", {}).items():
        retry_all = False
        retry_tasks = set()
        for kind, key in failures:
            if key not in shared_cache.get(kind, {}):
                continue
            if kind == "synopsis":
                retry_all = True
                break
            if kind == "v5":
                _context, language, date = key
                retry_tasks.add((language, date or None))
        if retry_all or retry_tasks:
            plans[uid] = None if retry_all else retry_tasks
    return plans


def _short_date(date_code):
    try:
        return datetime.strptime(str(date_code), "%Y%m%d").strftime("%b %d")
    except ValueError:
        return str(date_code) or "default date"


def _failure_message(watch, result, unresolved):
    synopsis_failed = any(kind == "synopsis" for kind, _key in unresolved)
    if synopsis_failed:
        dates = _normalize_watch(watch).get("dates", [])
        date_list = ", ".join(_short_date(date) for date in dates) or "the configured dates"
        message = (
            "Synopsis request failed, so showtimes could not be checked for: "
            f"{date_list}."
        )
        error = str(result.get("synopsis_error", "")).strip()
        return f"{message}\n\nError: {error}" if error else message

    lines = ["Synopsis fetched successfully.", "", "V5 results:"]
    outcomes = result.get("v5", {})
    by_date = {}
    for outcome in outcomes.values():
        date = outcome.get("date", "")
        language = outcome.get("language", "Unknown language")
        status = outcome.get("status", "unknown")
        if status == "skipped":
            value = f"skipped ({outcome.get('reason') or 'not checked'})"
        elif status == "failed":
            error = str(outcome.get("reason", "")).strip()
            value = f"failed — {error}" if error else "failed"
        else:
            value = "success"
        by_date.setdefault(date, []).append((language, value))

    for date in sorted(by_date):
        items = sorted(by_date[date], key=lambda item: item[0].casefold())
        detail = ", ".join(f"{language}: {status}" for language, status in items)
        lines.append(f"{_short_date(date)} — {detail}")

    if not by_date:
        for kind, key in unresolved:
            if kind == "v5":
                _context, language, date = key
                lines.append(f"{_short_date(date)} — {language}: failed")
    return "\n".join(lines)


def _send_unresolved_failure_alerts(watches, settings, shared_cache):
    failures_by_uid = shared_cache.get("failures", {})
    for uid, failures in failures_by_uid.items():
        watch = watches.get(uid)
        if not watch or str(watch.get("status", "active")).lower() == "closed":
            continue
        unresolved = [
            (kind, key)
            for kind, key in failures
            if key not in shared_cache.get(kind, {})
        ]
        if not unresolved:
            continue
        result = shared_cache.get("results", {}).get(
            uid, {"synopsis": None, "v5": {}}
        )
        message = _failure_message(watch, result, unresolved)
        send_failure_ntfy(settings, str(watch.get("name", uid)), message)


def _sync_watches(primary_path, checker_path, state, synopsis_state=None, today=None):
    """Read bot watches, maintain checker copy, and clear state for deleted watches."""
    primary = _load_watches(primary_path)
    checker_exists = Path(checker_path).exists()
    current = _load_watches(checker_path) if checker_exists else {}
    synced = {}
    for uid, watch in primary.items():
        key = str(uid)
        if (
            checker_exists
            and today is not None
            and _all_watch_dates_expired(watch, today)
            and key not in current
        ):
            print(f"[SYNC] Expired watch already removed from writable watches: {key}")
            state.pop(key, None)
            if synopsis_state is not None:
                synopsis_state.pop(key, None)
            continue
        normalized = _normalize_watch(watch)
        previous = current.get(key, {})
        for field in (
            "base_topic_title",
            "variant_threads",
            "variant_topic_titles",
            "variant_summary_msg_ids",
        ):
            if field in previous:
                normalized[field] = previous[field]
        if previous.get("dates") == normalized.get("dates") and previous.get("expired_notified"):
            normalized["expired_notified"] = previous["expired_notified"]
        if (
            str(previous.get("status", "")).lower() == "closed"
            and str(normalized.get("status", "")).lower() == "closed"
            and previous.get("closed_at") == normalized.get("closed_at")
            and previous.get("closed_cleanup_done")
        ):
            normalized["closed_cleanup_done"] = previous["closed_cleanup_done"]
        synced[key] = normalized
        if key not in current:
            print(f"[SYNC] New watch from bot: {normalized.get('name', key)}")
        elif current[key] != normalized:
            print(f"[SYNC] Updated watch from bot: {normalized.get('name', key)}")
    removed = set(current) - set(synced)
    for uid in removed:
        print(f"[SYNC] Removed watch: {uid}")
        state.pop(str(uid), None)
        if synopsis_state is not None:
            synopsis_state.pop(str(uid), None)
    target = Path(checker_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(synced, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)
    return synced


def _save_watches(path, watches):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(json.dumps(watches, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, target)


def main():
    parser = argparse.ArgumentParser(description="BMS synopsis + V5 show watcher")
    parser.add_argument("--watches", default=os.getenv("BMS_WATCHES_FILE", "data/watches.json"))
    parser.add_argument("--checker-watches", default=os.getenv("BMS_CHECKER_WATCHES_FILE", "data/bmsWatches.json"))
    parser.add_argument("--state", default=os.getenv("BMS_STATE_FILE", "docs/v5_watcher_state.json"))
    parser.add_argument("--synopsis-state", default=os.getenv("BMS_SYNOPSIS_STATE_FILE", "docs/synopsis_state.json"))
    args = parser.parse_args()
    state = load_state(args.state)
    synopsis_state = load_state(args.synopsis_state)
    today = int(datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y%m%d"))
    watches = _sync_watches(
        args.watches, args.checker_watches, state, synopsis_state, today
    )
    save_state(args.state, state)
    save_state(args.synopsis_state, synopsis_state)
    settings = Settings.from_env()
    cycle_bms_id = BmsClient.probe_homepage_bms_id(settings)
    shared_cache = {"synopsis": {}, "v5": {}, "failures": {}}
    if prune_expired_dates(state, today):
        save_state(args.state, state)

    print(f"Loaded {len(watches)} watch(es). State: {args.state}")
    for uid, watch in list(watches.items()):
        status = str(watch.get("status", "active")).lower()
        if status == "closed":
            try:
                closed_at = float(watch.get("closed_at", 0) or 0)
            except (TypeError, ValueError):
                closed_at = 0
            retained_long_enough = closed_at and time.time() - closed_at >= 14 * 86400
            if retained_long_enough and not watch.get("closed_cleanup_done"):
                delete_watch_topics(settings, watch)
                state.pop(str(uid), None)
                synopsis_state.pop(str(uid), None)
                watch["closed_cleanup_done"] = True
                save_state(args.state, state)
                save_state(args.synopsis_state, synopsis_state)
                print(f"[CLEANUP] Removed retained closed watch state: {uid}")
                _save_watches(args.checker_watches, watches)
            continue

        if _all_watch_dates_expired(watch, today):
            movie_title = synopsis_state.get(str(uid), {}).get("movie", {}).get("title")
            state.pop(str(uid), None)
            synopsis_state.pop(str(uid), None)
            if not watch.get("expired_notified"):
                if send_watch_expiry_alert(settings, watch, str(uid), movie_title):
                    watch["expired_notified"] = True
                    print(f"[CLEANUP] All watch dates passed; stopped {watch.get('name', uid)}")
            save_state(args.state, state)
            save_state(args.synopsis_state, synopsis_state)
            # Keep the checker entry and topic IDs until the bot's delete-topic
            # callback removes it, so it can still find every related thread.
            _save_watches(args.checker_watches, watches)
            continue
        print(f"\n=== {watch.get('name', uid)} ===")
        try:
            run_watch(
                uid, watch, state, settings, synopsis_state,
                shared_cache=shared_cache, cycle_bms_id=cycle_bms_id,
            )
            save_state(args.state, state)
            save_state(args.synopsis_state, synopsis_state)
        except Exception as exc:
            print(f"[WATCH ERROR] {type(exc).__name__}: {exc}")
        finally:
            _save_watches(args.checker_watches, watches)

    # A later watch may have succeeded on a request that previously failed for
    # an overlapping watch. Reprocess only the failed dates now available from
    # cache, so one runner cycle never counts the same date twice.
    for uid, retry_tasks in _shared_retry_plans(shared_cache).items():
        watch = watches.get(uid)
        if not watch or str(watch.get("status", "active")).lower() == "closed":
            continue
        print(f"\n[RETRY] Reusing successful shared data for {watch.get('name', uid)}")
        try:
            run_watch(
                uid, watch, state, settings, synopsis_state,
                shared_cache=shared_cache,
                retry_tasks=retry_tasks, cycle_bms_id=cycle_bms_id,
            )
            save_state(args.state, state)
            save_state(args.synopsis_state, synopsis_state)
        except Exception as exc:
            print(f"[WATCH RETRY ERROR] {type(exc).__name__}: {exc}")
        finally:
            _save_watches(args.checker_watches, watches)
    _send_unresolved_failure_alerts(watches, settings, shared_cache)
    print("\nCycle complete.")


if __name__ == "__main__":
    main()
