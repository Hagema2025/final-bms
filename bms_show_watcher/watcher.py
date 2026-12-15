"""Orchestrates synopsis prefiltering and language/date-specific V5 reads."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import re
from types import SimpleNamespace
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .bms_client import BmsClient
from .models import Variant
from .notifications import (
    ensure_base_topic_title,
    ensure_variant_topic,
    send_autolock_ntfy,
    send_change_batch,
)
from .parsers import parse_booking_variants, parse_calendar, parse_v5_shows
from .regions import REGIONS
from .state_store import (
    ensure_format_state,
    mark_autolock_notified,
    prune_past_shows,
    record_change,
    record_missing_shows,
    was_autolock_notified,
)


def _event_code(url):
    match = re.search(r"ET\d{8,}", str(url), re.IGNORECASE)
    if not match:
        raise ValueError(f"Could not find a BMS event code in {url!r}")
    return match.group(0).upper()


def _clean_list(value):
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple, set)):
        return [str(part).strip() for part in value if str(part).strip()]
    return []


def _dates_from_watch(watch, url):
    dates = watch.get("dates", [])
    if isinstance(dates, dict):
        return [str(d).strip() for d in dates if str(d).strip()]
    values = _clean_list(dates)
    if values:
        return values
    match = re.search(r"/(\d{8})(?:[/?#]|$)", url)
    return [match.group(1)] if match else []


def _time_matches(show, watch):
    date_map = watch.get("date_time_map", {})
    periods = date_map.get(show.date, watch.get("time_period", []))
    periods = [p.lower() for p in _clean_list(periods)]
    if not periods:
        return True
    try:
        time_value = int(show.time_code)
    except (TypeError, ValueError):
        match = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", show.time, re.IGNORECASE)
        if not match:
            return True
        hour, minute, meridiem = int(match.group(1)), int(match.group(2)), match.group(3).upper()
        hour = hour % 12 + (12 if meridiem == "PM" else 0)
        time_value = hour * 100 + minute
    ranges = {
        "midnight": (0, 600), "morning": (600, 1200),
        "afternoon": (1200, 1600), "evening": (1600, 1900), "night": (1900, 2400),
    }
    return any(p in ranges and ranges[p][0] <= time_value < ranges[p][1] for p in periods)


def _venue_matches(show, theatres):
    wanted = [name.casefold() for name in _clean_list(theatres)]
    return not wanted or any(name in show.venue.casefold() for name in wanted)


def _wanted_format(fmt, filters):
    wanted = [value.casefold() for value in _clean_list(filters)]
    return not wanted or any(value in fmt.casefold() for value in wanted)


def _autolock_opted_in(show, watch):
    choices = watch.get("autolock_theatres", {})
    if isinstance(choices, dict):
        opted_in = any(
            bool(enabled) and str(name).casefold() in show.venue.casefold()
            for name, enabled in choices.items()
        )
    else:
        opted_in = any(
            str(name).casefold() in show.venue.casefold()
            for name in _clean_list(choices)
        )
    if not opted_in:
        return False

    screen_filters = watch.get("autolock_screens", {})
    if isinstance(screen_filters, dict):
        for venue_name, allowed_labels in screen_filters.items():
            if str(venue_name).casefold() not in show.venue.casefold():
                continue
            labels = _clean_list(allowed_labels)
            if labels:
                # BMS sometimes puts auditorium features in screenAttr, and
                # sometimes exposes the label as part of the selected format.
                searchable = f"{show.screen} {show.format}".casefold()
                return any(label.casefold() in searchable for label in labels)
    return True


def _autolock_venue_setting(show, watch, field, default=None):
    """Read per-venue or shared ('ALL') autolock settings."""
    settings = watch.get(field, {})
    if not isinstance(settings, dict):
        return settings if settings is not None else default
    venue = str(show.venue or "").strip().casefold()
    for name, value in settings.items():
        if str(name).strip().casefold() == venue:
            return value
    if "ALL" in settings:
        return settings["ALL"]
    return default


def _autolock_seat_count(show, watch):
    field = (
        "autolock_seatcnt"
        if "autolock_seatcnt" in watch
        else "autolock_seatCount"
    )
    value = _autolock_venue_setting(show, watch, field, 2)
    try:
        count = int(value)
    except (TypeError, ValueError):
        return 2
    return count if 1 <= count <= 100 else 2


def _clock_minutes(value, default):
    value = str(value or "").strip()
    if not value:
        return default
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p"):
        try:
            parsed = datetime.strptime(value.upper(), fmt)
            return parsed.hour * 60 + parsed.minute
        except ValueError:
            continue
    return None


def _autolock_time_matches(show, watch):
    """Apply date-specific autolock periods; an omitted date means Skip."""
    field = (
        "autolock_showTiming"
        if "autolock_showTiming" in watch
        else "autolock_showTimings"
    )
    if field not in watch or not watch.get(field):
        # Legacy watches have no separate autolock schedule; use watch times.
        return True
    raw_settings = watch.get(field)
    if not isinstance(raw_settings, dict):
        return True
    venue = str(show.venue or "").strip().casefold()
    venue_windows = next(
        (value for name, value in raw_settings.items()
         if str(name).strip().casefold() == venue),
        raw_settings.get("ALL"),
    )
    if venue_windows is None:
        # No schedule was defined for this venue.
        return True
    if not isinstance(venue_windows, dict):
        return True
    if str(show.date) not in venue_windows:
        # The bot's Skip action removes this date from the saved schedule.
        return False

    periods = venue_windows[str(show.date)]
    if not isinstance(periods, (list, tuple)):
        return False
    if not periods:
        # Empty selection is the bot's Any / All time option.
        return True

    # Also accept an explicit [start, end] clock range if a watch uses that
    # representation instead of the bot's named periods.
    if len(periods) == 2:
        start = _clock_minutes(periods[0], 0)
        end = _clock_minutes(periods[1], 23 * 60 + 59)
        if start is not None and end is not None:
            show_minute = _clock_minutes(show.time, None)
            if show_minute is None:
                return False
            if start <= end:
                return start <= show_minute <= end
            return show_minute >= start or show_minute <= end

    return _time_matches(show, {"date_time_map": {str(show.date): list(periods)}})


def _category_is_available(category):
    status = str(category.get("availability", "")).strip().casefold()
    return status in {"available", "avail", "avl", "filling fast", "almost full"}


def _price_is_budget(value, maximum):
    cleaned = str(value or "").replace(",", "")
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        return False
    price = float(match.group(0))
    return 0 < price <= maximum


def _budget_relevant(show, category_changes, maximum):
    if category_changes:
        return any(
            _price_is_budget(change.get("price"), maximum)
            or _price_is_budget(change.get("old_price"), maximum)
            for change in category_changes
        )
    return any(
        _price_is_budget(category.get("price"), maximum)
        for category in (show or {}).get("categories", [])
    )


def _ntfy_change_trigger(changes, show_changes, category_changes):
    """Standard ntfy covers show/category additions, removals, and time shifts."""
    return (
        any(item.get("type") in {"NEW", "REAPPEARED", "TIME_CHANGED"} for item in show_changes)
        or any(
            item.get("type") in {"NEW", "CATEGORY_REMOVED"}
            for item in category_changes
        )
        or "SHOW_REMOVED" in changes
    )


def _shared_fetch(shared_cache, uid, kind, key, fetch, client=None):
    """Reuse successful API payloads within one runner cycle; never cache misses."""
    bucket = shared_cache.setdefault(kind, {})
    if key in bucket:
        if kind == "v5":
            label = f"V5 {key[-2]} {key[-1] or '(default)'}"
        else:
            label = "synopsis"
        print(f"[CACHE] Reusing successful {label} response for watch {uid}.")
        return bucket[key]
    payload = fetch()
    if payload:
        bucket[key] = payload
    else:
        shared_cache.setdefault("failures", {}).setdefault(str(uid), set()).add(
            (kind, key)
        )
    return payload


def _record_watch_result(shared_cache, uid, kind, status, language=None, date=None, reason=""):
    result = shared_cache.setdefault("results", {}).setdefault(
        str(uid), {"synopsis": None, "v5": {}}
    )
    if kind == "synopsis":
        result["synopsis"] = status
        if reason:
            result["synopsis_error"] = reason
        return
    result["v5"][(str(language or ""), str(date or ""))] = {
        "status": status,
        "language": str(language or ""),
        "date": str(date or ""),
        "reason": reason,
    }


def _time_matches_record(record, watch):
    show = SimpleNamespace(
        date=str(record.get("date", "")),
        time=str(record.get("time", "")),
        time_code=str(record.get("time_code", "")),
    )
    return _time_matches(show, watch)


def _is_show_in_future(show):
    if isinstance(show, dict):
        date_code = str(show.get("date", "")).strip()
        time_text = str(show.get("time", "")).strip().upper()
    else:
        date_code = str(show.date).strip()
        time_text = str(show.time).strip().upper()
    time_text = " ".join(time_text.replace("\xa0", " ").split())
    if not date_code or not time_text:
        return True
    for fmt in ("%Y%m%d %I:%M %p", "%Y%m%d %I:%M%p", "%Y%m%d %H:%M"):
        try:
            show_time = datetime.strptime(f"{date_code} {time_text}", fmt).replace(
                tzinfo=ZoneInfo("Asia/Kolkata")
            )
            return show_time > datetime.now(ZoneInfo("Asia/Kolkata"))
        except ValueError:
            continue
    return True


def _pair_time_changed_sessions(format_state, selected_shows, all_shows, target_date, watch):
    """Carry a saved show to a new session key when one clear time shift is found."""
    saved = format_state.setdefault("shows", {})
    if not selected_shows:
        return
    format_name = selected_shows[0].format
    current_keys = {
        show.key for show in all_shows
        if show.date == target_date and show.format.casefold() == format_name.casefold()
    }

    old_by_location = {}
    for show_key, record in list(saved.items()):
        if record.get("date") != target_date or record.get("removed") or show_key in current_keys:
            continue
        if not _venue_matches(SimpleNamespace(venue=str(record.get("venue", ""))), watch.get("theatre", [])):
            continue
        if not _time_matches_record(record, watch):
            continue
        location = (str(record.get("venue_code", "")), str(record.get("screen", "")).casefold())
        old_by_location.setdefault(location, []).append((show_key, record))

    new_by_location = {}
    for show in selected_shows:
        if show.key in saved:
            continue
        if not _venue_matches(show, watch.get("theatre", [])):
            continue
        location = (show.venue_code, show.screen.casefold())
        new_by_location.setdefault(location, []).append(show)

    for location, old_shows in old_by_location.items():
        new_shows = new_by_location.get(location, [])
        if len(old_shows) != 1 or len(new_shows) != 1:
            continue
        old_key, old_record = old_shows[0]
        new_show = new_shows[0]
        if str(old_record.get("time", "")).strip() == str(new_show.time or "").strip():
            continue
        saved.pop(old_key, None)
        saved[new_show.key] = old_record


def _lang_key(language):
    return language.strip().title()


def _synopsis_summary(synopsis, fetched_at):
    """Keep useful movie and booking-selector fields without the raw API payload."""
    meta_event = synopsis.get("meta", {}).get("event", {})
    banner = synopsis.get("bannerWidget", {})
    options = []
    ctas = banner.get("pageCta", [])
    for cta in ctas:
        cta_meta = cta.get("meta", {})
        for option in cta_meta.get("options", []):
            language = str(option.get("language", "")).strip()
            formats = []
            for item in option.get("formats", []):
                formats.append({
                    "format": str(item.get("dimension", "")).strip(),
                    "event_code": str(item.get("eventCode", "")).strip(),
                    "ref_event_code": str(item.get("refEventCode", "")).strip(),
                    "analytics": item.get("analytics", {}),
                })
            options.append({"language": language, "formats": formats})

    def labels(items):
        return [str(item.get("label", "")).strip() for item in items if item.get("label")]

    return {
        "fetched_at": fetched_at,
        "movie": {
            "event_code": str(meta_event.get("eventCode", "")).strip(),
            "event_group_code": str(meta_event.get("eventGroupCode", "")).strip(),
            "title": str(banner.get("heading") or meta_event.get("eventName") or "").strip(),
            "genre": str(meta_event.get("eventGenre", "")).strip(),
            "censor": str(banner.get("censor") or meta_event.get("eventCensor") or "").strip(),
            "release_date": str(banner.get("releaseDate") or meta_event.get("releaseDate") or "").strip(),
            "duration": str(banner.get("duration", "")).strip(),
            "languages": labels(banner.get("languages", [])),
            "formats": labels(banner.get("resolutions", [])),
        },
        "selector": {
            "title": next((str(cta.get("meta", {}).get("title", "")).strip() for cta in ctas if cta.get("meta", {}).get("options")), ""),
            "subtitle": next((str(cta.get("meta", {}).get("subtitle", "")).strip() for cta in ctas if cta.get("meta", {}).get("options")), ""),
            "options": options,
        },
    }


def run_watch(
    uid, watch, state, settings, synopsis_state=None, shared_cache=None,
    retry_tasks=None,
):
    url = str(watch.get("url", "")).strip()
    base_event = _event_code(url)
    name = str(watch.get("name", base_event))
    watch_state = state.setdefault(str(uid), {})
    watch_state.setdefault("languages", {})
    watch_state.setdefault("_meta", {})
    synopsis_state = synopsis_state if synopsis_state is not None else {}
    shared_cache = shared_cache if shared_cache is not None else {}
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    now_iso = now.isoformat(timespec="seconds")
    preferred_languages = [x.casefold() for x in _clean_list(watch.get("languages"))]
    requested_dates = _dates_from_watch(watch, url)

    parts = [part for part in urlparse(url).path.split("/") if part]
    try:
        region_key = parts[parts.index("movies") + 1].casefold()
    except (ValueError, IndexError):
        region_key = settings.region_slug.casefold()
    region_info = REGIONS.get(region_key)
    if region_info:
        code, slug, latitude, longitude, geohash = region_info
        settings = replace(
            settings,
            region_code=str(watch.get("region_code") or code).upper(),
            region_slug=str(watch.get("region_slug") or slug).lower(),
            latitude=str(watch.get("latitude") or latitude),
            longitude=str(watch.get("longitude") or longitude),
            geohash=str(watch.get("geohash") or geohash),
        )
    else:
        settings = replace(
            settings,
            region_code=str(
                watch.get("region_code")
                or (settings.region_code if region_key == settings.region_slug.casefold() else region_key.upper()[:6])
            ).upper(),
            region_slug=str(watch.get("region_slug") or region_key).lower(),
        )

    if watch_state["_meta"].get("event_code") not in (None, base_event):
        print("[STATE] Base event changed; starting fresh language/format state for this watch.")
        watch_state["languages"] = {}
        watch_state["_meta"] = {}
    watch_state["_meta"].pop("synopsis", None)
    watch_state["_meta"]["event_code"] = base_event

    referer = url or f"https://in.bookmyshow.com/movies/{settings.region_slug}/{base_event}"
    request_context = (
        base_event,
        settings.region_code,
        settings.region_slug,
        settings.latitude,
        settings.longitude,
        settings.geohash,
    )
    client = BmsClient(settings)
    try:
        alert_records = []
        client.warm_page(base_event, referer)
        synopsis_key = request_context
        synopsis = _shared_fetch(
            shared_cache,
            uid,
            "synopsis",
            synopsis_key,
            lambda: client.fetch_synopsis(base_event, referer),
            client=client,
        )
        if synopsis:
            # Reuse the network response across matching watches, but give each
            # watch its own per-UID snapshot for all later parsing and handling.
            synopsis = deepcopy(synopsis)
            shared_cache.setdefault("synopsis_by_watch", {})[str(uid)] = synopsis
        _record_watch_result(
            shared_cache, uid, "synopsis", "success" if synopsis else "failed",
            reason="" if synopsis else client.last_error,
        )
        if not synopsis:
            print(f"[WATCH] Fresh synopsis unavailable; leaving {name} unchanged this cycle.")
            return
        variants_by_language = parse_booking_variants(synopsis)
        synopsis_state[str(uid)] = _synopsis_summary(synopsis, now_iso)
        synopsis_title = synopsis_state[str(uid)]["movie"]["title"] or name
        ensure_base_topic_title(settings, watch, synopsis_title)
        existing_threads = watch.get("variant_threads", {})
        for topic_language, topic_variants in variants_by_language.items():
            for topic_variant in topic_variants:
                if str(topic_variant.event_code) in existing_threads:
                    ensure_variant_topic(
                        settings,
                        watch,
                        topic_variant,
                        settings.region_slug,
                        synopsis_title,
                    )

        available_languages = list(variants_by_language)
        if preferred_languages:
            languages = [
                lang for lang in available_languages
                if lang.casefold() in preferred_languages
            ]
            skipped = [lang for lang in preferred_languages if lang not in {x.casefold() for x in available_languages}]
            if skipped:
                print(f"[SYNOPSIS] Preferred language(s) absent from booking selector; skipped: {', '.join(skipped)}")
        else:
            languages = available_languages
        if not languages:
            print(f"[WATCH] No preferred languages appear in the booking selector for {name}.")
            return

        for language in languages:
            variants = variants_by_language[language]
            language_state = watch_state["languages"].setdefault(_lang_key(language), {"formats": {}})
            language_state.setdefault("formats", {})
            language_key = language.casefold()
            if retry_tasks is not None and not any(
                task_language == language_key for task_language, _task_date in retry_tasks
            ):
                continue
            default_key = (request_context, language_key, "")
            default_data = _shared_fetch(
                shared_cache,
                uid,
                "v5",
                default_key,
                lambda: client.fetch_v5(base_event, language, "", referer),
                client=client,
            )
            if not default_data:
                today_code = int(datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y%m%d"))
                report_dates = []
                for failed_date in requested_dates:
                    if failed_date.isdigit() and int(failed_date) < today_code:
                        _record_watch_result(
                            shared_cache, uid, "v5", "skipped", language,
                            failed_date, "past date",
                        )
                    else:
                        report_dates.append(failed_date)
                for failed_date in report_dates or ([""] if not requested_dates else []):
                    _record_watch_result(
                        shared_cache, uid, "v5", "failed", language,
                        failed_date, client.last_error or "default V5 request failed",
                    )
                continue
            calendar = parse_calendar(default_data)
            default_date = str(default_data.get("data", {}).get("additionalData", {}).get("dateCode", ""))
            if not default_date:
                default_date = next(
                    (code for code, option in calendar.items() if option.style == "date-selected"),
                    "",
                )
            if default_date:
                shared_cache.setdefault("v5", {}).setdefault(
                    (request_context, language_key, default_date), default_data
                )
            target_dates = requested_dates or ([default_date] if default_date else [])
            if not target_dates:
                target_dates = [default_date] if default_date else []

            for target_date in target_dates:
                target_date = str(target_date)
                if retry_tasks is not None and (
                    (language_key, None) not in retry_tasks
                    and (language_key, target_date) not in retry_tasks
                ):
                    continue
                today_code = int(datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y%m%d"))
                if target_date.isdigit() and int(target_date) < today_code:
                    _record_watch_result(
                        shared_cache, uid, "v5", "skipped", language,
                        target_date, "past date",
                    )
                    print(f"[CALENDAR] {language} {target_date}: past date; skipped.")
                    continue
                if target_date == default_date:
                    payload = default_data
                    _record_watch_result(
                        shared_cache, uid, "v5", "success", language, target_date
                    )
                else:
                    date_option = calendar.get(target_date)
                    if not date_option or not date_option.selectable:
                        _record_watch_result(
                            shared_cache, uid, "v5", "skipped", language,
                            target_date, "date is disabled or outside the returned calendar",
                        )
                        print(f"[CALENDAR] {language} {target_date}: disabled or outside returned calendar; skipped.")
                        continue
                    date_key = (request_context, language_key, target_date)
                    payload = _shared_fetch(
                        shared_cache,
                        uid,
                        "v5",
                        date_key,
                        lambda: client.fetch_v5(base_event, language, target_date, referer),
                        client=client,
                    )
                    if not payload:
                        _record_watch_result(
                            shared_cache, uid, "v5", "failed", language,
                            target_date, client.last_error or "date-specific V5 request failed",
                        )
                        continue
                    _record_watch_result(
                        shared_cache, uid, "v5", "success", language, target_date
                    )

                all_shows = parse_v5_shows(payload, language, variants)
                shows = [
                    show for show in all_shows
                    if show.date == target_date
                    and _is_show_in_future(show)
                    and _venue_matches(show, watch.get("theatre", []))
                    and _time_matches(show, watch)
                    and _wanted_format(show.format, watch.get("formats", []))
                ]
                print(f"[V5] {language} {target_date}: {len(shows)} matching show(s).")

                all_shows_by_format = {}
                for show in all_shows:
                    if show.date == target_date:
                        all_shows_by_format.setdefault(show.format, []).append(show)
                format_names = set(language_state["formats"]) | set(all_shows_by_format)
                for format_name in format_names:
                    if not _wanted_format(format_name, watch.get("formats", [])):
                        continue
                    format_state = ensure_format_state(
                        state, uid, _lang_key(language), format_name, target_date
                    )
                    prune_past_shows(format_state, target_date, _is_show_in_future)
                    _pair_time_changed_sessions(
                        format_state,
                        all_shows_by_format.get(format_name, []),
                        all_shows,
                        target_date,
                        watch,
                    )

                for show in shows:
                    event_key = str(show.event_code)
                    format_state = ensure_format_state(
                        state, uid, _lang_key(language), show.format, show.date
                    )
                    changes, record, category_changes, show_changes = record_change(format_state, show, now_iso)
                    if changes:
                        print(f"[{'+'.join(changes)}] {language} {show.format} | {show.venue} | {target_date} {show.time} | session={show.session_id}")
                        pending = record.setdefault("pending_alerts", [])
                        pending_channels = []
                        if (
                            settings.ntfy_url
                            and settings.ntfy_topic
                            and _ntfy_change_trigger(changes, show_changes, category_changes)
                        ):
                            pending_channels.append("ntfy")
                        if settings.telegram_bot_token and settings.telegram_chat_id:
                            pending_channels.append("telegram")
                        if pending_channels:
                            pending.append({
                                "changes": changes,
                                "show": show.to_dict(),
                                "category_changes": category_changes,
                                "show_changes": show_changes,
                                "budget_relevant": _budget_relevant(
                                    show.to_dict(), category_changes, settings.budget_max_price
                                ),
                                "channels": pending_channels,
                            })

                    if (
                        _autolock_opted_in(show, watch)
                        and _autolock_time_matches(show, watch)
                    ):
                        seat_url = (
                            f"https://in.bookmyshow.com/movies/{settings.region_slug}/seat-layout/"
                            f"{show.event_code}/{show.venue_code}/{show.session_id}/{show.date}"
                        )
                        pending_categories = [
                            category for category in record.get("categories", [])
                            if (
                                _category_is_available(category)
                                and not was_autolock_notified(category)
                            )
                        ]
                        if pending_categories and send_autolock_ntfy(
                            settings,
                            name,
                            show,
                            seat_url,
                            category_names=[
                                str(category.get("name", ""))
                                for category in pending_categories
                            ],
                            seat_count=_autolock_seat_count(show, watch),
                        ):
                            for category in pending_categories:
                                mark_autolock_notified(category)

                alert_channels = []
                if settings.ntfy_url and settings.ntfy_topic:
                    alert_channels.append("ntfy")
                if settings.telegram_bot_token and settings.telegram_chat_id:
                    alert_channels.append("telegram")
                for format_name in format_names:
                    if not _wanted_format(format_name, watch.get("formats", [])):
                        continue
                    format_state = ensure_format_state(
                        state, uid, _lang_key(language), format_name, target_date
                    )
                    current_keys = {
                        show.key for show in all_shows
                        if show.date == target_date and show.format.casefold() == format_name.casefold()
                    }
                    missing_events = record_missing_shows(
                        format_state,
                        target_date,
                        current_keys,
                        now_iso,
                        alert_channels,
                        should_track=lambda record: (
                            _venue_matches(
                                SimpleNamespace(venue=str(record.get("venue", ""))),
                                watch.get("theatre", []),
                            )
                            and _time_matches_record(record, watch)
                        ),
                    )
                    for record, pending_event in missing_events:
                        pending_event["budget_relevant"] = _budget_relevant(
                            pending_event.get("show", {}),
                            pending_event.get("category_changes", []),
                            settings.budget_max_price,
                        )
                        alert_records.append((record, pending_event))

        # Include retained alerts whose previous delivery failed, including removals.
        for language_state in watch_state["languages"].values():
            for format_state in language_state.get("formats", {}).values():
                for date_state in format_state.get("dates", {}).values():
                    for record in date_state.get("shows", {}).values():
                        for pending_event in record.get("pending_alerts", []):
                            if (
                                "ntfy" in pending_event.get("channels", [])
                                and not _ntfy_change_trigger(
                                    pending_event.get("changes", []),
                                    pending_event.get("show_changes", []),
                                    pending_event.get("category_changes", []),
                                )
                            ):
                                pending_event["channels"].remove("ntfy")
                            pending_event["budget_relevant"] = _budget_relevant(
                                pending_event.get("show", {}),
                                pending_event.get("category_changes", []),
                                settings.budget_max_price,
                            )
                            alert_records.append((record, pending_event))

        # Batch all pending alerts for this watch to avoid Telegram flood limits.
        unique_pending = {}
        for record, pending_event in alert_records:
            key = (id(record), id(pending_event))
            unique_pending[key] = (record, pending_event)
        if unique_pending:
            pending_items = list(unique_pending.values())
            ntfy_items = [item for item in pending_items if "ntfy" in item[1].get("channels", [])]
            if ntfy_items:
                delivered = send_change_batch(
                    settings,
                    watch,
                    [item[1] for item in ntfy_items],
                    channels={"ntfy"},
                    movie_title=synopsis_title,
                )
                if "ntfy" in delivered:
                    for _record, pending_event in ntfy_items:
                        pending_event["channels"].remove("ntfy")

            telegram_by_thread = {}
            for _record, pending_event in pending_items:
                if "telegram" not in pending_event.get("channels", []):
                    continue
                show_data = pending_event["show"]
                event_key = str(show_data.get("event_code", ""))
                thread_id = ensure_variant_topic(
                    settings,
                    watch,
                    Variant(
                        show_data.get("language", ""),
                        show_data.get("format", ""),
                        event_key,
                    ),
                    settings.region_slug,
                    synopsis_title,
                )
                if thread_id:
                    telegram_by_thread.setdefault(thread_id, []).append((_record, pending_event))

            for thread_id, items in telegram_by_thread.items():
                delivered = send_change_batch(
                    settings,
                    watch,
                    [item[1] for item in items],
                    channels={"telegram"},
                    telegram_thread_id=thread_id,
                    movie_title=synopsis_title,
                    telegram_silent=(
                        bool(watch.get("budget_only"))
                        and not any(item[1].get("budget_relevant") for item in items)
                    ),
                )
                if "telegram" in delivered:
                    for _record, pending_event in items:
                        pending_event["channels"].remove("telegram")

            for record, pending_event in pending_items:
                if not pending_event["channels"]:
                    record["pending_alerts"].remove(pending_event)
    finally:
        client.close()
