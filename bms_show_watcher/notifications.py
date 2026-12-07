"""ntfy delivery helpers."""

import re
from html import escape

from curl_cffi import requests


def send_change_alert(settings, watch, show, changes):
    """Send standard watch-change notifications to configured ntfy/Telegram."""
    if not changes:
        return
    label = ", ".join(changes)
    title = f"{label}: {watch.get('name', 'BMS show')}"
    text = (
        f"{show.date} {show.time} | {show.venue} | {show.language} {show.format}"
        f" | event={show.event_code} | session={show.session_id}"
    )
    if settings.ntfy_url and settings.ntfy_topic:
        try:
            response = requests.post(
                f"{settings.ntfy_url}/{settings.ntfy_topic}", data=text.encode("utf-8"),
                headers={"Title": title[:250], "Priority": "high"}, timeout=12,
            )
            if response.status_code not in (200, 201):
                print(f"[NTFY] Change alert failed: HTTP {response.status_code}")
        except requests.RequestException as exc:
            print(f"[NTFY] Change alert error: {exc}")
    if settings.telegram_bot_token and settings.telegram_chat_id:
        payload = {
            "chat_id": settings.telegram_chat_id,
            "text": f"🎬 <b>{escape(title)}</b>\n{escape(text)}",
            "parse_mode": "HTML",
        }
        thread_id = watch.get("message_thread_id")
        if thread_id:
            payload["message_thread_id"] = thread_id
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                json=payload, timeout=12,
            )
            if response.status_code != 200:
                print(f"[TELEGRAM] Change alert failed: HTTP {response.status_code}")
        except requests.RequestException as exc:
            print(f"[TELEGRAM] Change alert error: {exc}")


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
