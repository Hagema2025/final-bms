"""ntfy delivery helpers."""

import re
import time
from datetime import datetime
from html import escape, unescape
from zoneinfo import ZoneInfo

from curl_cffi import requests


ALERT_SEPARATOR = "╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌ ╌"
TELEGRAM_CHUNK_LIMIT = 3500
CATEGORY_CHANGE_ORDER = ("NEW", "RESTOCKED", "STATUS", "PRICE_DROP", "PRICE_INCREASE", "PRICE")
AUTOLOCK_NTFY_MIN_GAP_SECONDS = .5
_last_autolock_ntfy_started = 0.0


def _movie_title(watch, title=None):
    if title:
        return str(title).strip()
    name = re.sub(r"_\d{10,}$", "", str(watch.get("name", "BMS show")))
    name = name.replace("_", " ")
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).strip()


def _price_number(value):
    try:
        return float(str(value).replace(",", "").replace("₹", "").strip())
    except (TypeError, ValueError):
        return 0.0


def _money(value):
    number = _price_number(value)
    if value in (None, ""):
        return "Price n/a"
    return f"₹{round(number):,}"


def _status(value):
    raw = str(value or "").strip()
    upper = raw.upper()
    if upper in {"AVAILABLE"}:
        return "AVL", "🟢"
    if upper in {"FILLING FAST"}:
        return "FAST", "🟡"
    if upper in {"ALMOST FULL"}:
        return "FEW", "🟠"
    if upper in {"SOLD OUT"}:
        return "SOLD", "🔴"
    return (raw.upper() or "UNKNOWN"), "⚪"


def _date_label(code):
    try:
        return datetime.strptime(code, "%Y%m%d").strftime("%A, %d %B %Y").upper()
    except ValueError:
        return code or "DATE UNKNOWN"


def _time_sort_key(value):
    match = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", str(value), re.IGNORECASE)
    if not match:
        return 24 * 60
    hour, minute = int(match.group(1)), int(match.group(2))
    hour = hour % 12 + (12 if match.group(3).upper() == "PM" else 0)
    return hour * 60 + minute


def _header(movie_name, variant_label, events):
    action_types = sorted({
        str(change).upper().replace("_", "")
        for event in events
        for change in event.get("changes", [])
    })
    movie_tag = re.sub(r"[^A-Za-z0-9]", "", movie_name.title()) or "BMS"
    tags = " ".join([f"#{movie_tag}"] + [f"#{kind}" for kind in action_types])
    now_text = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b, %I:%M %p IST")
    return [
        "🚨 <b>BMS Ticket Alert!</b>",
        f"🎬 <b>{escape(movie_name)}</b>  🗣️ <b>{escape(variant_label)}</b>",
        f"🏷 {escape(tags)}",
        f"🕒 <i>{escape(now_text)}</i>",
    ]


def _category_change_map(event):
    result = {}
    for change in event.get("category_changes", []):
        result.setdefault(str(change.get("name", "")).casefold(), []).append(change)
    return result


def _category_line(category, changes):
    category_name = escape(str(category.get("name", "Seat category")))
    price = _money(category.get("price", ""))
    status_name, status_icon = _status(category.get("availability", ""))
    change_map = {item.get("type", "").upper(): item for item in changes}
    price_change = next(
        (change_map[kind] for kind in CATEGORY_CHANGE_ORDER[3:] if kind in change_map),
        None,
    )
    status_change = next(
        (change_map[kind] for kind in CATEGORY_CHANGE_ORDER[1:3] if kind in change_map),
        None,
    )
    new_category = change_map.get("NEW")
    removed_category = change_map.get("CATEGORY_REMOVED")
    removed_show = change_map.get("SHOW_REMOVED")

    if removed_category or removed_show:
        old_price = _money((removed_category or removed_show).get("old_price", ""))
        old_status, old_icon = _status((removed_category or removed_show).get("old_status", ""))
        detail = f"<s>{escape(old_price)}</s> [{old_status}{old_icon}]"
        return f" └🎟️<b>{category_name}</b> ❌\n   <code>{detail}</code>"

    icon = ""
    detail = f"<b>{escape(price)}</b> [{status_name}{status_icon}]"
    if new_category:
        icon = "🆕"
    if price_change:
        old_price = escape(_money(price_change.get("old_price", "")))
        price = escape(price)
        detail = f"<s>{old_price}</s>➔<b>{price}</b> [{status_name}{status_icon}]"
        icon = "📉" if _price_number(price_change.get("price")) < _price_number(price_change.get("old_price")) else "📈"
    if status_change:
        old_status, old_icon = _status(status_change.get("old_status", ""))
        transition = f"[{old_status}{old_icon}➔{status_name}{status_icon}]"
        if price_change:
            detail = f"<s>{escape(_money(price_change.get('old_price', '')))}</s>➔<b>{escape(price)}</b> {transition}"
            icon = ("📉" if _price_number(price_change.get("price")) < _price_number(price_change.get("old_price")) else "📈") + "🔄"
        else:
            detail = f"<b>{escape(price)}</b> {transition}"
            icon = "🔄"

    return f" └🎟️<b>{category_name}</b> {icon}\n   <code>{detail}</code>"


