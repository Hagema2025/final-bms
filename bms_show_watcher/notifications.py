"""ntfy delivery helpers."""

import re
import time
from html import escape

from curl_cffi import requests


def send_change_batch(settings, watch, events, channels, telegram_thread_id=None):
    """Send one grouped notification; Telegram is sent only to the supplied variant topic."""
    if not events:
        return set()
    delivered = set()
    title = f"Show updates: {watch.get('name', 'BMS show')}"
    lines = []
    for event in events:
        show = event["show"]
        kind = ", ".join(event["changes"])
        lines.append(
            f"{kind} | {show.get('date', '')} {show.get('time', '')} | "
            f"{show.get('venue', '')} | {show.get('language', '')} {show.get('format', '')} "
            f"| session={show.get('session_id', '')}"
        )
    body = "\n".join(lines)

    if "ntfy" in channels and settings.ntfy_url and settings.ntfy_topic:
        try:
            response = requests.post(
                f"{settings.ntfy_url}/{settings.ntfy_topic}", data=body.encode("utf-8"),
                headers={"Title": title[:250], "Priority": "high"}, timeout=15,
            )
            if response.status_code in (200, 201):
                delivered.add("ntfy")
            else:
                print(f"[NTFY] Batch alert failed: HTTP {response.status_code}")
        except requests.RequestException as exc:
            print(f"[NTFY] Batch alert error: {exc}")

    if "telegram" in channels and settings.telegram_bot_token and settings.telegram_chat_id and telegram_thread_id:
        payload = {
            "chat_id": settings.telegram_chat_id,
            "text": f"🎬 <b>{escape(title)}</b>\n<pre>{escape(body)}</pre>",
            "parse_mode": "HTML",
        }
        payload["message_thread_id"] = telegram_thread_id
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                json=payload, timeout=15,
            )
            if response.status_code == 200:
                delivered.add("telegram")
            elif response.status_code == 429:
                try:
                    retry_after = response.json().get("parameters", {}).get("retry_after")
                except (ValueError, AttributeError):
                    retry_after = None
                suffix = f"; retry_after={retry_after}s" if retry_after else ""
                print(f"[TELEGRAM] Batch alert rate limited{suffix}; queued for next run.")
            else:
                print(f"[TELEGRAM] Batch alert failed: HTTP {response.status_code}")
        except requests.RequestException as exc:
            print(f"[TELEGRAM] Batch alert error: {exc}")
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
