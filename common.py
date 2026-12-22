"""Shared JSON state, price configuration, and IMAP helpers."""

from __future__ import annotations

import base64
import binascii
import email
import email.policy
import imaplib
import json
import math
import os
import re
import tempfile
import time
import html
from html.parser import HTMLParser
import urllib.request
import urllib.error
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

MAX_STATE_IDS = 2000
_WEBPC_FALLBACK_CACHE: dict[str, tuple[float, list[dict[str, object]]]] = {}
STATE_LISTS = (
    "seen_mail_ids",
    "seen_ad_ids",
    "replied_message_keys",
)


def _default_state() -> dict[str, object]:
    return {
        "seen_ids": [],
        "seen_mail_ids": [],
        "seen_ad_ids": [],
        "replied_message_keys": [],
        "sent_timestamps": [],
        "conversation_turns": {},
        "circuit_breaker_until": 0.0,
        "start_time": time.time(),
    }


def _normalize_state(data: object) -> dict[str, object]:
    result = _default_state()
    if isinstance(data, dict):
        result.update(data)
    if not isinstance(result.get("seen_ids"), list):
        result["seen_ids"] = []
    result["seen_ids"] = result["seen_ids"][-MAX_STATE_IDS:]
    for key in STATE_LISTS:
        if not isinstance(result.get(key), list):
            result[key] = []
        result[key] = list(dict.fromkeys(result[key]))
    if not isinstance(result.get("sent_timestamps"), list):
        result["sent_timestamps"] = []
    result["sent_timestamps"] = result["sent_timestamps"][-MAX_STATE_IDS:]
    if not isinstance(result.get("conversation_turns"), dict):
        result["conversation_turns"] = {}
    if not isinstance(result.get("circuit_breaker_until"), (int, float)):
        result["circuit_breaker_until"] = 0.0
    if not isinstance(result.get("start_time"), (int, float)):
        result["start_time"] = time.time()
    legacy_seen = result["seen_ids"]
    if isinstance(legacy_seen, list):
        for item in legacy_seen:
            if not isinstance(item, str):
                continue
            if item.startswith(("ad:", "listing:")):
                listing_id = item.split(":", 1)[1]
                if listing_id not in result["seen_ad_ids"]:
                    result["seen_ad_ids"].append(listing_id)
            elif item.startswith("message:"):
                message_id = item.split(":", 1)[1]
                if message_id not in result["seen_mail_ids"]:
                    result["seen_mail_ids"].append(message_id)
    for key in ("seen_ad_ids", "seen_mail_ids"):
        result[key] = result[key][-MAX_STATE_IDS:]
    return result


def load_state(state_path: str | Path) -> list[str]:
    path = Path(state_path)
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    if isinstance(data, list):
        ids = data
    elif isinstance(data, dict):
        ids = data.get("seen_ids", [])
    else:
        raise ValueError(f"Format d'état invalide dans {path}")
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError(f"Format d'état invalide dans {path}")
    return ids[-MAX_STATE_IDS:]


def save_state(state_path: str | Path, seen_ids: list[str]) -> None:
    path = Path(state_path)
    data = _default_state()
    data["seen_ids"] = list(dict.fromkeys(seen_ids))[-MAX_STATE_IDS:]
    _write_json_atomic(path, data)


