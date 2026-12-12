"""Fetch BMS showtimes and inspect the screen-related fields returned by V5."""

import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from bms_show_watcher.bms_client import BmsClient
from bms_show_watcher.config import Settings
from bms_show_watcher.parsers import parse_booking_variants, parse_calendar


def event_code_from_url(value):
    match = re.search(r"ET\d{8,}", value, re.IGNORECASE)
    if not match:
        raise ValueError("The link must contain a BookMyShow event code (ET followed by digits).")
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if host != "bookmyshow.com" and not host.endswith(".bookmyshow.com"):
        raise ValueError("Please paste a BookMyShow movie link.")
    return match.group(0).upper()


def show_rows(payload, language, variants, date_filter):
    formats = {variant.event_code: variant.format for variant in variants}
    data = payload.get("data", {})
    for widget in data.get("showtimeWidgets", []):
        if widget.get("type") != "groupList":
            continue
        for group in widget.get("data", []):
            if group.get("type") != "venueGroup":
                continue
            for card in group.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                venue_data = card.get("additionalData", {})
                venue = venue_data.get("venueName", card.get("id", "Unknown venue"))
                venue_code = venue_data.get("venueCode", card.get("id", ""))
                for section in card.get("showtimesSections", []):
                    extra_section = section.get("additionalData", {})
                    code = str(extra_section.get("eventCode", ""))
                    fmt = formats.get(code, section.get("analytics", {}).get("format", "Unknown"))
                    for item in section.get("showtimes", []):
                        extra = item.get("additionalData", {})
                        show_date = str(
                            extra.get("showDateCode")
                            or extra.get("dateCode")
                            or ""
                        )
                        if not show_date:
                            cutoff = str(extra.get("cutOffDateTime", ""))
                            if re.match(r"^\d{8}", cutoff):
                                show_date = cutoff[:8]
                        if date_filter and show_date != date_filter:
                            continue
                        analytics = item.get("cta", {}).get("analytics", {})
                        yield {
                            "language": language,
                            "format": fmt,
                            "event_code": code,
                            "venue": venue,
                            "venue_code": venue_code,
                            "date": show_date,
                            "time": extra.get("showTime") or item.get("title", ""),
                            "session_id": extra.get("sessionId") or analytics.get("show_session_id", ""),
                            "screenAttr": item.get("screenAttr"),
                            "attributes": extra.get("attributes"),
                        }


def save_response(event_code, language, date_code, payload):
    output_dir = Path("docs/raw_v5_responses")
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_language = re.sub(r"[^A-Za-z0-9_-]+", "_", language).strip("_") or "unknown"
    date_part = date_code or "default"
    path = output_dir / f"{event_code}_{safe_language}_{date_part}_{stamp}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main():
    print("BookMyShow V5 screen-field inspector")
    url = input("Paste the BookMyShow movie link: ").strip()
    event_code = event_code_from_url(url)
    date_code = input("Date code to inspect (YYYYMMDD; Enter for default date): ").strip()
    if date_code and not re.fullmatch(r"\d{8}", date_code):
        raise ValueError("Date code must be eight digits in YYYYMMDD format.")

    settings = Settings.from_env()
    client = BmsClient(settings)
    try:
        referer = client.warm_page(event_code, url)
        synopsis = client.fetch_synopsis(event_code, referer)
        if not synopsis:
            print(f"Synopsis could not be fetched: {client.last_error or 'no response'}")
            return

        variants_by_language = parse_booking_variants(synopsis)
        if not variants_by_language:
            print("No selectable language/format options were found in the synopsis response.")
            return

        for language, variants in variants_by_language.items():
            print(f"\n=== {language} ===")
            default_payload = client.fetch_v5(event_code, language, "", referer)
            if not default_payload:
                print(f"V5 request failed: {client.last_error or 'no response'}")
                continue
            calendar = parse_calendar(default_payload)
            default_date = str(
                default_payload.get("data", {}).get("additionalData", {}).get("dateCode", "")
            )
            if not default_date:
                default_date = next(
                    (code for code, option in calendar.items() if option.style == "date-selected"),
                    "",
                )

            target_date = date_code or default_date
            payload = default_payload
            if target_date and target_date != default_date:
                option = calendar.get(target_date)
                if not option or not option.selectable:
                    print(f"{target_date} is disabled or absent from the returned date calendar.")
                    continue
                payload = client.fetch_v5(event_code, language, target_date, referer)
                if not payload:
                    print(f"V5 {target_date} request failed: {client.last_error or 'no response'}")
                    continue

            path = save_response(event_code, language, target_date, payload)
            print(f"Raw V5 response saved to: {path}")
            rows = list(show_rows(payload, language, variants, target_date))
            print(f"Show rows returned: {len(rows)}")
            if not rows:
                print("No show rows were returned for this date.")
                continue
            for row in rows:
                print(
                    f"{row['date'] or target_date or 'date n/a'} | {row['time']} | "
                    f"{row['venue']} ({row['venue_code']}) | {row['format']} | "
                    f"session={row['session_id']} | screenAttr={row['screenAttr']!r} | "
                    f"attributes={row['attributes']!r}"
                )
    finally:
        client.close()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyboardInterrupt) as exc:
        print(f"Stopped: {exc}")
