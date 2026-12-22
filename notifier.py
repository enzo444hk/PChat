"""Discord routing and optional Google Sheets logging."""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timezone

from alert_bot import post_discord


def route_webhook(category: str) -> str:
    names = {
        "saved_search_alert": "DISCORD_WEBHOOK_BUY",
        "buyer_message": "DISCORD_WEBHOOK_SELL",
        "order_or_sale": "DISCORD_WEBHOOK_ORDERS",
        "listing_status": "DISCORD_WEBHOOK_LISTINGS",
    }
    if category in {"error", "system", "block", "circuit_breaker"}:
        return os.getenv("DISCORD_WEBHOOK_SYSTEM", "") or os.getenv("DISCORD_WEBHOOK", "")
    return os.getenv(names.get(category, ""), "") or os.getenv("DISCORD_WEBHOOK", "")


def split_discord_message(message: str, limit: int = 1900) -> list[str]:
    if len(message) <= limit:
        return [message]
    parts: list[str] = []
    while message:
        parts.append(message[:limit])
        message = message[limit:]
    return parts


def send_discord(category: str, title: str, fields: list[tuple[str, str]], content: str | None = None) -> bool:
    webhook = route_webhook(category)
    if not webhook:
        return False
    text = content or title
    chunks = split_discord_message(text)
    for chunk in chunks:
        post_discord(webhook, title[:256], [(name, value[:1024]) for name, value in fields] if fields else [("Message", chunk)])
    return True


def notify(category: str, title: str, fields: list[tuple[str, str]], content: str | None = None) -> bool:
    return send_discord(category, title, fields, content)


def send_sheets_event(
    event: str,
    *,
    category: str,
    title: str = "",
    url: str = "",
    price: int | None = None,
    message: str = "",
    status: str = "",
    reason: str = "",
) -> bool:
    webhook = os.getenv("SHEETS_WEBHOOK_URL", "").strip()
    if not webhook:
        return False
    payload = {
        "event": event,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "category": category,
        "title": title,
        "url": url,
        "price": price,
        "message": message,
        "status": status,
        "reason": reason,
    }
    request = urllib.request.Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(request, timeout=8)
    except Exception:
        return False
    return True


def post_sheets_event(*args, **kwargs) -> bool:
    return send_sheets_event(*args, **kwargs)
