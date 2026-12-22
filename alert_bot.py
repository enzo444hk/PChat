#!/usr/bin/env python3
"""Veille IMAP légère et notifications Discord pour les alertes Leboncoin."""

from __future__ import annotations

import email
import email.header
import email.policy
import html
import imaplib
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable

from classifier import classify_email


DEFAULT_AD_URL_REGEX = (
    r"https?://(?:www\.)?leboncoin\.fr/(?:ad/)?[a-zA-Z0-9_-]+/(\d+)(?:\.htm)?"
)
URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
URL_TRAILING_PUNCTUATION = ".,;:!?)]}"
MAX_STATE_IDS = 2000


def log(level: str, message: str) -> None:
    print(f"[{level}] {message}", flush=True)


def decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    decoded: list[str] = []
    for fragment, charset in email.header.decode_header(value):
        if isinstance(fragment, bytes):
            try:
                decoded.append(fragment.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                decoded.append(fragment.decode("utf-8", errors="replace"))
        else:
            decoded.append(fragment)
    return "".join(decoded)


def _decode_part(part: email.message.Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw_payload = part.get_payload()
        return raw_payload if isinstance(raw_payload, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def extract_message_text(message: email.message.Message) -> str:
    chunks: list[str] = []
    parts = message.walk() if message.is_multipart() else (message,)
    for part in parts:
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_content_type() not in {"text/plain", "text/html"}:
            continue
        if part.get_content_disposition() == "attachment":
            continue
        chunks.append(html.unescape(_decode_part(part)))
    return "\n".join(chunks)


def extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    for match in URL_REGEX.finditer(html.unescape(text)):
        url = match.group(0).rstrip(URL_TRAILING_PUNCTUATION)
        if url and url not in urls:
            urls.append(url)
    return urls


def find_ad_links(text: str, ad_url_regex: str | re.Pattern[str]) -> list[tuple[str, str]]:
    pattern = re.compile(ad_url_regex) if isinstance(ad_url_regex, str) else ad_url_regex
    ads: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for url in extract_urls(text):
        match = pattern.search(url)
        if not match:
            continue
        ad_id = match.group(1) if match.lastindex else match.group(0)
        if ad_id not in seen_ids:
            ads.append((ad_id, url))
            seen_ids.add(ad_id)
    return ads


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


def load_state(state_path: str | Path) -> list[str]:
    path = Path(state_path)
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    ids = data.get("seen_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError(f"Format d'état invalide dans {path}")
    return ids[-MAX_STATE_IDS:]


def save_state(state_path: str | Path, seen_ids: list[str]) -> None:
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    unique_ids = list(dict.fromkeys(seen_ids))[-MAX_STATE_IDS:]
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
            suffix=".tmp", delete=False,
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


class SeenState:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.ids = load_state(self.path)
        self._set = set(self.ids)

    def contains(self, kind: str, value: str) -> bool:
        return f"{kind}:{value}" in self._set

    def add(self, kind: str, value: str) -> None:
        item = f"{kind}:{value}"
        if item in self._set:
            return
        self.ids.append(item)
        self.ids = self.ids[-MAX_STATE_IDS:]
        self._set = set(self.ids)
        save_state(self.path, self.ids)


def post_discord(webhook: str, title: str, fields: list[tuple[str, str]]) -> None:
    embed_fields = [
        {"name": name[:256], "value": value[:1024] or "\u200b", "inline": False}
        for name, value in fields
    ]
    payload = {
        "embeds": [{"title": title[:256], "fields": embed_fields}],
        "allowed_mentions": {"parse": []},
    }
    request = urllib.request.Request(
        webhook,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "lbc-mail-alert/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        if response.status < 200 or response.status >= 300:
            raise urllib.error.HTTPError(
                webhook, response.status, "Réponse Discord inattendue", response.headers, None
            )


def start_health_server(port: str | int | None) -> None:
    if port is None or str(port).strip() == "":
        return
    try:
        port_number = int(port)
    except ValueError as exc:
        raise ValueError("PORT doit être un nombre entier") from exc
    if not 0 < port_number < 65536:
        raise ValueError("PORT doit être compris entre 1 et 65535")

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
    thread = threading.Thread(target=server.serve_forever, name="health-server", daemon=True)
    thread.start()
    log("INFO", f"Serveur de santé HTTP actif sur 0.0.0.0:{port_number}")


def _parse_message(raw_message: bytes) -> email.message.Message:
    return email.message_from_bytes(raw_message, policy=email.policy.default)


def process_imap_cycle(
    config: dict[str, object],
    handle_ad: Callable[[str, str, str], None],
) -> int:
    """Traite un lot d'e-mails; handle_ad reçoit (URL, ID annonce, sujet)."""
    state = SeenState(config["state_path"])  # type: ignore[arg-type]
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%d-%b-%Y")
    connection = imaplib.IMAP4_SSL(
        str(config["imap_server"]), int(config["imap_port"]), timeout=30
    )
    processed_ads = 0
    try:
        connection.login(str(config["email_user"]), str(config["email_pass"]))
        status, _ = connection.select("INBOX")
        if status != "OK":
            raise imaplib.IMAP4.error("Impossible de sélectionner INBOX")
        status, search_data = connection.uid("SEARCH", None, "UNSEEN", "SINCE", since)
        if status != "OK":
            raise imaplib.IMAP4.error("Échec de la recherche UID UNSEEN")
        uids = (search_data[0] or b"").split()

        for uid_bytes in uids:
            status, fetch_data = connection.uid("FETCH", uid_bytes, "(BODY.PEEK[])")
            if status != "OK":
                raise imaplib.IMAP4.error(f"Échec de lecture du message UID {uid_bytes!r}")
            raw_message = next(
                (item[1] for item in fetch_data if isinstance(item, tuple) and len(item) > 1),
                None,
            )
            if not isinstance(raw_message, bytes):
                log("ERROR", f"Réponse IMAP vide pour UID {uid_bytes.decode(errors='replace')}")
                continue

            message = _parse_message(raw_message)
            sender = decode_mime_header(str(message.get("From", "")))
            subject = decode_mime_header(str(message.get("Subject", "")))
            classified = classify_email(message)
            if classified.category in {"ignored", "order_or_sale", "listing_status"}:
                log(
                    "INFO",
                    f"Email {classified.category}: {classified.reason}; sujet={subject[:160]!r}",
                )
                message_id = decode_mime_header(str(message.get("Message-ID", ""))).strip()
                if not message_id:
                    message_id = f"uid-{uid_bytes.decode(errors='replace')}"
                state.add("message", message_id)
                if bool(config["mark_as_seen"]):
                    connection.uid("STORE", uid_bytes, "+FLAGS", "(\\Seen)")
                continue
            if str(config["sender_filter"]).casefold() not in sender.casefold():
                continue
            subject_filter = str(config["subject_filter"])
            if subject_filter and subject_filter.casefold() not in subject.casefold():
                continue

            message_id = decode_mime_header(str(message.get("Message-ID", ""))).strip()
            if not message_id:
                message_id = f"uid-{uid_bytes.decode(errors='replace')}"
            if state.contains("message", message_id):
                if bool(config["mark_as_seen"]):
                    connection.uid("STORE", uid_bytes, "+FLAGS", "(\\Seen)")
                continue

            body = extract_message_text(message)
            ads = find_ad_links(body, config["ad_url_regex"])  # type: ignore[arg-type]
            if not ads:
                domains = ", ".join(extract_link_domains(body)) or "aucun"
                log(
                    "INFO",
                    f"Aucune URL Leboncoin reconnue; sujet={subject[:160]!r}; "
                    f"domaines={domains[:200]}",
                )
                state.add("message", message_id)
                if bool(config["mark_as_seen"]):
                    connection.uid("STORE", uid_bytes, "+FLAGS", "(\\Seen)")
                continue

            unfinished = False
            for ad_id, url in ads:
                if state.contains("ad", ad_id):
                    continue
                if processed_ads >= int(config["max_ads_per_cycle"]):
                    unfinished = True
                    break
                handle_ad(url, ad_id, subject)
                state.add("ad", ad_id)
                processed_ads += 1

            if unfinished:
                break
            state.add("message", message_id)
            if bool(config["mark_as_seen"]):
                status, _ = connection.uid("STORE", uid_bytes, "+FLAGS", "(\\Seen)")
                if status != "OK":
                    raise imaplib.IMAP4.error(f"Impossible de marquer UID {uid_bytes!r} comme lu")
    finally:
        try:
            connection.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    return processed_ads


def load_config(require_webhook: bool = True) -> dict[str, object]:
    required = ["EMAIL_USER", "EMAIL_PASS"]
    if require_webhook:
        required.append("DISCORD_WEBHOOK")
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        raise ValueError("Variables obligatoires absentes : " + ", ".join(missing))

    try:
        imap_port = int(os.getenv("IMAP_PORT", "993"))
        poll_seconds = int(os.getenv("POLL_SECONDS", "20"))
        max_ads = int(os.getenv("MAX_ADS_PER_CYCLE", "5"))
    except ValueError as exc:
        raise ValueError("IMAP_PORT, POLL_SECONDS et MAX_ADS_PER_CYCLE doivent être des entiers") from exc
    if imap_port < 1 or imap_port > 65535 or poll_seconds < 1 or max_ads < 1:
        raise ValueError("IMAP_PORT, POLL_SECONDS et MAX_ADS_PER_CYCLE doivent être positifs et valides")
    mark_as_seen = os.getenv("MARK_AS_SEEN", "true").strip().casefold()
    if mark_as_seen not in {"true", "false"}:
        raise ValueError("MARK_AS_SEEN doit valoir true ou false")

    state_dir = Path(os.getenv("STATE_DIR", "/tmp/lbc"))
    state_dir.mkdir(parents=True, exist_ok=True)
    regex = os.getenv("AD_URL_REGEX", DEFAULT_AD_URL_REGEX)
    try:
        re.compile(regex)
    except re.error as exc:
        raise ValueError(f"AD_URL_REGEX invalide : {exc}") from exc

    return {
        "imap_server": os.getenv("IMAP_SERVER", "imap.gmail.com"),
        "imap_port": imap_port,
        "email_user": os.environ["EMAIL_USER"],
        "email_pass": os.environ["EMAIL_PASS"],
        "discord_webhook": os.environ.get("DISCORD_WEBHOOK", ""),
        "sender_filter": os.getenv("SENDER_FILTER", "leboncoin"),
        "subject_filter": os.getenv("SUBJECT_FILTER", ""),
        "poll_seconds": poll_seconds,
        "max_ads_per_cycle": max_ads,
        "message_text": os.getenv("MESSAGE_TEXT", "Bonjour, toujours dispo ?"),
        "ad_url_regex": regex,
        "mark_as_seen": mark_as_seen == "true",
        "state_path": state_dir / "lbc_seen.json",
    }


def alert_handler(config: dict[str, object]) -> Callable[[str, str, str], None]:
    webhook = str(config["discord_webhook"])
    message_text = str(config["message_text"])

    def handle(url: str, ad_id: str, subject: str) -> None:
        post_discord(
            webhook,
            "Nouvelle alerte Leboncoin",
            [
                ("Sujet", subject or "(sans sujet)"),
                ("ID annonce", ad_id),
                ("URL", url),
                ("Message prêt à copier", message_text),
            ],
        )
        log("INFO", f"Alerte Discord envoyée pour l'annonce {ad_id}")

    return handle


def run() -> int:
    try:
        config = load_config()
        start_health_server(os.getenv("PORT"))
    except (OSError, ValueError) as exc:
        log("ERROR", str(exc))
        return 2

    log("INFO", "Veille IMAP démarrée (mode alerte Discord uniquement)")
    handler = alert_handler(config)
    while True:
        try:
            count = process_imap_cycle(config, handler)
            if count:
                log("INFO", f"{count} annonce(s) traitée(s) pendant ce cycle")
        except Exception as exc:
            log("ERROR", f"Erreur pendant le cycle IMAP/Discord : {type(exc).__name__}: {exc}")
        time.sleep(int(config["poll_seconds"]))


if __name__ == "__main__":
    raise SystemExit(run())
