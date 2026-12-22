"""Strict classification of Leboncoin emails."""

from __future__ import annotations

import email
import email.header
import email.policy
import email.utils
import html
import re
from dataclasses import asdict, dataclass
from typing import Iterable


SUBJECT_SEARCH_RE = re.compile(
    r"^\s*(?P<search>.+?)\s*:\s*(?P<count>\d+)\s+nouvea(?:u|ux)\s+r[eé]sultats?\s*$",
    re.IGNORECASE,
)
BUYER_SUBJECT_RE = re.compile(
    r'(?:Nouveau message pour|Un nouveau contact pour)\s+"(?P<title>[^"]+)"\s+sur leboncoin',
    re.IGNORECASE,
)
AD_URL_RE = re.compile(r"https?://(?:www\.)?leboncoin\.fr/vi/(?P<id>\d+)\.htm", re.IGNORECASE)


@dataclass
class ClassifiedEmail:
    category: str
    sender: str
    subject: str
    search_name: str
    listing_title: str
    ad_urls: list[str]
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


def decode_header(value: str | None) -> str:
    if not value:
        return ""
    chunks: list[str] = []
    for fragment, charset in email.header.decode_header(value):
        if isinstance(fragment, bytes):
            chunks.append(fragment.decode(charset or "utf-8", errors="replace"))
        else:
            chunks.append(fragment)
    return "".join(chunks)


def message_text(message: email.message.Message) -> str:
    parts = message.walk() if message.is_multipart() else (message,)
    chunks: list[str] = []
    for part in parts:
        if part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        payload = part.get_payload(decode=True)
        if payload is not None:
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        else:
            raw = part.get_payload()
            text = raw if isinstance(raw, str) else ""
        chunks.append(html.unescape(text))
    return "\n".join(chunks)


def clean_text(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text)
    return html.unescape(text)


def extract_ad_urls(body: str) -> list[str]:
    urls: list[str] = []
    for match in AD_URL_RE.finditer(body):
        url = f"https://www.leboncoin.fr/vi/{match.group('id')}.htm"
        if url not in urls:
            urls.append(url)
    return urls


def sender_address(message: email.message.Message) -> str:
    _name, address = email.utils.parseaddr(message.get("From", "") or "")
    return address.strip().casefold()


def classify_email(
    message: email.message.Message | str | None = None,
    subject: str | None = None,
    sender: str | None = None,
    body: str = "",
) -> ClassifiedEmail:
    if isinstance(message, email.message.Message):
        sender_value = sender_address(message)
        subject_value = decode_header(message.get("Subject", ""))
        body_value = message_text(message)
    elif isinstance(message, str):
        sender_value = (sender or "").strip().casefold()
        subject_value = (subject or "").strip()
        body_value = message if not body else body
    else:
        sender_value = (sender or "").strip().casefold()
        subject_value = (subject or "").strip()
        body_value = body

    body_plain = clean_text(body_value)
    ad_urls = extract_ad_urls(body_plain)

    if sender_value == "no.reply@leboncoin.fr":
        search_match = SUBJECT_SEARCH_RE.match(subject_value)
        if search_match:
            search_name = search_match.group("search").strip()
            body_fold = body_plain.casefold()
            has_marker = (
                "correspondant à votre recherche" in body_fold
                or "voir le résultat :" in body_fold
                or "voir les résultats :" in body_fold
            )
            if has_marker and ad_urls:
                from os import getenv

                configured = [item.strip().casefold() for item in getenv("SAVED_SEARCH_FILTER", "").split(",") if item.strip()]
                if not configured or search_name.casefold() in configured:
                    return ClassifiedEmail("saved_search_alert", sender_value, subject_value, search_name, "", ad_urls, "saved search alert matched")

        lower_subject = subject_value.casefold()
        order_markers = (
            "s'est vendu", "récapitulatif de votre commande", "confirmation d'envoi",
            "disponibilité de votre commande", "qr code de dépôt", "a bien été envoyé",
            "a bien été reçu", "disponible en point de retrait", "confirmation de réception",
            "a été annulée",
        )
        if any(marker in lower_subject for marker in order_markers):
            return ClassifiedEmail("order_or_sale", sender_value, subject_value, "", "", [], "order or sale notification")
        listing_markers = ("est en ligne", "suppression de vos annonces", "a été refusée", "renouvelez votre annonce")
        if any(marker in lower_subject for marker in listing_markers):
            return ClassifiedEmail("listing_status", sender_value, subject_value, "", "", [], "listing status notification")

    if sender_value.endswith("@messagerie.leboncoin.fr"):
        buyer_match = BUYER_SUBJECT_RE.search(subject_value)
        if buyer_match:
            return ClassifiedEmail("buyer_message", sender_value, subject_value, "", buyer_match.group("title").strip(), [], "buyer message matched")

    lower_subject = subject_value.casefold()
    if "nouvelle annonce de " in lower_subject:
        reason = "seller follow alert"
    elif "nouvel appareil détecté" in lower_subject or "données personnelles" in lower_subject:
        reason = "security or data notification"
    elif sender_value in {"info@news.leboncoin.fr", "enquete@satisfaction.leboncoin.fr"} or sender_value.endswith(("trustpilotmail.com", "qemailserver.com")):
        reason = "marketing or survey notification"
    elif sender_value == "leboncoin" or not sender_value:
        reason = "spoofed or missing sender"
    else:
        reason = "sender or subject not recognized"
    return ClassifiedEmail("ignored", sender_value, subject_value, "", "", ad_urls, reason)


def classify_message(message: email.message.Message) -> ClassifiedEmail:
    return classify_email(message)
