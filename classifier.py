"""Strict, offline classification of Leboncoin notification emails."""

from __future__ import annotations

import email.header
import email.message
import email.utils
import html
from html.parser import HTMLParser
import re
import urllib.parse
from dataclasses import dataclass, field


EXPECTED_SENDER = "no.reply@leboncoin.fr"
SAVED_SEARCH_SUBJECT = re.compile(
    r"^\s*(?P<search>.+?)\s*:\s*(?P<count>\d+)\s+nouvea(?:u|ux)\s+r[eé]sultats?\s*$",
    re.IGNORECASE,
)
BUYER_SUBJECT = re.compile(
    r'^\s*(?:Nouveau message|Un nouveau contact)\s+pour\s+["“](?P<title>.+?)["”]'
    r"\s+sur\s+leboncoin\s*$",
    re.IGNORECASE,
)
LISTING_URL = re.compile(
    r"https?://(?:www\.)?leboncoin\.fr/vi/(\d+)\.htm",
    re.IGNORECASE,
)
URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
BODY_MARKER = re.compile(
    r"correspondant à votre recherche|voir les? résultats?\s*:",
    re.IGNORECASE,
)
ORDER_MARKERS = (
    "s'est vendu",
    "récapitulatif de votre commande",
    "confirmation d'envoi",
    "disponibilité de votre commande",
    "qr code de dépôt",
    "a bien été envoyé",
    "a bien été reçu",
    "disponible en point de retrait",
    "confirmation de réception",
    "a été annulée",
)
LISTING_MARKERS = (
    "est en ligne",
    "suppression de vos annonces",
    "a été refusée",
    "renouvelez votre annonce",
)
SECURITY_MARKERS = ("nouvel appareil détecté", "données personnelles")
SURVEY_DOMAINS = (
    "enquete@satisfaction.leboncoin.fr",
    "trustpilotmail.com",
    "qemailserver.com",
)


