"""ntfy delivery helpers."""

import re
import time
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from curl_cffi import requests


def send_change_batch(settings, watch, events, channels, telegram_thread_id=None):
    """Send a grouped, emoji-rich summary; Telegram goes only to the variant topic."""
    if not events:
        return set()
    delivered = set()
    first_show = events[0]["show"]
    variant_label = f"{first_show.get('language', '')} {first_show.get('format', '')}".strip()
    raw_name = str(watch.get("name", "BMS show"))
    movie_name = re.sub(r"_\d{10,}$", "", raw_name).replace("_", " ")
    movie_name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", movie_name).strip()
    title = f"BMS Ticket Alert | {movie_name} | {variant_label}"

    action_types = sorted({
        str(kind)
        for event in events
        for kind in event.get("changes", [])
    })
    hashtag_movie = re.sub(r"[^A-Za-z0-9]", "", movie_name.title()) or "BMS"
    hashtags = " ".join(
        [f"#{hashtag_movie}"] + [f"#{kind.replace('_', '')}" for kind in action_types]
    )
    now_text = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b, %I:%M %p IST")
    header = [
        "🚨 <b>BMS Ticket Alert!</b>",
        f"🎬 <b>{escape(movie_name)}</b>  🗣️ <b>{escape(variant_label)}</b>",
        f"🎟️ <b>{len(events)} show update(s)</b>",
        f"🏷️ {escape(hashtags)}",
        f"🕒 <i>{escape(now_text)}</i>",
    ]

    def status_view(value):
        text = str(value or "").strip()
        upper = text.upper()
        if upper in {"AVAILABLE", "AVL", "3"}:
            return "AVAILABLE ✅"
        if "FEW" in upper or upper == "1":
            return "FEW LEFT ⚠️"
        if "FAST" in upper or "FILL" in upper or upper == "2":
            return "FILLING FAST 🔥"
        if upper in {"SOLD", "SOLD OUT", "UNAVAILABLE", "0"}:
            return "SOLD OUT ❌"
        return text or "STATUS UNKNOWN"

    def money(value):
        try:
            return f"₹{round(float(str(value).replace(',', '').replace('₹', '').strip()))}"
        except (TypeError, ValueError):
            return f"₹{value}" if value not in (None, "") else "Price n/a"

    def price_number(value):
        try:
            return float(str(value).replace(",", "").replace("₹", "").strip())
        except (TypeError, ValueError):
            return 0.0

    grouped = {}
    for event in events:
        show = event["show"]
        date = str(show.get("date", ""))
        venue = str(show.get("venue", "Unknown cinema"))
        key = (date, venue, str(show.get("time", "")), str(show.get("session_id", "")))
        grouped[key] = event

    def date_label(code):
        try:
            return datetime.strptime(code, "%Y%m%d").strftime("%A, %d %B %Y").upper()
        except ValueError:
            return code or "DATE UNKNOWN"

    blocks = []
    for date in sorted({key[0] for key in grouped}):
        blocks.append(f"━━━ 📅 <b>{escape(date_label(date))}</b> ━━━")
        venues = sorted({key[1] for key in grouped if key[0] == date}, key=str.casefold)
        for venue in venues:
            blocks.append(f"\n🏢 <b>{escape(venue)}</b>")
            sessions = sorted(
                (key for key in grouped if key[0] == date and key[1] == venue),
                key=lambda key: key[2],
            )
            for key in sessions:
                event = grouped[key]
                show = event["show"]
                booking_url = ""
                if show.get("venue_code") and show.get("session_id"):
                    booking_url = f"https://in.bookmyshow.com/booktickets/{show['venue_code']}/{show['session_id']}"
                time_text = escape(str(show.get("time", "Time unknown")))
                if booking_url:
                    time_text = f'<a href="{booking_url}"><b>{time_text}</b></a>'
                screen = str(show.get("screen", "")).strip()
                screen_part = f"  🎞️ <i>{escape(screen)}</i>" if screen else ""
                blocks.append(f"\n🕒 {time_text}{screen_part}")

                category_changes = {}
                for item in event.get("category_changes", []):
                    category_changes.setdefault(str(item.get("name", "")).casefold(), []).append(item)
                categories = show.get("categories", [])
                if not categories:
                    blocks.append("   └ 🎟️ <i>Category details unavailable</i>")
                    continue
                for category in sorted(
                    categories,
                    key=lambda item: (-price_number(item.get("price", 0)), str(item.get("name", "")).casefold()),
                ):
                    name = escape(str(category.get("name", "Seat category")))
                    price = money(category.get("price", ""))
                    current_status = status_view(category.get("availability", ""))
                    changes_for_category = category_changes.get(str(category.get("name", "")).casefold(), [])
                    if not changes_for_category:
                        icon, detail = "", f"<b>{escape(price)}</b> <code>[{escape(current_status)}]</code>"
                    else:
                        by_type = {item.get("type", ""): item for item in changes_for_category}
                        kind = next((name for name in ("NEW", "RESTOCKED", "STATUS", "PRICE_DROP", "PRICE_INCREASE", "PRICE") if name in by_type), "")
                        change = by_type[kind]
                        price_kind = next((name for name in ("PRICE_DROP", "PRICE_INCREASE", "PRICE") if name in by_type), "")
                        status_kind = next((name for name in ("RESTOCKED", "STATUS") if name in by_type), "")
                        old_price = money(change.get("old_price", ""))
                        old_status = status_view(change.get("old_status", ""))
                        if price_kind and status_kind:
                            icon = "📉🔄" if price_kind == "PRICE_DROP" else "📈🔄"
                            price_part = f"<s>{escape(old_price)}</s> ➜ <b>{escape(price)}</b>"
                            status_part = f"<code>[{escape(old_status)} ➜ {escape(current_status)}]</code>"
                        elif price_kind:
                            icon = {"PRICE_DROP": "📉", "PRICE_INCREASE": "📈", "PRICE": "💰"}[price_kind]
                            price_part = f"<s>{escape(old_price)}</s> ➜ <b>{escape(price)}</b>"
                            status_part = f"<code>[{escape(current_status)}]</code>"
                        else:
                            icon = {"NEW": "🆕", "RESTOCKED": "🔄", "STATUS": "🔄"}.get(kind, "✨")
                            price_part = f"<b>{escape(price)}</b>"
                            status_part = f"<code>[{escape(current_status)}]</code>"
                            if status_kind:
                                status_part = f"<code>[{escape(old_status)} ➜ {escape(current_status)}]</code>"
                        detail = f"{price_part} {status_part}"
                    blocks.append(f"   └ 🎟️ <b>{name}</b> {icon}\n      {detail}")

    # Build Telegram-sized chunks from complete display blocks; keep each alert grouped.
    chunks = []
    current = "\n".join(header)
    for block in blocks:
        addition = "\n" + block
        if len(current) + len(addition) > 3500 and current != "\n".join(header):
            chunks.append(current)
            current = "\n".join(header) + "\n<i>(continued)</i>"
        current += addition
    if current:
        chunks.append(current)
    plain_body = "\n".join(re.sub(r"<[^>]+>", "", chunk) for chunk in chunks)

    if "ntfy" in channels and settings.ntfy_url and settings.ntfy_topic:
        try:
            response = requests.post(
                f"{settings.ntfy_url}/{settings.ntfy_topic}", data=plain_body.encode("utf-8"),
                headers={"Title": title[:250], "Priority": "high"}, timeout=15,
            )
            if response.status_code in (200, 201):
                delivered.add("ntfy")
            else:
                print(f"[NTFY] Batch alert failed: HTTP {response.status_code}")
        except requests.RequestException as exc:
            print(f"[NTFY] Batch alert error: {exc}")

    if "telegram" in channels and settings.telegram_bot_token and settings.telegram_chat_id and telegram_thread_id:
        all_sent = True
        for index, chunk in enumerate(chunks):
            payload = {
                "chat_id": settings.telegram_chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "message_thread_id": telegram_thread_id,
            }
            try:
                response = requests.post(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                    json=payload, timeout=15,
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
                all_sent = False
                break
            except requests.RequestException as exc:
                print(f"[TELEGRAM] Grouped alert error: {exc}")
                all_sent = False
                break
        if all_sent:
            delivered.add("telegram")
            print(f"[TELEGRAM] Sent grouped {len(events)}-show alert to variant thread {telegram_thread_id}.")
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


def _message_link(chat_id, thread_id, message_id=None):
    chat = str(chat_id).strip()
    if chat.startswith("-100"):
        chat = chat[4:]
    elif chat.startswith("-"):
        chat = chat[1:]
    if message_id:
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


def ensure_variant_topic(settings, watch, variant, region_slug):
    """Reuse or create a forum topic for this event-code variant and pin its intro."""
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return None
    threads = watch.setdefault("variant_threads", {})
    key = str(variant.event_code)
    existing = threads.get(key)
    if existing:
        return existing

    movie_title = str(watch.get("name", "Movie")).split("_")[0].strip()
    topic_title = f"{movie_title} ({variant.language} {variant.format})"[:128]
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


def send_autolock_ntfy(settings, title, show, seat_url):
    if not settings.ntfy_url or not settings.autolock_topic:
        print("[NTFY] Autolock topic is not configured; no notification sent.")
        return False
    fmt = show.format.upper()
    dimension = "3D" if re.search(r"\b3D\b", fmt, re.IGNORECASE) else "2D"
    topic_url = f"{settings.ntfy_url}/{settings.autolock_topic}"
    try:
        response = requests.post(
            topic_url,
            data=f"FORMAT={dimension}\n{seat_url}".encode("utf-8"),
            headers={
                "Title": f"{title} | {show.language} {show.format} | {show.venue} | {show.time}"[:250],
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