def _show_block(event):
    show = event["show"]
    lines = []
    is_removed = "SHOW_REMOVED" in event.get("changes", [])
    time_change = next(
        (item for item in event.get("show_changes", []) if item.get("type") == "TIME_CHANGED"),
        None,
    )
    venue_code = str(show.get("venue_code", ""))
    session_id = str(show.get("session_id", ""))
    time_text = escape(str(show.get("time", "Time unknown")))
    if venue_code and session_id and not is_removed:
        url = f"https://in.bookmyshow.com/booktickets/{venue_code}/{session_id}"
        time_text = f'<a href="{escape(url, quote=True)}"><b>{time_text}</b></a>'
    if is_removed:
        time_text = f"<s>{time_text}</s>"
    elif time_change:
        old_time = escape(str(time_change.get("old_time", "")))
        time_text = f"<s>{old_time}</s>➔{time_text}"

    screen = str(show.get("screen", "")).strip() or "NORM"
    if len(screen) > 15:
        screen = screen[:12] + "..."
    show_marker = "❌" if is_removed else ""
    if not show_marker and any(item.get("type") == "NEW" for item in event.get("show_changes", [])):
        show_marker = "🆕"
    if not show_marker and any(item.get("type") == "REAPPEARED" for item in event.get("show_changes", [])):
        show_marker = "🔁"
    lines.append(f"🕒{time_text} [{escape(screen)}] {show_marker}".rstrip())

    categories = show.get("categories", [])
    changes_by_category = _category_change_map(event)
    has_removed_categories = any(
        item.get("type") == "CATEGORY_REMOVED"
        for item in event.get("category_changes", [])
    )
    if not categories and not has_removed_categories:
        lines.append(" └🎟️ <i>Category details unavailable</i>")
        return "\n".join(lines)

    current_category_names = {str(item.get("name", "")).casefold() for item in categories}
    for category in sorted(
        categories,
        key=lambda item: (-_price_number(item.get("price", "")), str(item.get("name", "")).casefold()),
    ):
        category_changes = changes_by_category.get(str(category.get("name", "")).casefold(), [])
        if is_removed or any(item.get("type") == "NEW" for item in event.get("show_changes", [])):
            category_changes = []
        lines.append(_category_line(category, category_changes))
    for removed in event.get("category_changes", []):
        if removed.get("type") != "CATEGORY_REMOVED":
            continue
        if str(removed.get("name", "")).casefold() in current_category_names:
            continue
        old_category = {
            "name": removed.get("name", "Seat category"),
            "price": removed.get("old_price", ""),
            "availability": removed.get("old_status", ""),
        }
        lines.append(_category_line(old_category, [removed]))
    return "\n".join(lines)


def _render_show_blocks(events):
    grouped = {}
    for event in events:
        show = event["show"]
        key = (
            str(show.get("date", "")),
            str(show.get("venue", "Unknown cinema")),
            str(show.get("time", "")),
            str(show.get("session_id", "")),
        )
        grouped[key] = event

    blocks = []
    dates = sorted({key[0] for key in grouped})
    for date in dates:
        blocks.append(f"{ALERT_SEPARATOR}\n📅 <b>{escape(_date_label(date))}</b>\n{ALERT_SEPARATOR}")
        venues = sorted({key[1] for key in grouped if key[0] == date}, key=str.casefold)
        for venue in venues:
            blocks.append(f"🏢 <b>{escape(venue)}</b>")
            keys = sorted(
                (key for key in grouped if key[0] == date and key[1] == venue),
                key=lambda item: (_time_sort_key(item[2]), item[2], item[3]),
            )
            for index, key in enumerate(keys):
                if index:
                    blocks.append("")
                blocks.append(_show_block(grouped[key]))
    return blocks


