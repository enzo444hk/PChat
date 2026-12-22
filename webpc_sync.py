"""Synchronize public or token-protected WebPC listings using the Python stdlib."""

from __future__ import annotations

import html
from html.parser import HTMLParser
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


DEFAULT_URL = "https://webpc-ezic.onrender.com/"
PRICE_PATTERN = re.compile(
    r"(?<!\d)(\d[\d\s.,]*)\s*(?:€|eur(?:os)?)(?![a-z])",
    re.IGNORECASE,
)
SIGNIFICANT_WORD = re.compile(r"[^\W_]{3,}", re.UNICODE)
STOP_WORDS = {
    "avec", "dans", "pour", "sur", "les", "des", "une", "pc", "ordinateur",
    "gaming", "gamer", "tour", "complet", "neuf", "occasion", "votre",
}
SOLD_MARKERS = ("vendu", "sold", "indisponible", "épuisé", "epuise")
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, object]]]] = {}
_LAST_VALID: dict[tuple[str, str], list[dict[str, object]]] = {}


class _Node:
    def __init__(self, tag: str, attrs: list[tuple[str, str | None]]):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children: list[_Node] = []
        self.parts: list[str] = []

    def text(self) -> str:
        return " ".join(
            part for part in self.parts + [child.text() for child in self.children] if part
        )

    def descendants(self):
        yield self
        for child in self.children:
            yield from child.descendants()


class _DocumentParser(HTMLParser):
    VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document", [])
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag.casefold(), attrs)
        self.stack[-1].children.append(node)
        if tag.casefold() not in self.VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.stack[-1].children.append(_Node(tag.casefold(), attrs))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        text = html.unescape(data).strip()
        if text:
            self.stack[-1].parts.append(text)


def _price_to_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    if not isinstance(value, str):
        return None
    match = PRICE_PATTERN.search(value)
    if not match:
        match = re.search(r"\d[\d\s.,]*", value)
    if not match:
        return None
    raw = match.group(1) if match.lastindex else match.group(0)
    raw = raw.strip().replace(" ", "").replace("\u00a0", "")
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif raw.count(".") > 1 or ( "." in raw and len(raw.rsplit(".", 1)[-1]) == 3):
        raw = raw.replace(".", "")
    try:
        return int(round(float(raw)))
    except ValueError:
        return None


def _keywords(title: str) -> list[str]:
    words = []
    seen = set()
    for word in SIGNIFICANT_WORD.findall(title.casefold()):
        if word in STOP_WORDS or word.isdigit() or word in seen:
            continue
        seen.add(word)
        words.append(word)
    return words


def _is_sold(*values: object) -> bool:
    text = " ".join(str(value or "") for value in values).casefold()
    return any(
        re.search(rf"\b{re.escape(marker)}\b", text)
        for marker in SOLD_MARKERS
    )


