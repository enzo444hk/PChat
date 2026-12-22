#!/usr/bin/env python3
"""IMAP, price-safe negotiation drafts, and guarded Playwright messaging."""

from __future__ import annotations

import base64
import binascii
import email.utils
import hashlib
import json
import math
import os
import re
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from alert_bot import log, start_health_server
from classifier import classify_email, decode_mime_header, extract_message_text
from common import (
    StateStore,
    env_int,
    imap_batch,
    load_pricing_config,
)
from negotiator import Decision, negotiate
from notifier import notify_event


# Generic selectors: inspect them with F12 on the actual Leboncoin UI before use.
CONTACT_BTN_PATTERN = re.compile(r"contacter|envoyer un message", re.IGNORECASE)
TEXTAREA_SELECTOR = "textarea"
SEND_BTN_PATTERN = re.compile(r"envoyer", re.IGNORECASE)
MESSAGES_URL = "https://www.leboncoin.fr/messages"
PAGE_TIMEOUT_MS = 25_000
PRICE_PATTERN = re.compile(r"(?<!\d)(\d[\d\s]*(?:[.,]\d{1,2})?)\s*(?:€|eur(?:os)?)", re.I)
BLOCK_MARKERS = (
    "captcha-delivery.com",
    "datadome",
    "captcha",
    "accès refusé",
    "access denied",
    "vérifier que vous êtes humain",
)


class SiteBlocked(RuntimeError):
    pass


class AmbiguousSend(RuntimeError):
    pass