def _message_chunks(header, blocks):
    header_text = "\n".join(header)
    chunks = []
    current = header_text
    for block in blocks:
        addition = ("\n" if current else "") + block
        if len(current) + len(addition) > TELEGRAM_CHUNK_LIMIT and current != header_text:
            chunks.append(current)
            current = ""
            addition = block
        current += addition
    if current:
        chunks.append(current)
    return chunks


def _send_ntfy(settings, title, chunks):
    if not settings.ntfy_url or not settings.ntfy_topic:
        return False
    plain_text = "\n".join(unescape(re.sub(r"<[^>]+>", "", chunk)) for chunk in chunks)
    try:
        response = requests.post(
            f"{settings.ntfy_url}/{settings.ntfy_topic}",
            data=plain_text.encode("utf-8"),
            headers={"Title": title[:250], "Priority": "high"},
            timeout=15,
        )
        if response.status_code in (200, 201):
            return True
        print(f"[NTFY] Batch alert failed: HTTP {response.status_code}")
    except requests.RequestException as exc:
        print(f"[NTFY] Batch alert error: {exc}")
    return False


def _send_telegram(settings, chunks, thread_id, event_count, silent=False):
    if not (settings.telegram_bot_token and settings.telegram_chat_id and thread_id):
        return False
    for index, chunk in enumerate(chunks):
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                json={
                    "chat_id": settings.telegram_chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "disable_notification": bool(silent),
                    "message_thread_id": thread_id,
                },
                timeout=15,
            )
            if response.status_code == 200:
                if index + 1 < len(chunks):
                    time.sleep(1.1)
                continue
            if response.status_code == 429:
                try:
                    retry_after = response.json().get("parameters", {}).get("retry_after")
                except (ValueError, AttributeError):
                    retry_after = None
                suffix = f"; retry_after={retry_after}s" if retry_after else ""
                print(f"[TELEGRAM] Grouped alert rate limited{suffix}; queued for next run.")
            else:
                print(f"[TELEGRAM] Grouped alert failed: HTTP {response.status_code}")
            return False
        except requests.RequestException as exc:
            print(f"[TELEGRAM] Grouped alert error: {exc}")
            return False
    print(f"[TELEGRAM] Sent grouped {event_count}-show alert to variant thread {thread_id}.")
    return True


def send_change_batch(
    settings, watch, events, channels, telegram_thread_id=None, movie_title=None,
    telegram_silent=False,
):
    """Format one compact date/venue/show alert and send it to requested channels."""
    if not events:
        return set()
    movie_name = _movie_title(watch, movie_title)
    first_show = events[0]["show"]
    variant_label = f"{first_show.get('language', '')} {first_show.get('format', '')}".strip()
    title = f"BMS Ticket Alert | {movie_name} | {variant_label}"
    header = _header(movie_name, variant_label, events)
    chunks = _message_chunks(header, _render_show_blocks(events))

    delivered = set()
    if "ntfy" in channels and _send_ntfy(settings, title, chunks):
        delivered.add("ntfy")
    if "telegram" in channels and _send_telegram(
        settings, chunks, telegram_thread_id, len(events), silent=telegram_silent
    ):
        delivered.add("telegram")
    return delivered


def _telegram_call(settings, method, payload):
    response = requests.post(
        f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}",
        json=payload,
        timeout=15,
    )
    try:
        result = response.json()
    except ValueError:
        result = {}
    if not response.ok or not result.get("ok"):
        description = result.get("description", response.text[:300])
        print(f"[TELEGRAM] {method} failed: HTTP {response.status_code} {description}")
        return None
    return result.get("result")


