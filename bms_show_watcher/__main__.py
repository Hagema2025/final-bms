"""Run one watcher cycle from a JSON watches file."""

import argparse
import copy
import json
import os
import re
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from .config import Settings
from .state_store import load_state, save_state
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
    result["discover_variants"] = bool(result.get("discover_variants", False))
    return result


def _sync_watches(primary_path, checker_path, state):
    """Read bot watches, maintain checker copy, and clear state for deleted watches."""
    primary = _load_watches(primary_path)
    current = _load_watches(checker_path) if Path(checker_path).exists() else {}
    synced = {}
    for uid, watch in primary.items():
        key = str(uid)
        normalized = _normalize_watch(watch)
        previous = current.get(key, {})
        for field in ("variant_threads", "variant_topic_titles", "variant_summary_msg_ids"):
            if field in previous:
                normalized[field] = previous[field]
        synced[key] = normalized
        if key not in current:
            print(f"[SYNC] New watch from bot: {normalized.get('name', key)}")
        elif current[key] != normalized:
            print(f"[SYNC] Updated watch from bot: {normalized.get('name', key)}")
    removed = set(current) - set(synced)
    for uid in removed:
        print(f"[SYNC] Removed watch: {uid}")
        state.pop(str(uid), None)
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
    watches = _sync_watches(args.watches, args.checker_watches, state)
    save_state(args.state, state)
    settings = Settings.from_env()

    print(f"Loaded {len(watches)} watch(es). State: {args.state}")
    for uid, watch in watches.items():
        if str(watch.get("status", "active")).lower() == "closed":
            continue
        print(f"\n=== {watch.get('name', uid)} ===")
        try:
            run_watch(uid, watch, state, settings, synopsis_state)
            save_state(args.state, state)
            save_state(args.synopsis_state, synopsis_state)
        except Exception as exc:
            print(f"[WATCH ERROR] {type(exc).__name__}: {exc}")
        finally:
            _save_watches(args.checker_watches, watches)
    print("\nCycle complete.")


if __name__ == "__main__":
    main()
