#!/usr/bin/env python3
"""Veille IMAP et préremplissage de réponse via Playwright headless."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import signal
import threading
from pathlib import Path
from typing import Any

from alert_bot import (
    load_config as load_alert_config,
    log,
    post_discord,
    process_imap_cycle,
    start_health_server,
)


# Sélecteurs génériques : vérifiez-les avec F12 sur une annonce Leboncoin réelle.
CONTACT_BTN_PATTERN = re.compile(r"contacter|envoyer un message", re.IGNORECASE)
TEXTAREA_SELECTOR = "textarea"
SEND_BTN_PATTERN = re.compile(r"envoyer", re.IGNORECASE)
PAGE_TIMEOUT_MS = 30_000


def install_storage_state(state_dir: Path) -> Path | None:
    encoded = os.getenv("LBC_STORAGE_STATE_B64", "")
    if not encoded.strip():
        log(
            "WARN",
            "LBC_STORAGE_STATE_B64 absent : la session Leboncoin ne sera pas injectée "
            "(une connexion peut être nécessaire).",
        )
        return None

    compact = "".join(encoded.split())
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("LBC_STORAGE_STATE_B64 n'est pas un base64 valide") from exc
    try:
        state = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("LBC_STORAGE_STATE_B64 ne contient pas un JSON UTF-8 valide") from exc
    if not isinstance(state, dict) or not isinstance(state.get("cookies", []), list):
        raise ValueError("Le JSON de LBC_STORAGE_STATE_B64 n'a pas le format Playwright attendu")

    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "storage_state.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as state_file:
        os.fchmod(state_file.fileno(), 0o600)
        state_file.write(decoded)
    return path


def notify(webhook: str, title: str, fields: list[tuple[str, str]]) -> None:
    if not webhook:
        return
    try:
        post_discord(webhook, title, fields)
    except Exception as exc:
        log("ERROR", f"Notification Discord impossible : {type(exc).__name__}: {exc}")


def _playwright_handler(
    context: Any,
    config: dict[str, object],
    webhook: str,
    auto_send: bool,
):
    page = context.new_page()
    message_text = str(config["message_text"])

    def handle(url: str, ad_id: str, subject: str) -> None:
        nonlocal page
        send_attempted = False
        notify(
            webhook,
            "Ouverture d'une annonce Leboncoin",
            [("ID annonce", ad_id), ("URL", url), ("Sujet de l'alerte", subject or "(sans sujet)")],
        )
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            if response is not None and response.status >= 400:
                raise RuntimeError(f"Réponse HTTP {response.status}; blocage possible.")
            body_text = page.locator("body").inner_text(timeout=5_000).casefold()
            block_markers = (
                "captcha",
                "vérifier que vous êtes humain",
                "accès refusé",
                "access denied",
                "trop de requêtes",
            )
            if any(marker in body_text for marker in block_markers):
                raise RuntimeError(
                    "Page de blocage ou CAPTCHA détectée; intervention manuelle requise "
                    "(aucun contournement tenté)."
                )
            page.get_by_role("button", name=CONTACT_BTN_PATTERN).first.click(
                timeout=PAGE_TIMEOUT_MS
            )
            textarea = page.locator(TEXTAREA_SELECTOR).first
            textarea.wait_for(state="visible", timeout=PAGE_TIMEOUT_MS)
            textarea.fill(message_text, timeout=PAGE_TIMEOUT_MS)
            if not auto_send:
                log("INFO", f"Mode sécurisé : réponse préremplie, non envoyée (annonce {ad_id})")
                notify(
                    webhook,
                    "Mode test : réponse préremplie, non envoyée",
                    [("ID annonce", ad_id), ("URL", url), ("Message", message_text)],
                )
                return

            send_attempted = True
            page.get_by_role("button", name=SEND_BTN_PATTERN).last.click(
                timeout=PAGE_TIMEOUT_MS
            )
            log(
                "INFO",
                f"Bouton d'envoi cliqué pour l'annonce {ad_id}; "
                "la confirmation de livraison n'est pas vérifiée.",
            )
            notify(
                webhook,
                "Action d'envoi effectuée",
                [("ID annonce", ad_id), ("URL", url), ("Résultat", "Bouton d'envoi cliqué")],
            )
        except Exception as exc:
            timed_out = "Timeout" in type(exc).__name__
            detail_lower = str(exc).casefold()
            blocked = any(
                marker in detail_lower
                for marker in ("blocage", "captcha", "http 403", "http 429", "access denied")
            )
            reason = (
                "délai dépassé / blocage probable"
                if timed_out
                else "blocage/CAPTCHA probable"
                if blocked
                else "erreur Playwright"
            )
            log("ERROR", f"{reason} pour l'annonce {ad_id} : {type(exc).__name__}: {exc}")
            notify(
                webhook,
                f"Échec Playwright : {reason}",
                [("ID annonce", ad_id), ("URL", url), ("Détail", str(exc)[:900])],
            )
            try:
                page.close()
            except Exception:
                pass
            page = context.new_page()
            if send_attempted:
                # Après un clic, le résultat peut être ambigu : ne pas renvoyer automatiquement.
                log("WARN", f"Envoi potentiellement effectué pour l'annonce {ad_id}; pas de nouvelle tentative.")
                return
            raise

    return handle


def run() -> int:
    try:
        config = load_alert_config(require_webhook=False)
        max_ads = int(os.getenv("MAX_ADS_PER_CYCLE", "3"))
        if max_ads < 1:
            raise ValueError("MAX_ADS_PER_CYCLE doit être supérieur à zéro")
        config["max_ads_per_cycle"] = max_ads
        start_health_server(os.getenv("PORT"))
        state_dir = Path(os.getenv("STATE_DIR", "/tmp/lbc"))
        state_path = install_storage_state(state_dir)
        auto_send_value = os.getenv("AUTO_SEND", "false").strip().casefold()
        if auto_send_value not in {"true", "false"}:
            raise ValueError("AUTO_SEND doit valoir true ou false")
    except (OSError, ValueError) as exc:
        log("ERROR", str(exc))
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("ERROR", "Playwright absent : installez les dépendances avec `pip install -r requirements.txt`.")
        return 2

    auto_send = auto_send_value == "true"
    webhook = str(config["discord_webhook"])
    stop_event = threading.Event()

    def request_stop(_signum: int, _frame: object) -> None:
        log("INFO", "Signal d'arrêt reçu; fermeture en cours.")
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    log("WARN" if auto_send else "INFO", f"AUTO_SEND={'true' if auto_send else 'false'}")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        context_options: dict[str, object] = {
            "locale": "fr-FR",
            "viewport": {"width": 1280, "height": 800},
        }
        if state_path is not None:
            context_options["storage_state"] = str(state_path)
        context = browser.new_context(**context_options)
        handle_ad = _playwright_handler(context, config, webhook, auto_send)
        log("INFO", "Veille IMAP/Playwright démarrée.")
        try:
            while not stop_event.is_set():
                try:
                    processed = process_imap_cycle(config, handle_ad)
                    if processed:
                        log("INFO", f"{processed} annonce(s) traitée(s) pendant ce cycle")
                except Exception as exc:
                    log("ERROR", f"Erreur pendant le cycle IMAP/Playwright : {type(exc).__name__}: {exc}")
                    notify(
                        webhook,
                        "Erreur pendant la veille IMAP/Playwright",
                        [("Détail", f"{type(exc).__name__}: {exc}"[:900])],
                    )
                stop_event.wait(int(config["poll_seconds"]))
        finally:
            context.close()
            browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