def send_watch_expiry_alert(settings, watch, uid, movie_title=None):
    """Send expiry to the base topic and link to it from variant topics."""
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return False
    watch_name = str(watch.get("name", movie_title or f"Watch_{uid}"))
    payload = {
        "chat_id": settings.telegram_chat_id,
        "text": (
            "⏰ <b>Tracker Expired!</b>\n\n"
            f"All the configured dates for <code>{escape(watch_name)}</code> "
            "are now in the past.\nSo now the tracker is stopped."
        ),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [[{
                "text": "Delete Topic",
                "callback_data": f"confirmstopperm_{uid}",
            }]]
        },
    }
    thread_id = watch.get("message_thread_id")
    if thread_id:
        payload["message_thread_id"] = thread_id
    base_message = _telegram_call(settings, "sendMessage", payload)
    if not isinstance(base_message, dict) or not base_message.get("message_id"):
        return False

    base_message_link = _message_link(
        settings.telegram_chat_id,
        thread_id,
        base_message["message_id"],
    )
    variant_thread_ids = {}
    for value in watch.get("variant_threads", {}).values():
        if value and str(value) != str(thread_id or ""):
            variant_thread_ids.setdefault(str(value), value)
    variant_payload_base = {
        "chat_id": settings.telegram_chat_id,
        "text": (
            "⏰ <b>Tracker Expired!</b>\n\n"
            f"All the configured dates for <code>{escape(watch_name)}</code> "
            "are now in the past.\nThis variant tracker has stopped."
        ),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for variant_key in sorted(variant_thread_ids):
        _telegram_call(settings, "sendMessage", {
            **variant_payload_base,
            "message_thread_id": variant_thread_ids[variant_key],
            "reply_markup": {
                "inline_keyboard": [[{
                    "text": "View Base Expiry Alert",
                    "url": base_message_link,
                }]]
            },
        })
    return True


def delete_watch_topics(settings, watch):
    """Delete the base and variant forum topics for a retained closed watch."""
    thread_ids = {
        str(thread_id)
        for thread_id in [
            watch.get("message_thread_id"),
            *watch.get("variant_threads", {}).values(),
        ]
        if thread_id
    }
    if not thread_ids:
        return True
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return False
    success = True
    for thread_id in thread_ids:
        result = _telegram_call(settings, "deleteForumTopic", {
            "chat_id": settings.telegram_chat_id,
            "message_thread_id": thread_id,
        })
        success = success and result is not None
    return success


def _message_link(chat_id, thread_id, message_id=None):
    chat = str(chat_id).strip()
    if chat.startswith("-100"):
        chat = chat[4:]
    elif chat.startswith("-"):
        chat = chat[1:]
    if message_id:
        if not thread_id:
            return f"https://t.me/c/{chat}/{message_id}"
        return f"https://t.me/c/{chat}/{thread_id}/{message_id}"
    return f"https://t.me/c/{chat}/{thread_id}"


def _update_base_status(settings, watch, base_thread_id):
    status_id = watch.get("status_msg_id")
    if not status_id or not settings.telegram_bot_token or not settings.telegram_chat_id:
        return
    titles = watch.setdefault("variant_topic_titles", {})
    summaries = watch.setdefault("variant_summary_msg_ids", {})
    lines = ["🟢 <b>Live Status:</b> <code>Operational (Monitoring...)</code>"]
    links = []
    for event_code, thread_id in watch.setdefault("variant_threads", {}).items():
        if not thread_id or str(thread_id) == str(base_thread_id):
            continue
        title = titles.get(str(event_code), f"Variant {event_code}")
        message_id = summaries.get(str(event_code))
        href = _message_link(settings.telegram_chat_id, thread_id, message_id)
        links.append(f'• <a href="{href}">{escape(str(title))}</a>')
    if links:
        lines.extend(["", "🧵 <b>Active Variant Threads:</b>", *links])
    _telegram_call(settings, "editMessageText", {
        "chat_id": settings.telegram_chat_id,
        "message_id": status_id,
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })


def ensure_base_topic_title(settings, watch, movie_title=None):
    """Rename the watch's existing base forum topic to the synopsis title."""
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return None
    thread_id = watch.get("message_thread_id")
    if not thread_id:
        return None
    topic_title = str(movie_title or watch.get("name", "Movie")).strip()[:128]
    if not topic_title or watch.get("base_topic_title") == topic_title:
        return thread_id
    updated = _telegram_call(settings, "editForumTopic", {
        "chat_id": settings.telegram_chat_id,
        "message_thread_id": thread_id,
        "name": topic_title,
    })
    if updated is not None:
        watch["base_topic_title"] = topic_title
        print(f"[TELEGRAM] Renamed watch topic to {topic_title}.")
    return thread_id


def ensure_variant_topic(settings, watch, variant, region_slug, movie_title=None):
    """Reuse or create a forum topic for this event-code variant and pin its intro."""
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return None
    threads = watch.setdefault("variant_threads", {})
    key = str(variant.event_code)
    existing = threads.get(key)
    movie_title = str(movie_title or watch.get("name", "Movie")).split("_")[0].strip()
    topic_title = f"{movie_title} ({variant.language} {variant.format})"[:128]
    if existing:
        titles = watch.setdefault("variant_topic_titles", {})
        if titles.get(key) != topic_title:
            updated = _telegram_call(settings, "editForumTopic", {
                "chat_id": settings.telegram_chat_id,
                "message_thread_id": existing,
                "name": topic_title,
            })
            if updated is not None:
                titles[key] = topic_title
                print(f"[TELEGRAM] Renamed variant topic to {topic_title}.")
        return existing

    created = _telegram_call(settings, "createForumTopic", {
        "chat_id": settings.telegram_chat_id,
        "name": topic_title,
    })
    if not created or not created.get("message_thread_id"):
        return None

    thread_id = created["message_thread_id"]
    threads[key] = thread_id
    watch.setdefault("variant_topic_titles", {})[key] = topic_title
    base_thread = watch.get("message_thread_id")
    summary_id = watch.get("summary_msg_id")
    if base_thread and summary_id:
        origin = _message_link(settings.telegram_chat_id, base_thread, summary_id)
        origin_line = f'🔗 <b>Origin:</b> <a href="{origin}">View Base Watch Summary</a>'
    else:
        origin_line = f"🔗 <b>Origin:</b> {escape(movie_title)}"
    bms_url = f"https://in.bookmyshow.com/movies/{region_slug}/buytickets/{variant.event_code}"
    text = (
        "🎉 <b>Variant Tracker Auto-Created</b>\n\n"
        f'🎬 <b>Variant:</b> <a href="{bms_url}"><b>{escape(topic_title)}</b></a>\n'
        f"🆔 <b>Event Code:</b> <code>{escape(key)}</code>\n"
        f"{origin_line}\n\n"
        "🔔 <i>Automated alerts for this variant will appear in this topic.</i>"
    )
    intro = _telegram_call(settings, "sendMessage", {
        "chat_id": settings.telegram_chat_id,
        "message_thread_id": thread_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    })
    if intro and intro.get("message_id"):
        msg_id = intro["message_id"]
        watch.setdefault("variant_summary_msg_ids", {})[key] = msg_id
        _telegram_call(settings, "pinChatMessage", {
            "chat_id": settings.telegram_chat_id,
            "message_id": msg_id,
            "disable_notification": True,
        })
    _update_base_status(settings, watch, base_thread)
    print(f"[TELEGRAM] Created variant topic {topic_title} (thread {thread_id}).")
    return thread_id


def send_autolock_ntfy(settings, title, show, seat_url, category_names=None, seat_count=2):
    global _last_autolock_ntfy_started
    if not settings.ntfy_url or not settings.autolock_topic:
        print("[NTFY] Autolock topic is not configured; no notification sent.")
        return False
    fmt = show.format.upper()
    dimension = "3D" if re.search(r"\b3D\b", fmt, re.IGNORECASE) else "2D"
    topic_url = f"{settings.ntfy_url}/{settings.autolock_topic}"
    category_names = [str(name) for name in (category_names or []) if str(name)]
    category_list = "[" + ", ".join(category_names) + "]"
    try:
        elapsed = time.monotonic() - _last_autolock_ntfy_started
        if _last_autolock_ntfy_started and elapsed < AUTOLOCK_NTFY_MIN_GAP_SECONDS:
            time.sleep(AUTOLOCK_NTFY_MIN_GAP_SECONDS - elapsed)
        _last_autolock_ntfy_started = time.monotonic()
        response = requests.post(
            topic_url,
            data=(
                f"FORMAT={dimension}\n{seat_url}\nCATEGORY={category_list}\n"
                f"SEAT_COUNT={int(seat_count)}\nADJACENT=true"
            ).encode("utf-8"),
            headers={
                "Title": (
                    f"{title} | {show.language} {show.format} | {show.venue} | "
                    f"{show.time} | {category_list}"
                )[:250],
                "Priority": "high",
                "Click": seat_url,
            },
            timeout=15,
        )
        if response.status_code in (200, 201):
            return True
        print(f"[NTFY] Failed: HTTP {response.status_code} {response.text[:300]}")
    except requests.RequestException as exc:
        print(f"[NTFY] Request error: {exc}")
    return False


def send_failure_ntfy(settings, watch_name, message):
    """Send one per-watch API failure summary to the dedicated error topic."""
    if not settings.ntfy_url or not settings.ntfy_error_topic:
        print("[NTFY ERROR] Failure topic is not configured; summary not sent.")
        return False
    try:
        response = requests.post(
            f"{settings.ntfy_url}/{settings.ntfy_error_topic}",
            data=message.encode("utf-8"),
            headers={
                "Title": str(watch_name)[:250],
                "Priority": "high",
                "Tags": "warning,rotating_light",
            },
            timeout=15,
        )
        if response.status_code in (200, 201):
            print(f"[NTFY ERROR] Sent failure summary for {watch_name}.")
            return True
        print(f"[NTFY ERROR] Failed: HTTP {response.status_code} {response.text[:300]}")
    except requests.RequestException as exc:
        print(f"[NTFY ERROR] Request error: {exc}")
    return False
