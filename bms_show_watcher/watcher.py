"""Orchestrates synopsis prefiltering and language/date-specific V5 reads."""

from dataclasses import replace
from datetime import datetime
import re
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .bms_client import BmsClient
from .models import Variant
from .notifications import ensure_variant_topic, send_autolock_ntfy, send_change_batch
from .parsers import parse_booking_variants, parse_calendar, parse_v5_shows
from .regions import REGIONS
from .state_store import (
    ensure_format_state,
    mark_autolock_notified,
    record_change,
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
        return any(bool(enabled) and str(name).casefold() in show.venue.casefold() for name, enabled in choices.items())
    return any(str(name).casefold() in show.venue.casefold() for name in _clean_list(choices))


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


def run_watch(uid, watch, state, settings, synopsis_state=None):
    url = str(watch.get("url", "")).strip()
    base_event = _event_code(url)
    name = str(watch.get("name", base_event))
    watch_state = state.setdefault(str(uid), {})
    watch_state.setdefault("languages", {})
    watch_state.setdefault("_meta", {})
    synopsis_state = synopsis_state if synopsis_state is not None else {}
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
    client = BmsClient(settings)
    try:
        alert_records = []
        client.warm_page(base_event, referer)
        synopsis = client.fetch_synopsis(base_event, referer)
        if not synopsis:
            print(f"[WATCH] Fresh synopsis unavailable; leaving {name} unchanged this cycle.")
            return
        variants_by_language = parse_booking_variants(synopsis)
        synopsis_state[str(uid)] = _synopsis_summary(synopsis, now_iso)
        synopsis_title = synopsis_state[str(uid)]["movie"]["title"] or name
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
            default_data = client.fetch_v5(base_event, language, "", referer)
            if not default_data:
                continue
            calendar = parse_calendar(default_data)
            default_date = str(default_data.get("data", {}).get("additionalData", {}).get("dateCode", ""))
            if not default_date:
                default_date = next(
                    (code for code, option in calendar.items() if option.style == "date-selected"),
                    "",
                )
            target_dates = requested_dates or ([default_date] if default_date else [])
            if not target_dates:
                target_dates = [default_date] if default_date else []

            for target_date in target_dates:
                target_date = str(target_date)
                if target_date == default_date:
                    payload = default_data
                else:
                    date_option = calendar.get(target_date)
                    if not date_option or not date_option.selectable:
                        print(f"[CALENDAR] {language} {target_date}: disabled or outside returned calendar; skipped.")
                        continue
                    payload = client.fetch_v5(base_event, language, target_date, referer)
                    if not payload:
                        continue

                shows = parse_v5_shows(payload, language, variants)
                shows = [
                    show for show in shows
                    if show.date == target_date
                    and _venue_matches(show, watch.get("theatre", []))
                    and _time_matches(show, watch)
                    and _wanted_format(show.format, watch.get("formats", []))
                ]
                print(f"[V5] {language} {target_date}: {len(shows)} matching show(s).")

                for show in shows:
                    event_key = str(show.event_code)
                    format_state = ensure_format_state(state, uid, _lang_key(language), show.format)
                    changes, record, category_changes = record_change(format_state, show, now_iso)
                    if changes:
                        print(f"[{'+'.join(changes)}] {language} {show.format} | {show.venue} | {target_date} {show.time} | session={show.session_id}")
                        pending = record.setdefault("pending_alerts", [])
                        pending_channels = []
                        if settings.ntfy_url and settings.ntfy_topic:
                            pending_channels.append("ntfy")
                        if settings.telegram_bot_token and settings.telegram_chat_id:
                            pending_channels.append("telegram")
                        if pending_channels:
                            pending.append({
                                "changes": changes,
                                "show": show.to_dict(),
                                "category_changes": category_changes,
                                "channels": pending_channels,
                            })

                    for pending_event in record.get("pending_alerts", []):
                        alert_records.append((record, pending_event))
                    if _autolock_opted_in(show, watch) and not was_autolock_notified(format_state, show.key):
                        seat_url = (
                            f"https://in.bookmyshow.com/movies/{settings.region_slug}/seat-layout/"
                            f"{show.event_code}/{show.venue_code}/{show.session_id}/{show.date}"
                        )
                        if send_autolock_ntfy(settings, name, show, seat_url):
                            mark_autolock_notified(format_state, show.key)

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
                )
                if "telegram" in delivered:
                    for _record, pending_event in items:
                        pending_event["channels"].remove("telegram")

            for record, pending_event in pending_items:
                if not pending_event["channels"]:
                    record["pending_alerts"].remove(pending_event)
    finally:
        client.close()