def install_storage_state(state_dir: Path) -> Path | None:
    encoded = os.getenv("LBC_STORAGE_STATE_B64", "")
    if not encoded.strip():
        log("WARN", "LBC_STORAGE_STATE_B64 absent : session Playwright non injectée.")
        return None
    try:
        decoded = base64.b64decode("".join(encoded.split()), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("LBC_STORAGE_STATE_B64 n'est pas un base64 valide") from exc
    try:
        state = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("LBC_STORAGE_STATE_B64 ne contient pas un JSON valide") from exc
    if not isinstance(state, dict) or not isinstance(state.get("cookies", []), list):
        raise ValueError("Le JSON de LBC_STORAGE_STATE_B64 n'a pas le format Playwright attendu")
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "storage_state.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(decoded)
    return path


def _email_key(message, raw: bytes) -> str:
    message_id = decode_mime_header(str(message.get("Message-ID", ""))).strip()
    return message_id or hashlib.sha256(raw).hexdigest()


def _extract_price(text: str) -> int | None:
    match = PRICE_PATTERN.search(text)
    if not match:
        return None
    digits = match.group(1).strip().replace(" ", "")
    if "," in digits:
        digits = digits.replace(".", "").replace(",", ".")
    elif "." in digits and len(digits.rsplit(".", 1)[-1]) != 2:
        digits = digits.replace(".", "")
    try:
        return int(float(digits))
    except ValueError:
        return None


def _check_block(page: Any, response: Any) -> None:
    if response is not None and response.status in {403, 429}:
        raise SiteBlocked(f"HTTP {response.status}")
    url = str(getattr(page, "url", "")).casefold()
    if "captcha-delivery.com" in url:
        raise SiteBlocked("DataDome/captcha-delivery.com détecté")
    try:
        if (
            page.locator('iframe[src*="captcha-delivery.com"]').count()
            or page.locator('a[href*="captcha-delivery.com"]').count()
        ):
            raise SiteBlocked("DataDome/captcha-delivery.com détecté dans la page")
    except SiteBlocked:
        raise
    except Exception:
        pass
    if re.search(r"/(?:login|connexion)(?:[/?#]|$)", url):
        raise SiteBlocked("redirection vers la connexion; session probablement expirée")
    try:
        body = page.locator("body").inner_text(timeout=5000).casefold()
    except Exception:
        body = ""
    marker = next((value for value in BLOCK_MARKERS if value in body), None)
    if marker:
        raise SiteBlocked(f"marqueur de blocage détecté: {marker}")


def _listing_details(page: Any, response: Any) -> tuple[str, int | None, str]:
    _check_block(page, response)
    title = ""
    try:
        title = page.locator("h1").first.inner_text(timeout=5000).strip()
    except Exception:
        title = page.title().strip()
    body = page.locator("body").inner_text(timeout=5000)
    price = _extract_price(body)
    description = ""
    for selector in ("[data-qa-id='adview_description_container']", "main"):
        try:
            description = page.locator(selector).first.inner_text(timeout=3000).strip()
            if description:
                break
        except Exception:
            continue
    return title[:300], price, description[:6000]


def _conversation_context(
    page: Any, listing_title: str
) -> tuple[list[dict[str, str]], bool | None]:
    _check_block(page, None)
    if re.search(r"/(?:login|connexion)(?:[/?#]|$)", str(page.url), re.I):
        raise SiteBlocked("session expirée ou connexion requise")
    matching = page.get_by_text(listing_title, exact=False).first
    matching.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    matching.click(timeout=PAGE_TIMEOUT_MS)
    page.wait_for_load_state("domcontentloaded", timeout=PAGE_TIMEOUT_MS)
    _check_block(page, None)
    bubbles = page.locator(
        '[data-testid*="message"], [class*="message"], [role="listitem"]'
    )
    all_texts = bubbles.all_inner_texts()
    texts = all_texts[-10:]
    start_index = len(all_texts) - len(texts)
    turns: list[dict[str, str]] = []
    for index, text in enumerate(texts):
        if not text.strip():
            continue
        try:
            bubble = bubbles.nth(start_index + index)
            author = (
                bubble.get_attribute("data-author")
                or bubble.get_attribute("aria-label")
                or ""
            ).strip()
        except Exception:
            author = ""
        turns.append({"author": author or "unknown", "text": text[:1000]})
    if not turns:
        return [], None
    last = bubbles.last
    try:
        author = (
            last.get_attribute("data-author")
            or last.get_attribute("aria-label")
            or ""
        ).casefold()
    except Exception:
        author = ""
    if not author:
        return turns, None
    own_markers = ("vous", "moi", "sent", "outgoing")
    incoming_markers = ("acheteur", "buyer", "interlocuteur", "received", "incoming")
    if any(marker in author for marker in own_markers):
        return turns, True
    if any(marker in author for marker in incoming_markers):
        return turns, False
    return turns, None


def _fill_and_maybe_send(page: Any, decision: Decision, auto_send: bool, listing_id: str) -> str:
    if decision.action != "send" or not decision.message:
        return "escalated"
    textarea = page.locator(TEXTAREA_SELECTOR).first
    textarea.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
    textarea.fill(decision.message, timeout=PAGE_TIMEOUT_MS)
    if not auto_send:
        return "dry_run"
    send_attempted = True
    try:
        page.get_by_role("button", name=SEND_BTN_PATTERN).last.click(timeout=PAGE_TIMEOUT_MS)
    except Exception as exc:
        if send_attempted:
            raise AmbiguousSend(f"Résultat d'envoi ambigu pour {listing_id}: {exc}") from exc
        raise
    return "sent"


def _template_buy_draft(search_name: str, title: str) -> Decision:
    target = title or search_name
    message = (
        f"Bonjour, votre annonce « {target[:100]} » m'intéresse. "
        "Est-elle toujours disponible ? Pouvez-vous me confirmer son état et les modalités d'envoi ?"
    )
    if len(message) > int(os.getenv("MAX_MESSAGE_LENGTH", "450")):
        message = "Bonjour, votre annonce m'intéresse. Est-elle toujours disponible et quel est son état ?"
    return Decision("escalate_human", message, None, "draft_for_manual_review", "buy")


def _make_decision(
    category: str,
    classification,
    *,
    pricing: dict[str, object] | None,
    title: str = "",
    price: int | None = None,
    description: str = "",
    buyer_message: str = "",
    conversation: list[dict[str, str]] | None = None,
    url: str = "",
) -> Decision:
    if category == "saved_search_alert":
        decision = negotiate(
            "buy",
            pricing=pricing,
            search_name=classification.search_name or "",
            listing_title=title,
            listing_price=price,
            listing_description=description,
            listing_url=url,
        )
        if decision.reason != "gemini_api_key_missing":
            return decision
        return _template_buy_draft(classification.search_name or "", title)

    decision = negotiate(
        "sell",
        pricing=pricing,
        listing_title=classification.listing_title or "",
        buyer_message=buyer_message,
        conversation=conversation,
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


def _notify_decision(
    category: str,
    title: str,
    url: str,
    decision: Decision,
    status: str,
) -> None:
    notify_event(
        category,
        "sent_message" if status == "sent" else (
            "buy_alert" if category == "saved_search_alert" else "escalated"
        ),
        title,
        url=url,
        price=decision.proposed_price,
        message=decision.message,
        status=status,
        reason=decision.reason,
        details={"decision": decision.as_dict()},
    )


def _circuit_draft(
    page: Any,
    category: str,
    classification,
    pricing: dict[str, object] | None,
    url: str,
    email_body: str,
) -> Decision:
    if category == "saved_search_alert":
        return _make_decision(category, classification, pricing=pricing, url=url, description=email_body)
    return negotiate(
        "sell",
        pricing=pricing,
        listing_title=classification.listing_title or "",
        buyer_message=email_body[-2000:],
    )


def process_item(
    item,
    mark_seen,
    config: dict[str, object],
    state: StateStore,
    context: Any,
    pricing: dict[str, object] | None,
    auto_send: bool,
) -> None:
    message = item.message
    mail_key = _email_key(message, item.raw)
    subject = decode_mime_header(str(message.get("Subject", "")))
    if state.contains("seen_mail_ids", mail_key):
        mark_seen(item.uid)
        return
    classification = classify_email(message, os.getenv("SAVED_SEARCH_FILTER", ""))
    category = classification.category
    body = extract_message_text(message)
    if category == "ignored":
        log("INFO", f"{classification.reason}: sujet={subject[:120]!r}")
        state.add("seen_mail_ids", mail_key)
        mark_seen(item.uid)
        return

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
        mark_seen(item.uid)
        return

    links = classification.ad_urls or [""]
    for url in links:
        listing_id = url.rsplit("/", 1)[-1].removesuffix(".htm") if url else ""
        dedupe_key = listing_id or mail_key
        if state.contains("seen_ad_ids", dedupe_key) or state.contains("replied_message_keys", mail_key):
            log("INFO", f"duplicate_listing_or_reply: key={dedupe_key}")
            continue

        permitted, rate_reason = state.can_send(
            time.time(),
            env_int("MAX_AUTO_MESSAGES_PER_HOUR", 5, 1),
            env_int("MAX_AUTO_MESSAGES_PER_DAY", 20, 1),
            env_int("MIN_SECONDS_BETWEEN_SENDS", 90, 0),
        )
        circuit_open = state.circuit_is_open()
        if circuit_open or not permitted:
            decision = _circuit_draft(
                None,
                category,
                classification,
                pricing,
                url,
                body,
            )
            reason = "circuit_breaker_active" if circuit_open else rate_reason
            decision = Decision("escalate_human", decision.message, decision.proposed_price, reason, decision.mode)
            _notify_decision(category, classification.listing_title or subject, url, decision, "escalated")
            state.add("seen_ad_ids", dedupe_key)
            if category == "buyer_message":
                state.add("replied_message_keys", mail_key)
            continue

        page = context.new_page()
        decision: Decision
        status = "escalated"
        listing_title = classification.listing_title or classification.search_name or subject
        try:
            conversation: list[dict[str, str]] = []
            buyer_message = body[:3000]
            price: int | None = None
            description = ""
            if category == "saved_search_alert":
                response = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                title, price, description = _listing_details(page, response)
                listing_title = title or listing_title
            else:
                response = page.goto(MESSAGES_URL, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                _check_block(page, response)
                conversation, last_is_ours = _conversation_context(
                    page, classification.listing_title or ""
                )
                if last_is_ours is None:
                    decision = Decision(
                        "escalate_human", "", None,
                        "last_message_author_unknown", "sell",
                    )
                    _notify_decision(category, listing_title, url, decision, "escalated")
                    state.add("replied_message_keys", mail_key)
                    continue
                if last_is_ours:
                    decision = Decision("ignore", "", None, "last_message_is_ours", "sell")
                    _notify_decision(category, listing_title, url, decision, "ignored")
                    state.add("seen_ad_ids", dedupe_key)
                    state.add("replied_message_keys", mail_key)
                    continue
                max_turns = env_int("MAX_CONVERSATION_TURNS", 4, 1)
                thread_key = hashlib.sha256(
                    (classification.listing_title or "").casefold().encode("utf-8")
                ).hexdigest()
                if state.conversation_turns(thread_key) >= max_turns:
                    decision = Decision("escalate_human", "", None, "max_conversation_turns", "sell")
                    _notify_decision(category, listing_title, url, decision, "escalated")
                    state.add("replied_message_keys", mail_key)
                    continue
            decision = _make_decision(
                category,
                classification,
                pricing=pricing,
                title=listing_title,
                price=price,
                description=description,
                buyer_message=buyer_message,
                conversation=conversation if category == "buyer_message" else None,
                url=url,
            )

            if decision.action == "send":
                allowed, reason = state.can_send(
                    time.time(),
                    env_int("MAX_AUTO_MESSAGES_PER_HOUR", 5, 1),
                    env_int("MAX_AUTO_MESSAGES_PER_DAY", 20, 1),
                    env_int("MIN_SECONDS_BETWEEN_SENDS", 90, 0),
                )
                if not allowed:
                    decision = Decision("escalate_human", decision.message, decision.proposed_price, reason, decision.mode)
            if decision.action == "send":
                if category == "saved_search_alert":
                    page.get_by_role("button", name=CONTACT_BTN_PATTERN).first.click(
                        timeout=PAGE_TIMEOUT_MS
                    )
                status = _fill_and_maybe_send(page, decision, auto_send, dedupe_key)
                if status in {"sent", "dry_run"}:
                    # Persist the dedupe key before any later operation can fail.
                    state.add("seen_ad_ids", dedupe_key)
                    if category == "buyer_message":
                        state.add("replied_message_keys", mail_key)
                if status == "sent":
                    state.record_send(time.time())
                    if category == "buyer_message":
                        thread_key = hashlib.sha256(
                            (classification.listing_title or "").casefold().encode("utf-8")
                        ).hexdigest()
                        state.increment_turns(
                            thread_key, env_int("MAX_CONVERSATION_TURNS", 4, 1)
                        )
            else:
                status = "escalated" if decision.action == "escalate_human" else "ignored"
            _notify_decision(category, listing_title, url, decision, status)
            state.add("seen_ad_ids", dedupe_key)
            if category == "buyer_message":
                state.add("replied_message_keys", mail_key)
        except (SiteBlocked, AmbiguousSend) as exc:
            until = time.time() + env_int("BLOCK_COOLDOWN_MINUTES", 60, 1) * 60
            state.set_circuit_breaker(until)
            if isinstance(exc, AmbiguousSend):
                decision = Decision(
                    "escalate_human",
                    decision.message if "decision" in locals() else "",
                    None,
                    "ambiguous_send_result",
                    "buy" if category == "saved_search_alert" else "sell",
                )
                status = "ambiguous"
                state.add("seen_ad_ids", dedupe_key)
                if category == "buyer_message":
                    state.add("replied_message_keys", mail_key)
            else:
                decision = _circuit_draft(
                    page, category, classification, pricing, url, body
                )
                status = "blocked"
            notify_event(
                "system",
                "circuit_breaker",
                "Leboncoin bloqué — action suspendue",
                url=url,
                message=decision.message,
                status=status,
                reason=str(exc),
                details={"cooldown_until": until, "category": category},
            )
            _notify_decision(category, listing_title, url, decision, status)
        finally:
            try:
                page.close()
            except Exception:
                pass

    state.add("seen_mail_ids", mail_key)
    mark_seen(item.uid)


def run() -> int:
    try:
        state_dir = Path(os.getenv("STATE_DIR", "/tmp/lbc"))
        state_dir.mkdir(parents=True, exist_ok=True)
        state_path = state_dir / "lbc_seen.json"
        max_age = float(os.getenv("MAX_EMAIL_AGE_HOURS", "6"))
        if not math.isfinite(max_age) or max_age <= 0:
            raise ValueError("MAX_EMAIL_AGE_HOURS doit être positif")
        mark_as_seen = os.getenv("MARK_AS_SEEN", "true").strip().casefold()
        if mark_as_seen not in {"true", "false"}:
            raise ValueError("MARK_AS_SEEN doit valoir true ou false")
        auto_send_value = os.getenv("AUTO_SEND", "false").strip().casefold()
        if auto_send_value not in {"true", "false"}:
            raise ValueError("AUTO_SEND doit valoir true ou false")
        missing = [
            name for name in ("EMAIL_USER", "EMAIL_PASS")
            if not os.getenv(name, "").strip()
        ]
        if missing:
            raise ValueError("Variables obligatoires absentes : " + ", ".join(missing))
        config = {
            "imap_server": os.getenv("IMAP_SERVER", "imap.gmail.com"),
            "imap_port": env_int("IMAP_PORT", 993, 1),
            "email_user": os.environ["EMAIL_USER"].strip(),
            "email_pass": os.environ["EMAIL_PASS"],
            "mark_as_seen": mark_as_seen == "true",
        }
        if not config["email_user"] or not config["email_pass"]:
            raise ValueError("EMAIL_USER et EMAIL_PASS sont obligatoires")
        poll_seconds = env_int("POLL_SECONDS", 30, 1)
        start_health_server(os.getenv("PORT"))
        storage_path = install_storage_state(state_dir)
        pricing = load_pricing_config()
    except (OSError, ValueError, KeyError) as exc:
        log("ERROR", str(exc))
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("ERROR", "Playwright absent : installez requirements.txt.")
        return 2

    stop_event = threading.Event()

    def request_stop(_signum: int, _frame: object) -> None:
        log("INFO", "Signal d'arrêt reçu.")
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    auto_send = auto_send_value == "true"
    log("WARN" if auto_send else "INFO", f"AUTO_SEND={'true' if auto_send else 'false'}")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        options: dict[str, object] = {
            "locale": "fr-FR",
            "viewport": {"width": 1280, "height": 800},
        }
        if storage_path:
            options["storage_state"] = str(storage_path)
        context = browser.new_context(**options)
        state = StateStore(state_path)
        try:
            while not stop_event.is_set():
                try:
                    with imap_batch(config, max_age) as (emails, mark_seen):
                        for item in emails:
                            try:
                                process_item(
                                    item, mark_seen, config, state, context,
                                    pricing, auto_send,
                                )
                            except Exception as exc:
                                log(
                                    "ERROR",
                                    f"Courriel non marqué comme lu après erreur: "
                                    f"{type(exc).__name__}: {exc}",
                                )
                                notify_event(
                                    "system",
                                    "processing_error",
                                    "Erreur de traitement e-mail",
                                    status="error",
                                    reason=f"{type(exc).__name__}: {exc}",
                                )
                except Exception as exc:
                    log("ERROR", f"Erreur IMAP: {type(exc).__name__}: {exc}")
                    notify_event(
                        "system", "imap_error", "Erreur IMAP",
                        status="error", reason=f"{type(exc).__name__}: {exc}",
                    )
                stop_event.wait(poll_seconds)
        finally:
            context.close()
            browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