def _first(item: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        value = item.get(key)
        if value is not None and value != "":
            return value
    return default


def _normalize_record(
    source: dict[str, Any],
    *,
    discount_pct: float,
    default_location: str,
) -> dict[str, object] | None:
    title = str(_first(source, "title", "name", "nom", "label", "product_name", default="")).strip()
    if not title:
        return None
    description = str(
        _first(source, "description", "specs_summary", "specifications", "details", default="")
    ).strip()
    status = _first(source, "status", "availability", "state", default="")
    sold_flag = source.get("sold") is True
    available_flag = source.get("available") is False
    if sold_flag or available_flag or _is_sold(status, title, description):
        return None
    listed_price = _price_to_int(
        _first(source, "listed_price", "price", "prix", "sale_price", "amount")
    )
    if listed_price is None or listed_price <= 0:
        return None
    explicit_min = _price_to_int(
        _first(source, "min_sell_price", "minimum_price", "min_price", "prix_minimum")
    )
    min_sell_price = (
        explicit_min
        if explicit_min is not None
        else int(round(listed_price * (1 - discount_pct / 100)))
    )
    cost_price = _price_to_int(_first(source, "cost_price", "cost", "purchase_price"))
    keywords = _first(source, "match_keywords", "keywords", default=_keywords(title))
    if not isinstance(keywords, list):
        keywords = _keywords(title)
    keywords = list(dict.fromkeys(str(word).strip().casefold() for word in keywords if str(word).strip()))
    shipping = _first(source, "shipping_allowed", "shipping", "delivery", default=False)
    if isinstance(shipping, str):
        shipping = shipping.casefold() in {"true", "yes", "oui", "1"}
    return {
        "match_keywords": keywords,
        "title": title,
        "cost_price": cost_price,
        "listed_price": listed_price,
        "min_sell_price": min_sell_price,
        "shipping_allowed": bool(shipping),
        "location": str(_first(source, "location", "city", "ville", default=default_location)),
        "specs_summary": description[:1500],
        "condition": str(_first(source, "condition", "etat", default="À vérifier")),
        "source": "webpc",
    }


def parse_inventory_json(
    payload: object,
    *,
    discount_pct: float = 10.0,
    default_location: str = "Lamballe",
) -> list[dict[str, object]]:
    if isinstance(payload, list):
        records = payload
    elif isinstance(payload, dict):
        records = _first(payload, "sell_inventory", "inventory", "pcs", "products", "items", "data")
        if isinstance(records, dict):
            records = _first(records, "sell_inventory", "inventory", "pcs", "products", "items")
    else:
        return []
    if not isinstance(records, list):
        return []
    result = []
    for record in records:
        if isinstance(record, dict):
            normalized = _normalize_record(
                record, discount_pct=discount_pct, default_location=default_location
            )
            if normalized:
                result.append(normalized)
    return result


def _has_inventory_shape(payload: object) -> bool:
    if isinstance(payload, list):
        return all(isinstance(item, dict) for item in payload)
    if not isinstance(payload, dict):
        return False
    for key in ("sell_inventory", "inventory", "pcs", "products", "items", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return all(isinstance(item, dict) for item in value)
        if isinstance(value, dict) and _has_inventory_shape(value):
            return True
    return False


def parse_inventory_html(
    document: str,
    *,
    discount_pct: float = 10.0,
    default_location: str = "Lamballe",
) -> list[dict[str, object]]:
    parser = _DocumentParser()
    parser.feed(document)
    parser.close()
    root = parser.root
    candidates: list[_Node] = []
    for node in root.descendants():
        attrs = " ".join(
            [node.tag, str(node.attrs.get("class", "")), str(node.attrs.get("id", ""))]
        ).casefold()
        if node.tag in {"article", "li"} or any(
            marker in attrs for marker in ("product", "pc-card", "computer-card", "annonce")
        ):
            candidates.append(node)

    records: list[dict[str, object]] = []
    consumed_titles: set[str] = set()
    for node in candidates:
        descendants = list(node.descendants())
        headings = [
            child.text().strip()
            for child in descendants
            if child.tag in {"h1", "h2", "h3", "h4"}
        ]
        title = next((heading for heading in headings if heading), "")
        if not title or title.casefold() in consumed_titles:
            continue
        text = node.text()
        normalized = _normalize_record(
            {
                "title": title,
                "price": text,
                "description": text,
                "status": text,
            },
            discount_pct=discount_pct,
            default_location=default_location,
        )
        if normalized:
            records.append(normalized)
            consumed_titles.add(title.casefold())

    if records:
        return records

    # Minimal fallback for simple pages without identifiable product card wrappers.
    for heading in (
        node for node in root.descendants() if node.tag in {"h1", "h2", "h3", "h4"}
    ):
        title = heading.text().strip()
        if not title or title.casefold() in consumed_titles:
            continue
        parent = next((node for node in root.descendants() if heading in node.children), None)
        text = parent.text() if parent else title
        normalized = _normalize_record(
            {"title": title, "price": text, "description": text, "status": text},
            discount_pct=discount_pct,
            default_location=default_location,
        )
        if normalized:
            records.append(normalized)
            consumed_titles.add(title.casefold())
    return records


def _base_url(env: dict[str, str]) -> str:
    configured = env.get("WEBPC_URL", DEFAULT_URL)
    if configured == "":
        return ""
    try:
        parsed = urllib.parse.urlsplit(configured.strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password:
        return ""
    return configured.strip().rstrip("/") + "/"


def _discount_pct(env: dict[str, str]) -> float:
    try:
        value = float(env.get("WEBPC_DEFAULT_MAX_DISCOUNT_PCT", "10"))
    except ValueError:
        return 10.0
    return value if 0 <= value <= 100 else 10.0


def _fetch(url: str, token: str = "") -> tuple[bytes, str]:
    headers = {"User-Agent": "PChat-WebPC-Sync/1.0", "Accept": "application/json, text/html"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read(), response.headers.get("Content-Type", "")


def _load_uncached(env: dict[str, str]) -> tuple[list[dict[str, object]], bool]:
    base_url = _base_url(env)
    if not base_url:
        return [], True
    token = env.get("WEBPC_API_TOKEN", "").strip()
    endpoint = "api/internal/inventory" if token else "api/pcs"
    discount = _discount_pct(env)
    location = env.get("WEBPC_DEFAULT_LOCATION", "Lamballe")
    try:
        payload, content_type = _fetch(urllib.parse.urljoin(base_url, endpoint), token)
        if "json" in content_type.casefold() or payload.lstrip().startswith((b"{", b"[")):
            try:
                parsed = json.loads(payload.decode("utf-8"))
                records = parse_inventory_json(
                    parsed, discount_pct=discount, default_location=location
                )
                if _has_inventory_shape(parsed):
                    return records, True
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
    except (OSError, ValueError, urllib.error.URLError, TimeoutError):
        pass

    try:
        payload, _content_type = _fetch(base_url)
        document = payload.decode("utf-8", errors="replace")
        return (
            parse_inventory_html(
                document, discount_pct=discount, default_location=location
            ),
            True,
        )
    except (OSError, ValueError, urllib.error.URLError, TimeoutError):
        return [], False


def get_webpc_inventory(
    env: dict[str, str] | None = None,
    *,
    now: float | None = None,
) -> list[dict[str, object]]:
    """Fetch inventory with TTL cache and a stale-valid-cache fallback on errors."""
    env = os.environ if env is None else env
    try:
        base = _base_url(env)
    except (TypeError, ValueError):
        return []
    if not base:
        return []
    token = env.get("WEBPC_API_TOKEN", "").strip()
    token_key = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
    key = (base, token_key)
    current_time = time.monotonic() if now is None else now
    try:
        ttl = max(0, int(env.get("WEBPC_CACHE_SECONDS", "600")))
    except ValueError:
        ttl = 600
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and current_time - cached[0] < ttl:
            return [dict(item) for item in cached[1]]
    try:
        inventory, valid = _load_uncached(env)
    except Exception:
        inventory, valid = [], False
    with _CACHE_LOCK:
        if valid:
            _CACHE[key] = (current_time, [dict(item) for item in inventory])
            _LAST_VALID[key] = [dict(item) for item in inventory]
            return [dict(item) for item in inventory]
        stale = _LAST_VALID.get(key, [])
        return [dict(item) for item in stale]


def clear_webpc_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()
        _LAST_VALID.clear()