def _write_json_atomic(path: Path, data: dict[str, object]) -> None:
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
            os.fchmod(temporary.fileno(), 0o600)
            json.dump(data, temporary, ensure_ascii=False)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        if self.path.exists():
            with self.path.open("r", encoding="utf-8") as file:
                self.data = _normalize_state(json.load(file))
        else:
            self.data = _default_state()
        self._indexes = {
            key: set(values)
            for key in STATE_LISTS
            if isinstance((values := self.data.get(key)), list)
        }

    def save(self) -> None:
        self.data = _normalize_state(self.data)
        _write_json_atomic(self.path, self.data)

    def contains(self, key: str, value: str) -> bool:
        values = self.data.get(key, [])
        if key in self._indexes:
            return value in self._indexes[key]
        return isinstance(values, list) and value in values

    def add(self, key: str, value: str) -> None:
        values = self.data.setdefault(key, [])
        if not isinstance(values, list):
            values = []
            self.data[key] = values
        if value not in values:
            values.append(value)
            if key == "sent_timestamps":
                self.data[key] = values[-MAX_STATE_IDS:]
            if key in STATE_LISTS:
                self._indexes.setdefault(key, set()).add(value)
            self.save()

    def conversation_turns(self, thread_key: str) -> int:
        values = self.data["conversation_turns"]
        return int(values.get(thread_key, 0)) if isinstance(values, dict) else 0

    def increment_turns(self, thread_key: str, maximum: int) -> int:
        values = self.data["conversation_turns"]
        if not isinstance(values, dict):
            values = {}
            self.data["conversation_turns"] = values
        values[thread_key] = min(int(values.get(thread_key, 0)) + 1, maximum)
        self.save()
        return int(values[thread_key])

    def set_circuit_breaker(self, until_epoch: float) -> None:
        self.data["circuit_breaker_until"] = float(until_epoch)
        self.save()

    def circuit_is_open(self, now: float | None = None) -> bool:
        return float(self.data["circuit_breaker_until"]) > (now or time.time())

    def can_send(
        self,
        now: float,
        max_per_hour: int,
        max_per_day: int,
        min_interval_seconds: int,
    ) -> tuple[bool, str]:
        if self.circuit_is_open(now):
            return False, "circuit_breaker_active"
        timestamps = [
            float(value)
            for value in self.data["sent_timestamps"]
            if isinstance(value, (int, float)) and now - float(value) < 86400
        ]
        self.data["sent_timestamps"] = timestamps
        if len(timestamps) >= max_per_day:
            return False, "daily_message_limit"
        if sum(now - value < 3600 for value in timestamps) >= max_per_hour:
            return False, "hourly_message_limit"
        if timestamps and now - timestamps[-1] < min_interval_seconds:
            return False, "minimum_send_interval"
        return True, "ok"

    def record_send(self, now: float) -> None:
        timestamps = self.data["sent_timestamps"]
        if not isinstance(timestamps, list):
            timestamps = []
        timestamps.append(float(now))
        self.data["sent_timestamps"] = timestamps[-MAX_STATE_IDS:]
        self.save()


