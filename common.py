"""Shared state, pricing and rate-limit helpers."""

from __future__ import annotations

import base64
import binascii
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Iterable, Mapping


MAX_STATE_IDS = 2000


def load_state(state_path: str | Path) -> list[str]:
    path = Path(state_path)
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if isinstance(data, dict) and "seen_ids" in data:
        ids = data["seen_ids"]
    else:
        ids = []
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError(f"Format d'état invalide dans {path}")
    return ids[-MAX_STATE_IDS:]


def save_state(state_path: str | Path, seen_ids: Iterable[str]) -> None:
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    unique_ids = list(dict.fromkeys(seen_ids))[-MAX_STATE_IDS:]
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = temporary.name
            os.chmod(temporary_path, 0o600)
            json.dump({"seen_ids": unique_ids}, temporary, ensure_ascii=False)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def load_state_data(state_path: str | Path) -> dict:
    path = Path(state_path)
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    return data if isinstance(data, dict) else {}


def save_state_data(state_path: str | Path, data: Mapping) -> None:
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary_path = temporary.name
            os.chmod(temporary_path, 0o600)
            json.dump(dict(data), temporary, ensure_ascii=False)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def load_pricing() -> dict | None:
    encoded = os.getenv("PRICING_JSON_B64", "").strip()
    if encoded:
        try:
            decoded = base64.b64decode("".join(encoded.split()), validate=True)
            data = json.loads(decoded.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    path = Path(os.getenv("PRICING_FILE", "pricing.json"))
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def find_pricing_item(
    pricing: Mapping | None,
    section: str,
    *,
    title: str = "",
    search_name: str = "",
) -> dict | None:
    if not isinstance(pricing, Mapping):
        return None
    items = pricing.get(section)
    if not isinstance(items, list):
        return None
    title_fold = title.strip().casefold()
    search_fold = search_name.strip().casefold()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if section == "sell_inventory":
            keywords = item.get("match_keywords", [])
            if title_fold and isinstance(keywords, list):
                if any(str(keyword).casefold() in title_fold for keyword in keywords):
                    return dict(item)
            if title_fold and title_fold == str(item.get("title", "")).casefold():
                return dict(item)
        else:
            item_search = str(item.get("search_name", "")).strip().casefold()
            keywords = item.get("keywords", [])
            if search_fold and item_search == search_fold:
                return dict(item)
            if search_fold and isinstance(keywords, list):
                if any(str(keyword).casefold() in search_fold for keyword in keywords):
                    return dict(item)
    return None


def within_hourly_and_daily_limits(
    sent_timestamps: Iterable[float],
    now: float | None = None,
) -> bool:
    now = time.time() if now is None else now
    stamps = [float(value) for value in sent_timestamps]
    hourly = int(os.getenv("MAX_AUTO_MESSAGES_PER_HOUR", "5"))
    daily = int(os.getenv("MAX_AUTO_MESSAGES_PER_DAY", "20"))
    return (
        sum(now - stamp <= 3600 for stamp in stamps) < hourly
        and sum(now - stamp <= 86400 for stamp in stamps) < daily
    )


def circuit_breaker_active(circuit_breaker_until: float, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    return float(circuit_breaker_until) > now


def conversation_turn_allowed(thread_key: str, conversation_turns: Mapping, now: float | None = None) -> bool:
    del now
    maximum = int(os.getenv("MAX_CONVERSATION_TURNS", "4"))
    count = conversation_turns.get(thread_key, 0) if isinstance(conversation_turns, Mapping) else 0
    return int(count) < maximum


def hourly_daily_limit_reached(sent_timestamps: Iterable[float], now: float | None = None) -> bool:
    return not within_hourly_and_daily_limits(sent_timestamps, now)


def minimum_send_interval_elapsed(last_send_timestamp: float, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    minimum = int(os.getenv("MIN_SECONDS_BETWEEN_SENDS", "90"))
    return now - float(last_send_timestamp) >= minimum