@dataclass(frozen=True)
class EmailClassification:
    category: str
    sender: str
    subject: str
    search_name: str | None = None
    listing_title: str | None = None
    ad_urls: list[str] = field(default_factory=list)
    reason: str = ""


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    fragments: list[str] = []
    for data, charset in email.header.decode_header(value):
        if isinstance(data, bytes):
            try:
                fragments.append(data.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                fragments.append(data.decode("utf-8", errors="replace"))
        else:
            fragments.append(data)
    return "".join(fragments)


def extract_message_text(message: email.message.Message) -> str:
    parts = message.walk() if message.is_multipart() else (message,)
    chunks: list[str] = []
    for part in parts:
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        if part.get_content_disposition() == "attachment":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            text = part.get_payload()
            if not isinstance(text, str):
                continue
        else:
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
        if part.get_content_type() == "text/html":
            chunks.append(_clean_html(text))
        else:
            chunks.append(html.unescape(text))
    return "\n".join(chunks)


def _clean_html(source: str) -> str:
    class TextExtractor(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.values: list[str] = []
            self.suppressed = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.casefold() in {"script", "style"}:
                self.suppressed += 1
            if tag.casefold() == "a" and self.suppressed == 0:
                href = next((value for name, value in attrs if name.casefold() == "href"), None)
                if href and href.casefold().startswith(("http://", "https://")):
                    self.values.append(href)

        def handle_endtag(self, tag: str) -> None:
            if tag.casefold() in {"script", "style"} and self.suppressed:
                self.suppressed -= 1

        def handle_data(self, data: str) -> None:
            if not self.suppressed:
                self.values.append(data)

    parser = TextExtractor()
    parser.feed(source)
    parser.close()
    return html.unescape("\n".join(parser.values))


def extract_ad_urls(body: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for candidate in URL_PATTERN.findall(html.unescape(body)):
        candidate = candidate.rstrip(".,;:!?)]}")
        try:
            parsed = urllib.parse.urlsplit(candidate)
        except ValueError:
            continue
        host = (parsed.hostname or "").casefold()
        authority = parsed.netloc.casefold()
        if (
            parsed.scheme.casefold() not in {"http", "https"}
            or host not in {"leboncoin.fr", "www.leboncoin.fr"}
            or authority not in {"leboncoin.fr", "www.leboncoin.fr"}
        ):
            continue
        match = re.fullmatch(r"/vi/(\d+)\.htm", parsed.path, re.IGNORECASE)
        if not match:
            continue
        listing_id = match.group(1)
        normalized = f"https://www.leboncoin.fr/vi/{listing_id}.htm"
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _address(message: email.message.Message) -> str:
    raw_from = decode_mime_header(str(message.get("From", "")))
    addresses = [
        address.strip().casefold()
        for _name, address in email.utils.getaddresses([raw_from])
        if address.strip()
    ]
    if len(addresses) != 1:
        return ""
    parsed = email.utils.parseaddr(raw_from)[1].strip().casefold()
    return parsed if parsed == addresses[0] else ""


def _filter_values(saved_search_filter: str | None) -> set[str]:
    if not saved_search_filter:
        return set()
    return {item.strip().casefold() for item in saved_search_filter.split(",") if item.strip()}


def classify_email(
    message: email.message.Message,
    saved_search_filter: str | None = None,
) -> EmailClassification:
    sender = _address(message)
    subject = decode_mime_header(str(message.get("Subject", ""))).strip()
    body = extract_message_text(message)
    body_folded = body.casefold()

    if sender.endswith("@messagerie.leboncoin.fr"):
        match = BUYER_SUBJECT.fullmatch(subject)
        if match:
            return EmailClassification(
                category="buyer_message",
                sender=sender,
                subject=subject,
                listing_title=match.group("title").strip(),
                reason="buyer_message",
            )
        return EmailClassification("ignored", sender, subject, reason="ignored_subject")

    if sender == EXPECTED_SENDER:
        searchable = subject.casefold() + "\n" + body_folded
        if any(marker in searchable for marker in SECURITY_MARKERS):
            return EmailClassification("ignored", sender, subject, reason="ignored_security")
        if any(marker in searchable for marker in ORDER_MARKERS):
            return EmailClassification("order_or_sale", sender, subject, reason="order_or_sale")
        if any(marker in searchable for marker in LISTING_MARKERS):
            return EmailClassification("listing_status", sender, subject, reason="listing_status")
        if re.match(r"^\s*Nouvelle annonce de\b", subject, re.IGNORECASE):
            return EmailClassification("ignored", sender, subject, reason="ignored_followed_seller")

        match = SAVED_SEARCH_SUBJECT.fullmatch(subject)
        if not match:
            return EmailClassification("ignored", sender, subject, reason="ignored_subject")
        search_name = match.group("search").strip()
        allowed = _filter_values(saved_search_filter)
        if allowed and search_name.casefold() not in allowed:
            return EmailClassification(
                "ignored",
                sender,
                subject,
                search_name=search_name,
                reason="filtered_search_name",
            )
        if not BODY_MARKER.search(body):
            return EmailClassification(
                "ignored", sender, subject, search_name=search_name, reason="ignored_body"
            )
        urls = extract_ad_urls(body)
        if not urls:
            return EmailClassification(
                "ignored", sender, subject, search_name=search_name, reason="no_listing_url"
            )
        return EmailClassification(
            "saved_search_alert",
            sender,
            subject,
            search_name=search_name,
            ad_urls=urls,
            reason="saved_search_alert",
        )

    if any(sender.endswith(domain) for domain in ("@news.leboncoin.fr",)):
        return EmailClassification("ignored", sender, subject, reason="ignored_marketing")
    if any(sender == address or sender.endswith(address.removeprefix("@")) for address in SURVEY_DOMAINS):
        return EmailClassification("ignored", sender, subject, reason="ignored_survey")
    if any(domain in sender for domain in ("trustpilotmail.com", "qemailserver.com")):
        return EmailClassification("ignored", sender, subject, reason="ignored_survey")
    return EmailClassification("ignored", sender, subject, reason="ignored_sender")
