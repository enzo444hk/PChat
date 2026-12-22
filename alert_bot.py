#!/usr/bin/env python3
"""IMAP watcher without Playwright; sends classified events and drafts to Discord."""

from __future__ import annotations

import email.header
import email.utils
import hashlib
import html
import json
import math
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable

from classifier import classify_email, decode_mime_header, extract_message_text
from common import (
    MAX_STATE_IDS,
    StateStore,
    env_int,
    imap_batch,
    load_pricing_config,
)
from negotiator import Decision, negotiate
from notifier import notify_event


URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
URL_TRAILING_PUNCTUATION = ".,;:!?)]}"


def log(level: str, message: str) -> None:
    print(f"[{level}] {message}", flush=True)


def find_ad_links(text: str, ad_url_regex: str | re.Pattern[str]) -> list[tuple[str, str]]:
    pattern = re.compile(ad_url_regex) if isinstance(ad_url_regex, str) else ad_url_regex
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for candidate in extract_urls(text):
        match = pattern.search(candidate)
        if match:
            listing_id = match.group(1) if match.lastindex else match.group(0)
            if listing_id not in seen:
                result.append((listing_id, candidate))
                seen.add(listing_id)
    return result


def extract_urls(text: str) -> list[str]:
    result: list[str] = []
    for url in URL_REGEX.findall(html.unescape(text)):
        url = url.rstrip(URL_TRAILING_PUNCTUATION)
        if url not in result:
            result.append(url)
    return result


def extract_saved_search_ads(text: str) -> list[tuple[str, str]]:
    from classifier import extract_ad_urls

    return [
        (url.rsplit("/", 1)[-1].removesuffix(".htm"), url)
        for url in extract_ad_urls(text)
    ]


def extract_link_domains(text: str) -> list[str]:
    domains: list[str] = []
    for url in extract_urls(text):
        try:
            host = urllib.parse.urlsplit(url).hostname
        except ValueError:
            host = None
        if host and host not in domains:
            domains.append(host)
    return domains


def classify_saved_search_email(message, config: dict[str, object]):
    classification = classify_email(
        message, str(config.get("saved_search_filter", ""))
    )
    if classification.category != "saved_search_alert":
        sender = email.utils.parseaddr(
            decode_mime_header(str(message.get("From", "")))
        )[1].strip().casefold()
        reason = classification.reason
        if sender != "no.reply@leboncoin.fr":
            reason = "ignored_sender"
        elif reason not in {"ignored_body", "no_listing_url", "filtered_search_name"}:
            reason = "ignored_subject"
        return [], reason
    return [
        (url.rsplit("/", 1)[-1].removesuffix(".htm"), url)
        for url in classification.ad_urls
    ], None


def imap_internal_date(metadata: bytes):
    from common import parse_internal_date

    return parse_internal_date(metadata)


def is_recent_email(received_at, started_at: datetime) -> bool:
    if received_at is None:
        return False
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    return received_at.astimezone(timezone.utc) >= started_at.astimezone(timezone.utc)


def load_state(state_path: str | Path) -> list[str]:
    from common import load_state as _load_state

    return _load_state(state_path)


def save_state(state_path: str | Path, seen_ids: list[str]) -> None:
    from common import save_state as _save_state

    _save_state(state_path, seen_ids)


def decode_mime_header_compat(value: str | None) -> str:
    return decode_mime_header(value)


def _decode_part(part) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _parse_message(raw_message: bytes):
    import email
    import email.policy

    return email.message_from_bytes(raw_message, policy=email.policy.default)


