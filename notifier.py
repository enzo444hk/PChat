"""Discord webhook router and optional lightweight Google Sheets webhook."""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any


CATEGORY_WEBHOOKS = {
    "saved_search_alert": "DISCORD_WEBHOOK_BUY",
    "buyer_message": "DISCORD_WEBHOOK_SELL",
    "order_or_sale": "DISCORD_WEBHOOK_ORDERS",
    "listing_status": "DISCORD_WEBHOOK_LISTINGS",
    "system": "DISCORD_WEBHOOK_SYSTEM",
}


def route_webhook(category: str, env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    category_key = CATEGORY_WEBHOOKS.get(category, "DISCORD_WEBHOOK_SYSTEM")
    return env.get(category_key, "").strip() or env.get("DISCORD_WEBHOOK", "").strip()


def _chunks(value: str, limit: int = 1900) -> list[str]:
    if not value:
        return [""]
    return [value[index : index + limit] for index in range(0, len(value), limit)]


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "lbc-automation/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status < 200 or response.status >= 300:
            raise RuntimeError(f"Webhook HTTP {response.status}")


def send_discord(
    category: str,
    title: str,
    details: dict[str, object] | str,
    *,
    env: dict[str, str] | None = None,
) -> bool:
    env = os.environ if env is None else env
    webhook = route_webhook(category, env)
    if not webhook:
        return False
    body = details if isinstance(details, str) else json.dumps(details, ensure_ascii=False, indent=2)
    content = f"**{title[:180]}**\n{body}"
    for chunk in _chunks(content):
        _post_json(
            webhook,
            {"content": chunk, "allowed_mentions": {"parse": []}},
            timeout=10,
        )
    return True


def post_sheet_event(
    *,
    event: str,
    category: str,
    title: str,
    url: str = "",
    price: int | float | None = None,
    message: str = "",
    status: str = "",
    reason: str = "",
    env: dict[str, str] | None = None,
) -> None:
    env = os.environ if env is None else env
    endpoint = env.get("SHEETS_WEBHOOK_URL", "").strip()
    if not endpoint:
        return
    payload = {
        "event": event,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "category": category,
        "title": title[:500],
        "url": url[:2000],
        "price": price,
        "message": message[:4000],
        "status": status,
        "reason": reason[:500],
    }
    try:
        _post_json(endpoint, payload, timeout=8)
    except Exception as exc:
        print(
            f"[WARN] Google Sheets webhook indisponible: {type(exc).__name__}",
            flush=True,
        )


def notify_event(
    category: str,
    event: str,
    title: str,
    *,
    url: str = "",
    price: int | float | None = None,
    message: str = "",
    status: str = "",
    reason: str = "",
    details: dict[str, object] | None = None,
    sheets: bool = True,
    env: dict[str, str] | None = None,
) -> None:
    payload = {
        "event": event,
        "category": category,
        "title": title,
        "url": url,
        "price": price,
        "message": message,
        "status": status,
        "reason": reason,
    }
    if details:
        payload.update(details)
    try:
        sent = send_discord(category, title, payload, env=env)
        if not sent:
            print(f"[WARN] Aucun webhook Discord configuré pour {category}", flush=True)
    except Exception as exc:
        print(f"[WARN] Discord webhook indisponible: {type(exc).__name__}", flush=True)
    if sheets:
        post_sheet_event(
            event=event,
            category=category,
            title=title,
            url=url,
            price=price,
            message=message,
            status=status,
            reason=reason,
            env=env,
        )