def _fallback_webpc_inventory(env: dict[str, str]) -> list[dict[str, object]]:
    """Bundled stdlib fallback for the fixed Docker COPY list (which omits webpc_sync.py)."""
    configured = env.get("WEBPC_URL", "https://webpc-ezic.onrender.com/")
    if not configured:
        return []
    try:
        base = urllib.parse.urlsplit(configured)
        if (
            base.scheme not in {"http", "https"}
            or not base.netloc
            or base.username
            or base.password
        ):
            return []
        base_url = configured.rstrip("/") + "/"
        ttl = max(0, int(env.get("WEBPC_CACHE_SECONDS", "600")))
    except (TypeError, ValueError):
        return []
    cached = _WEBPC_FALLBACK_CACHE.get(base_url)
    if cached and time.monotonic() - cached[0] < ttl:
        return [dict(item) for item in cached[1]]

    def request(url: str) -> bytes:
        headers = {
            "User-Agent": "PChat-WebPC-Sync/1.0",
            "Accept": "application/json, text/html",
        }
        token = env.get("WEBPC_API_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            return response.read()

    discount = 10.0
    try:
        candidate = float(env.get("WEBPC_DEFAULT_MAX_DISCOUNT_PCT", "10"))
        if math.isfinite(candidate) and 0 <= candidate <= 100:
            discount = candidate
    except ValueError:
        pass
    location = env.get("WEBPC_DEFAULT_LOCATION", "Lamballe")
    endpoint = "api/internal/inventory" if env.get("WEBPC_API_TOKEN", "").strip() else "api/pcs"
    records: list[dict[str, object]] = []

    def normalize(record: dict[str, object]) -> dict[str, object] | None:
        title = str(
            record.get("title") or record.get("name") or record.get("nom") or ""
        ).strip()
        if not title:
            return None
        description = str(
            record.get("description") or record.get("specs_summary") or ""
        ).strip()
        status = " ".join(
            str(value or "")
            for value in (record.get("status"), record.get("availability"), title)
        ).casefold()
        if (
            record.get("sold") is True
            or record.get("available") is False
            or re.search(r"\b(?:vendu|sold|indisponible|épuisé|epuise)\b", status)
        ):
            return None
        raw_price = record.get("listed_price", record.get("price", record.get("prix")))
        if isinstance(raw_price, (int, float)) and not isinstance(raw_price, bool):
            price = int(round(raw_price))
        else:
            price_match = re.search(
                r"(\d[\d\s.,]*)\s*(?:€|eur(?:os)?)(?![a-z])",
                str(raw_price or ""),
                re.IGNORECASE,
            )
            if not price_match:
                price_match = re.search(r"\d[\d\s.,]*", str(raw_price or ""))
            if not price_match:
                return None
            price_text = price_match.group(1) if price_match.lastindex else price_match.group(0)
            price_text = price_text.strip().replace(" ", "").replace("\u00a0", "")
            if "," in price_text:
                price_text = price_text.replace(".", "").replace(",", ".")
            elif "." in price_text and len(price_text.rsplit(".", 1)[-1]) == 3:
                price_text = price_text.replace(".", "")
            try:
                price = int(round(float(price_text)))
            except ValueError:
                return None
        if price <= 0:
            return None
        explicit_floor = record.get("min_sell_price")
        try:
            floor = int(explicit_floor) if explicit_floor is not None else int(
                round(price * (1 - discount / 100))
            )
        except (TypeError, ValueError):
            floor = int(round(price * (1 - discount / 100)))
        words = re.findall(r"[^\W_]{3,}", title.casefold(), re.UNICODE)
        stop_words = {"avec", "dans", "pour", "sur", "les", "des", "une", "pc", "gaming", "gamer"}
        keywords = list(dict.fromkeys(word for word in words if word not in stop_words))
        cost_price = record.get("cost_price")
        if not isinstance(cost_price, (int, float)) or isinstance(cost_price, bool):
            cost_price = None
        shipping = record.get("shipping_allowed", False)
        if isinstance(shipping, str):
            shipping = shipping.casefold() in {"true", "yes", "oui", "1"}
        return {
            "match_keywords": keywords,
            "title": title,
            "cost_price": cost_price,
            "listed_price": price,
            "min_sell_price": floor,
            "shipping_allowed": bool(shipping),
            "location": str(record.get("location") or location),
            "specs_summary": description[:1500],
            "condition": str(record.get("condition") or "À vérifier"),
            "source": "webpc",
        }

    try:
        raw = request(urllib.parse.urljoin(base_url, endpoint))
        payload = json.loads(raw.decode("utf-8"))
        candidates = payload
        if isinstance(payload, dict):
            for key in ("sell_inventory", "inventory", "pcs", "products", "items", "data"):
                if key in payload:
                    candidates = payload[key]
                    break
        if isinstance(candidates, list):
            for record in candidates:
                if isinstance(record, dict):
                    item = normalize(record)
                    if item:
                        records.append(item)
            _WEBPC_FALLBACK_CACHE[base_url] = (time.monotonic(), records)
            return [dict(item) for item in records]
    except (OSError, ValueError, UnicodeDecodeError, urllib.error.URLError, TimeoutError):
        pass

    class PageParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.root = {"tag": "document", "attrs": {}, "parts": [], "children": []}
            self.stack = [self.root]

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            node = {
                "tag": tag.casefold(),
                "attrs": dict(attrs),
                "parts": [],
                "children": [],
            }
            self.stack[-1]["children"].append(node)
            if tag.casefold() not in {
                "area", "base", "br", "col", "embed", "hr", "img", "input",
                "link", "meta", "param", "source", "track", "wbr",
            }:
                self.stack.append(node)

        def handle_endtag(self, tag: str) -> None:
            tag = tag.casefold()
            for index in range(len(self.stack) - 1, -1, -1):
                if self.stack[index]["tag"] == tag:
                    del self.stack[index:]
                    break

        def handle_data(self, data: str) -> None:
            value = html.unescape(data).strip()
            if value and self.stack:
                self.stack[-1]["parts"].append(value)

        def all_nodes(self, node):
            yield node
            for child in node["children"]:
                yield from self.all_nodes(child)

        def text(self, node):
            return " ".join(
                node["parts"]
                + [self.text(child) for child in node["children"]]
            )

    try:
        page = request(base_url).decode("utf-8", errors="replace")
        parser = PageParser()
        parser.feed(page)
        for node in parser.all_nodes(parser.root):
            attrs = " ".join(
                [
                    str(node["tag"]),
                    str(node["attrs"].get("class", "")),
                    str(node["attrs"].get("id", "")),
                ]
            ).casefold()
            is_card = node["tag"] in {"article", "li"} or any(
                marker in attrs
                for marker in ("product", "pc-card", "computer-card", "annonce")
            )
            if not is_card:
                continue
            descendants = list(parser.all_nodes(node))
            title = next(
                (
                    parser.text(child).strip()
                    for child in descendants
                    if child["tag"] in {"h1", "h2", "h3", "h4"}
                    and parser.text(child).strip()
                ),
                "",
            )
            if not title:
                continue
            text = parser.text(node)
            item = normalize({"title": title, "price": text, "description": text, "status": text})
            if item and all(existing["title"] != item["title"] for existing in records):
                records.append(item)
        if not records:
            for node in parser.all_nodes(parser.root):
                if node["tag"] not in {"h1", "h2", "h3", "h4"}:
                    continue
                title = parser.text(node).strip()
                item = normalize(
                    {
                        "title": title,
                        "price": parser.text(parser.root),
                        "description": parser.text(parser.root),
                        "status": parser.text(parser.root),
                    }
                )
                if item and all(existing["title"] != item["title"] for existing in records):
                    records.append(item)
        _WEBPC_FALLBACK_CACHE[base_url] = (time.monotonic(), records)
        return [dict(item) for item in records]
    except (OSError, ValueError, UnicodeDecodeError, urllib.error.URLError, TimeoutError):
        return [dict(item) for item in cached[1]] if cached else []


def load_pricing_config(
    env: dict[str, str] | None = None,
    base_dir: str | Path | None = None,
) -> dict[str, object] | None:
    env = os.environ if env is None else env
    data: dict[str, object] | None = None
    encoded = env.get("PRICING_JSON_B64", "").strip()
    has_config = False
    if encoded:
        try:
            raw = base64.b64decode("".join(encoded.split()), validate=True)
            loaded = json.loads(raw.decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError("PRICING_JSON_B64 invalide (base64 ou JSON)") from exc
        has_config = True
    else:
        path = Path(env.get("PRICING_FILE", "pricing.json"))
        if not path.is_absolute() and base_dir is not None:
            path = Path(base_dir) / path
        if path.is_file():
            with path.open("r", encoding="utf-8") as file:
                loaded = json.load(file)
            has_config = True
        else:
            loaded = None
    if has_config:
        if not isinstance(loaded, dict):
            raise ValueError("La configuration de prix doit être un objet JSON")
        for section in ("sell_inventory", "buy_targets"):
            if section in loaded and not isinstance(loaded[section], list):
                raise ValueError(f"{section} doit être une liste")
        loaded.setdefault("sell_inventory", [])
        loaded.setdefault("buy_targets", [])
        data = loaded

    try:
        from webpc_sync import get_webpc_inventory

        webpc_items = get_webpc_inventory(env)
    except ImportError:
        webpc_items = _fallback_webpc_inventory(env)
    except Exception:
        webpc_items = []

    if data is None and not webpc_items:
        return None
    if data is None:
        data = {"sell_inventory": [], "buy_targets": []}
    local_inventory = data.get("sell_inventory", [])
    if not isinstance(local_inventory, list):
        local_inventory = []
    data["sell_inventory"] = merge_sell_inventory(local_inventory, webpc_items)
    return data


def _normalized_words(value: object) -> set[str]:
    if not isinstance(value, str):
        return set()
    return set(re.findall(r"[^\W_]{3,}", value.casefold(), re.UNICODE))


def _same_inventory_item(local: object, remote: dict[str, object]) -> bool:
    if not isinstance(local, dict):
        return False
    local_title = str(local.get("title", "")).strip()
    remote_title = str(remote.get("title", "")).strip()
    if local_title and remote_title and local_title.casefold() == remote_title.casefold():
        return True
    local_values = local.get("match_keywords", [])
    remote_values = remote.get("match_keywords", [])
    local_keywords = (
        {str(value).strip().casefold() for value in local_values if str(value).strip()}
        if isinstance(local_values, list)
        else set()
    )
    remote_keywords = (
        {str(value).strip().casefold() for value in remote_values if str(value).strip()}
        if isinstance(remote_values, list)
        else set()
    )
    if local_keywords & remote_keywords:
        return True
    local_words = _normalized_words(local_title)
    remote_words = _normalized_words(remote_title)
    return bool(local_words and local_words == remote_words)


def merge_sell_inventory(
    local_inventory: list[object],
    webpc_inventory: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Keep local safety overrides while refreshing/adding WebPC listings."""
    merged = [dict(item) for item in local_inventory if isinstance(item, dict)]
    overrides = ("cost_price", "min_sell_price", "shipping_allowed", "location")
    for remote in webpc_inventory:
        match = next(
            (item for item in merged if _same_inventory_item(item, remote)),
            None,
        )
        if match is None:
            merged.append(dict(remote))
            continue
        combined = dict(match)
        combined.update(remote)
        for field in overrides:
            if field in match:
                combined[field] = match[field]
            elif field in remote:
                combined[field] = remote[field]
        local_keywords = match.get("match_keywords", [])
        remote_keywords = remote.get("match_keywords", [])
        if isinstance(local_keywords, list) and isinstance(remote_keywords, list):
            combined["match_keywords"] = list(
                dict.fromkeys(str(word) for word in local_keywords + remote_keywords)
            )
        combined["source"] = "webpc"
        merged[merged.index(match)] = combined
    return merged


def find_sell_item(pricing: dict[str, object] | None, title: str) -> dict[str, object] | None:
    if not pricing:
        return None
    inventory = pricing.get("sell_inventory", [])
    if not isinstance(inventory, list):
        return None
    title_folded = title.casefold()
    for item in inventory:
        if not isinstance(item, dict):
            continue
        keywords = item.get("match_keywords", [])
        if isinstance(keywords, list) and any(
            isinstance(word, str) and word.casefold() in title_folded for word in keywords
        ):
            return item
    return None


def find_buy_target(
    pricing: dict[str, object] | None,
    search_name: str,
) -> dict[str, object] | None:
    if not pricing:
        return None
    targets = pricing.get("buy_targets", [])
    if not isinstance(targets, list):
        return None
    for target in targets:
        if (
            isinstance(target, dict)
            and str(target.get("search_name", "")).strip().casefold() == search_name.strip().casefold()
        ):
            return target
    return None


@dataclass(frozen=True)
class FetchedEmail:
    uid: bytes
    raw: bytes
    received_at: datetime | None
    message: email.message.Message


def parse_internal_date(metadata: bytes) -> datetime | None:
    match = re.search(rb'\bINTERNALDATE\s+"([^"]+)"', metadata, re.IGNORECASE)
    if not match:
        return None
    try:
        value = email.utils.parsedate_to_datetime(match.group(1).decode("ascii"))
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    except (UnicodeDecodeError, TypeError, ValueError, OverflowError):
        return None


@contextmanager
def imap_batch(config: dict[str, object], max_age_hours: float) -> Iterator[tuple[list[FetchedEmail], object]]:
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise ValueError("max_age_hours doit être un nombre positif fini")
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=max_age_hours)).strftime("%d-%b-%Y")
    connection = imaplib.IMAP4_SSL(
        str(config["imap_server"]), int(config["imap_port"]), timeout=30
    )
    try:
        connection.login(str(config["email_user"]), str(config["email_pass"]))
        status, _ = connection.select("INBOX")
        if status != "OK":
            raise imaplib.IMAP4.error("Impossible de sélectionner INBOX")
        status, search_data = connection.uid("SEARCH", None, "UNSEEN", "SINCE", since)
        if status != "OK":
            raise imaplib.IMAP4.error("Échec de recherche IMAP")
        fetched: list[FetchedEmail] = []
        for uid in (search_data[0] or b"").split():
            status, data = connection.uid("FETCH", uid, "(UID INTERNALDATE BODY.PEEK[])")
            if status != "OK":
                raise imaplib.IMAP4.error(f"Échec de lecture UID {uid!r}")
            item = next((entry for entry in data if isinstance(entry, tuple)), None)
            if item is None or not isinstance(item[0], bytes) or not isinstance(item[1], bytes):
                continue
            received_at = parse_internal_date(item[0])
            if received_at is None or received_at < now - timedelta(hours=max_age_hours):
                continue
            message = email.message_from_bytes(item[1], policy=email.policy.default)
            fetched.append(FetchedEmail(uid, item[1], received_at, message))

        def mark_seen(uid: bytes) -> None:
            if not bool(config.get("mark_as_seen", True)):
                return
            mark_status, _ = connection.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            if mark_status != "OK":
                raise imaplib.IMAP4.error(f"Impossible de marquer UID {uid!r} comme lu")

        yield fetched, mark_seen
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} doit être un entier") from exc
    if value < minimum:
        raise ValueError(f"{name} doit être supérieur ou égal à {minimum}")
    return value
