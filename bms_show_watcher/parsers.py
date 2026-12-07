"""Parse synopsis booking options, V5 calendars, and showtime sections."""

import re

from .models import DateOption, Show, Variant


def parse_booking_variants(synopsis):
    """Return language -> selectable format variants from the booking CTA.

    Deliberately does not use meta.event.eventLanguage: that list can include
    languages absent from the actual language/format booking selector.
    """
    found = {}
    banner = synopsis.get("bannerWidget", {})
    for cta in banner.get("pageCta", []):
        options = cta.get("meta", {}).get("options", [])
        for option in options:
            language = str(option.get("language", "")).strip()
            if not language:
                continue
            variants = found.setdefault(language, [])
            for item in option.get("formats", []):
                fmt = str(item.get("dimension", "")).strip()
                event = str(item.get("eventCode", "")).strip()
                if not fmt or not event or fmt.casefold() == "select all" or event == "*":
                    continue
                variants.append(Variant(language, fmt, event))
    return {lang: variants for lang, variants in found.items() if variants}


def parse_calendar(data):
    result = {}
    for widget in data.get("data", {}).get("topStickyWidgets", []):
        if widget.get("type") != "horizontal-block-list":
            continue
        for item in widget.get("data", []):
            date_code = str(
                item.get("cta", {}).get("additionalData", {}).get("dateCode")
                or item.get("id", "")
            )
            if not re.fullmatch(r"\d{8}", date_code):
                continue
            style = str(item.get("styleId", ""))
            result[date_code] = DateOption(
                code=date_code,
                style=style,
                selectable=(style in {"date-selected", "date-default"} and bool(item.get("cta"))),
            )
    return result


def _section_format(section):
    value = str(section.get("analytics", {}).get("format", "")).strip()
    if value:
        return value
    parts = []
    for item in section.get("text", []):
        for comp in item.get("components", []):
            text = comp.get("text")
            if text:
                parts.append(str(text))
    return " ".join(parts).strip() or "Unknown"


def _category_summary(showtime):
    sheet = (
        showtime.get("customGestureCTA", {})
        .get("additionalData", {})
        .get("bottomSheetData", {})
    )
    result = []
    for widget in sheet.get("widgets", []):
        data = widget.get("variableData", {})
        if data.get("seatType"):
            result.append({
                "name": data.get("seatType"),
                "availability": data.get("seatAvalibility", ""),
                "price": data.get("seatCost", ""),
            })
    return result


def parse_v5_shows(data, language, variants):
    by_event = {v.event_code: v for v in variants}
    output = []
    for widget in data.get("data", {}).get("showtimeWidgets", []):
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
                    event_code = str(section.get("additionalData", {}).get("eventCode", ""))
                    variant = by_event.get(event_code)
                    # A V5 multi-event response should only contain variants in
                    # the requested language; unknown codes retain the section label.
                    fmt = variant.format if variant else _section_format(section)
                    for item in section.get("showtimes", []):
                        extra = item.get("additionalData", {})
                        analytics = item.get("cta", {}).get("analytics", {})
                        show_date = str(extra.get("showDateCode") or extra.get("dateCode") or "")
                        if not show_date:
                            cutoff = str(extra.get("cutOffDateTime", ""))
                            if re.match(r"^\d{8}", cutoff):
                                show_date = cutoff[:8]
                        output.append(Show(
                            language=language,
                            format=fmt,
                            event_code=event_code,
                            venue_code=str(venue_code),
                            venue=str(venue),
                            session_id=str(extra.get("sessionId") or analytics.get("show_session_id") or ""),
                            date=show_date,
                            time=str(extra.get("showTime") or item.get("title") or ""),
                            time_code=str(extra.get("showTimeCode") or analytics.get("show_time") or ""),
                            cutoff=str(extra.get("cutOffDateTime", "")),
                            availability=str(extra.get("availStatus", "")),
                            screen=str(item.get("screenAttr") or extra.get("attributes") or ""),
                            categories=_category_summary(item),
                        ))
    return output