def start_health_server(port: str | int | None) -> None:
    if port is None or str(port).strip() == "":
        return
    try:
        port_number = int(port)
    except ValueError as exc:
        raise ValueError("PORT doit être un entier") from exc
    if not 0 < port_number < 65536:
        raise ValueError("PORT doit être entre 1 et 65535")

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/":
                self.send_error(404)
                return
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = HTTPServer(("0.0.0.0", port_number), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def _email_key(message, raw: bytes) -> str:
    message_id = decode_mime_header(str(message.get("Message-ID", ""))).strip()
    return message_id or hashlib.sha256(raw).hexdigest()


def _draft(
    classification,
    url: str,
    pricing: dict[str, object] | None,
    text: str,
) -> Decision:
    if classification.category == "saved_search_alert":
        decision = negotiate(
            "buy",
            pricing=pricing,
            search_name=classification.search_name or "",
            listing_title=classification.search_name or "",
            listing_description=text[:4000],
            listing_url=url,
        )
        if decision.reason != "gemini_api_key_missing":
            return decision
        return Decision(
            "escalate_human",
            (
                f"Bonjour, je vous contacte au sujet de « {classification.search_name} ». "
                f"Est-elle toujours disponible ? "
                f"Pouvez-vous me confirmer son état et les modalités d'envoi ou de remise en main propre ?"
            ),
            None,
            "gemini_api_key_missing_template",
            "buy",
        )
    decision = negotiate(
        "sell",
        pricing=pricing,
        listing_title=classification.listing_title or "",
        buyer_message=text[:3000],
    )
    if decision.reason != "gemini_api_key_missing":
        return decision
    title = classification.listing_title or "votre annonce"
    return Decision(
        "escalate_human",
        f"Bonjour, merci pour votre message au sujet de « {title[:100]} ». "
        "Je vérifie les informations et vous réponds ici.",
        None,
        "gemini_api_key_missing_template",
        "sell",
    )


def process_cycle(config: dict[str, object], state: StateStore) -> int:
    max_age = float(os.getenv("MAX_EMAIL_AGE_HOURS", "6"))
    if not math.isfinite(max_age) or max_age <= 0:
        raise ValueError("MAX_EMAIL_AGE_HOURS doit être supérieur à zéro")
    pricing = load_pricing_config()
    processed = 0
    with imap_batch(config, max_age) as (emails, mark_seen):
        for item in emails:
            message = item.message
            mail_key = _email_key(message, item.raw)
            subject = decode_mime_header(str(message.get("Subject", "")))
            if state.contains("seen_mail_ids", mail_key):
                if bool(config.get("mark_as_seen", True)):
                    mark_seen(item.uid)
                continue
            classification = classify_email(
                message, os.getenv("SAVED_SEARCH_FILTER", "")
            )
            category = classification.category
            if category == "ignored":
                log("INFO", f"{classification.reason}: sujet={subject[:120]!r}")
                state.add("seen_mail_ids", mail_key)
                if bool(config.get("mark_as_seen", True)):
                    mark_seen(item.uid)
                processed += 1
                continue
            body = extract_message_text(message)
            if category in {"order_or_sale", "listing_status"}:
                notify_event(
                    category,
                    category,
                    subject,
                    message=body[:1500],
                    status="informative",
                    reason=classification.reason,
                )
                state.add("seen_mail_ids", mail_key)
                if bool(config.get("mark_as_seen", True)):
                    mark_seen(item.uid)
                processed += 1
                continue

            urls = classification.ad_urls or [""]
            for url in urls:
                listing_id = url.rsplit("/", 1)[-1].removesuffix(".htm") if url else ""
                if listing_id and state.contains("seen_ad_ids", listing_id):
                    log("INFO", f"duplicate_listing: id={listing_id}")
                    continue
                decision = _draft(classification, url, pricing, body)
                if decision.action == "send":
                    decision = Decision(
                        "escalate_human",
                        decision.message,
                        decision.proposed_price,
                        "manual_mode_only",
                        decision.mode,
                    )
                notify_event(
                    category,
                    "buy_alert" if category == "saved_search_alert" else "escalated",
                    classification.listing_title or classification.search_name or subject,
                    url=url,
                    price=decision.proposed_price,
                    message=decision.message,
                    status=decision.action,
                    reason=decision.reason,
                    details={"decision": decision.as_dict()},
                )
                if listing_id:
                    state.add("seen_ad_ids", listing_id)
                if category == "buyer_message":
                    state.add("replied_message_keys", mail_key)
            state.add("seen_mail_ids", mail_key)
            if bool(config.get("mark_as_seen", True)):
                mark_seen(item.uid)
            processed += 1
    return processed


def load_config(require_webhook: bool = False) -> dict[str, object]:
    required = ("EMAIL_USER", "EMAIL_PASS")
    missing = [key for key in required if not os.getenv(key, "").strip()]
    if missing:
        raise ValueError("Variables obligatoires absentes : " + ", ".join(missing))
    state_dir = Path(os.getenv("STATE_DIR", "/tmp/lbc"))
    state_dir.mkdir(parents=True, exist_ok=True)
    mark_as_seen = os.getenv("MARK_AS_SEEN", "true").strip().casefold()
    if mark_as_seen not in {"true", "false"}:
        raise ValueError("MARK_AS_SEEN doit valoir true ou false")
    return {
        "imap_server": os.getenv("IMAP_SERVER", "imap.gmail.com"),
        "imap_port": env_int("IMAP_PORT", 993, 1),
        "email_user": os.environ["EMAIL_USER"].strip(),
        "email_pass": os.environ["EMAIL_PASS"],
        "poll_seconds": env_int("POLL_SECONDS", 30, 1),
        "mark_as_seen": mark_as_seen == "true",
        "state_path": state_dir / "lbc_seen.json",
    }


def run() -> int:
    try:
        config = load_config()
        start_health_server(os.getenv("PORT"))
    except (OSError, ValueError) as exc:
        log("ERROR", str(exc))
        return 2
    state = StateStore(config["state_path"])  # type: ignore[arg-type]
    log("INFO", "Veille IMAP légère démarrée.")
    while True:
        try:
            count = process_cycle(config, state)
            if count:
                log("INFO", f"{count} courriel(s) traité(s)")
        except Exception as exc:
            log("ERROR", f"Erreur de cycle IMAP : {type(exc).__name__}: {exc}")
        time.sleep(int(config["poll_seconds"]))


if __name__ == "__main__":
    raise SystemExit(run())
