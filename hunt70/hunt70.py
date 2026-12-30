import argparse
import base64
import binascii
from dataclasses import dataclass, field
import email
from email.header import decode_header
import getpass
import hashlib
import imaplib
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
# Capture les variables déjà injectées par le panneau de l'hébergeur
INITIAL_OS_ENV: Dict[str, str] = {k: v for k, v in os.environ.items()}

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("pcbot")


# ============================================================
# Définition des clés stockées dans confidential.txt
# (nom, description, obligatoire, secret, valeur_par_defaut)
# ============================================================
CONFIDENTIAL_KEYS: List[Tuple[str, str, bool, bool, str]] = [
    ("DISCORD_WEBHOOK", "URL du webhook Discord (notifications)", True, True, ""),
    ("EMAIL_USER", "Adresse Gmail pour la lecture IMAP", True, False, ""),
    ("EMAIL_PASS", "Mot de passe d'application Gmail (16 car.)", True, True, ""),
    ("PRICING_JSON_B64", "JSON prix/stock en Base64 (vide = utilise pricing.json)", False, False, ""),
    ("WEBPC_URL", "URL de ton app WebPC (ex: https://webpc-ezic.onrender.com/)", False, False, ""),
    ("WEBPC_DEFAULT_LOCATION", "Ville de référence pour la zone", False, False, "Lamballe"),
    ("WEBPC_DEFAULT_MAX_DISCOUNT_PCT", "Remise max négociée (%)", False, False, "10"),
    ("GROQ_API_KEY", "Clé API Groq (optionnel — active l'analyse IA)", False, True, ""),
    ("GROQ_MODEL", "Modèle Groq principal", False, False, "openai/gpt-oss-120b"),
    ("GROQ_FALLBACK_MODELS", "Modèles Groq de secours (séparés par virgules)", False, False, "openai/gpt-oss-20b"),
    ("EBAY_CLIENT_ID", "API eBay Browse Client ID (optionnel)", False, False, ""),
    ("EBAY_CLIENT_SECRET", "API eBay Browse Client Secret (optionnel)", False, True, ""),
    ("EBAY_INCLUDE_SHIPPING_FR", "Inclure annonces eBay FR avec envoi (true/false)", False, False, "false"),
    ("WEBPC_API_PATH", "Route POST WebPC pour sync (ex: /api/events)", False, False, ""),
    ("WEBPC_API_TOKEN", "Token Bearer si la route WebPC est protégée", False, True, ""),
    ("DISCORD_PING", "Mention Discord pour les scores >= 9/10 (ex: <@TON_ID>)", False, False, ""),
    ("SEARCH_RADIUS_KM", "Rayon de recherche autour de la ville (km)", False, False, "70"),
    ("SEARCH_POSTAL_CODE", "Code postal d'origine (optionnel, ex: 22400)", False, False, ""),
    ("ALLOW_UNKNOWN_LOCATION", "Accepter les annonces sans ville (true/false)", False, False, "false"),
    ("POLL_INTERVAL_SECONDS", "Pause entre deux cycles en secondes (min 60)", False, False, "180"),
    ("IMAP_HOST", "Serveur IMAP", False, False, "imap.gmail.com"),
    ("IMAP_PORT", "Port IMAP SSL", False, False, "993"),
    ("IMAP_FOLDER", "Dossier IMAP lu", False, False, "INBOX"),
    ("IMAP_LOOKBACK_DAYS", "Nombre de jours d'emails parcourus", False, False, "2"),
    ("IMAP_MAX_EMAILS", "Nombre max d'emails vérifiés par cycle", False, False, "50"),
]

KEY_ALIASES: Dict[str, List[str]] = {
    "DISCORD_WEBHOOK": ["DISCORD_WEBHOOK", "DISCORD_WEBHOOK_URL"],
    "EMAIL_USER": ["EMAIL_USER", "IMAP_USER"],
    "EMAIL_PASS": ["EMAIL_PASS", "IMAP_PASSWORD"],
}


@dataclass
class Config:
    keys_file: Path
    keys_file_exists: bool
    discord_webhook: str = ""
    discord_ping: str = ""
    email_user: str = ""
    email_pass: str = ""
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    imap_folder: str = "INBOX"
    imap_lookback_days: int = 2
    imap_max_emails: int = 50
    pricing_json_b64: str = ""
    pricing_json_raw: str = ""
    webpc_url: str = ""
    webpc_api_path: str = ""
    webpc_api_token: str = ""
    default_location: str = "Lamballe"
    max_discount_pct: float = 10.0
    search_radius_km: float = 70.0
    search_postal_code: str = ""
    allow_unknown_location: bool = False
    poll_interval_seconds: int = 180
    dry_run: bool = False
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_models: List[str] = field(default_factory=lambda: ["openai/gpt-oss-20b"])
    groq_api_url: str = "https://api.groq.com/openai/v1/chat/completions"
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_marketplace_id: str = "EBAY_FR"
    ebay_include_shipping_fr: bool = False

    def missing_required(self) -> List[str]:
        missing: List[str] = []
        if not self.discord_webhook:
            missing.append("DISCORD_WEBHOOK")
        if not self.email_user:
            missing.append("EMAIL_USER")
        if not self.email_pass:
            missing.append("EMAIL_PASS")
        return missing


# ============================================================
# Constantes métier & regex
# ============================================================
DB_PATH = BASE_DIR / "bot_state.db"
MONTHS_EN = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
ALLOWED_SENDERS = ("leboncoin", "vinted", "facebook", "fbmail", "marketplace", "ebay")

BUYER_MSG_CUES = (
    "nouveau message",
    "vous a envoyé un message",
    "vous a envoye un message",
    "a envoyé un message",
    "fait une offre",
    "nouvelle offre",
    "proposition d'achat",
    "souhaite acheter",
    "contre-offre",
    "est intéressé",
    "est interesse",
    "question sur votre annonce",
    "répondre à",
    "repondre a",
)

GLOBAL_EXCLUDE = (
    "boîte vide", "boite vide", "empty box", "box only", "ovp",
    "pour pièces", "pour pieces", "en panne", "ne s'allume plus", "ne démarre plus",
    "broken", "for parts", "defekt", "à réparer", "a reparer",
    "recherche", "j'achète", "j'achete", "wtb", "location",
)

SCAM_PATTERNS = [
    ("whatsapp", "Demande WhatsApp"),
    ("telegram", "Demande Telegram"),
    ("paypal entre proche", "PayPal entre proches"),
    ("transcash", "Transcash"),
    ("recharge pcs", "Recharge PCS"),
    ("western union", "Western Union"),
    ("coursier", "Coursier suspect"),
    ("code sms", "Demande de code SMS"),
]

FOOTER_MARKERS = (
    "pourquoi je reçois cet e-mail", "se désabonner", "se desabonner",
    "gérer mes alertes", "24 rue du faubourg saint-antoine", "lbc france",
    "unsubscribe", "manage your notifications", "meta platforms", "vinted, uab",
)

PRICE_RE = re.compile(
    r"(?<!\d)(\d{1,3}(?:[\s\u00a0\u202f]\d{3})+|\d{1,6})(?:[.,]\d{1,2})?\s*(?:€|eur\b|euros?\b)",
    re.IGNORECASE,
)
POSTAL_RE = re.compile(
    r"(?<!\d)((?:0[1-9]|[1-8]\d|9[0-5]|97[1-6])\d{3})"
    r"(?!\d|\s*(?:€|eur|euros?|go|gb|mo|mb|to|tb|mhz|ghz|wh?|mah|km|hz|fps)\b)",
    re.IGNORECASE,
)
CITY_DEPT_RE = re.compile(
    r"\b([A-ZÉÈÊÀÂÎÏÔÙÛÇ][A-Za-zÉÈÊÀÂÎÏÔÙÛÇéèêàâîïôùûç'\-]{2,26})\s*\(((?:0[1-9]|[1-8]\d|9[0-5]))\)"
)
CITY_MARKER_RE = re.compile(
    r"(?:situ[ée]e?\s+[àa]|localisation\s*:|ville\s*:|secteur\s*:|disponible\s+[àa])\s*"
    r"([A-Za-zÉÈÊÀÂÎÏÔÙÛÇéèêàâîïôùûç'\-]{2,26}(?:[\s\-][A-Za-zÉÈÊÀÂÎÏÔÙÛÇéèêàâîïôùûç'\-]{2,18})?)",
    re.IGNORECASE,
)
CITY_AT_RE = re.compile(
    r"\b[àÀ]\s+([A-ZÉÈÊÀÂÎÏÔÙÛÇ][a-zA-ZÉÈÊÀÂÎÏÔÙÛÇéèêàâîïôùûç'\-]{2,24})"
)
CITY_STOPWORDS = {
    "prix", "partir", "vendre", "saisir", "débattre", "debattre",
    "récupérer", "recuperer", "tester", "vérifier", "verifier", "noter",
}

LBC_AD_RE = re.compile(r"leboncoin\.fr/(?:ad/[^/?#]+|vi)/(\d{6,})(?:\.htm)?", re.IGNORECASE)
VINTED_ITEM_RE = re.compile(r"vinted\.[a-z.]+/items/(\d{6,})", re.IGNORECASE)
FB_ITEM_RE = re.compile(r"facebook\.com/marketplace/item/(\d{6,})", re.IGNORECASE)
EBAY_ITEM_RE = re.compile(r"ebay\.[a-z.]+/itm/(?:[^/?#]+/)?(\d{9,})", re.IGNORECASE)

LAMBALLE_FALLBACK = (48.4686, -2.5178, "22400")
HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "PCBot/1.0 (personal-automation)"})
_ORIGIN_CACHE: Dict[Tuple[str, str], Tuple[float, float, str, str]] = {}
_EBAY_TOKEN: Dict[str, Any] = {"token": "", "expires_at": 0.0}
running = True


def _handle_stop(signum, _frame) -> None:
    global running
    log.info("Signal %s reçu, arrêt propre...", signum)
    running = False


signal.signal(signal.SIGTERM, _handle_stop)
signal.signal(signal.SIGINT, _handle_stop)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============================================================
# Gestion du fichier confidential.txt (lecture / création / setup)
# ============================================================
def resolve_keys_file(custom_path: Optional[str]) -> Path:
    if custom_path:
        p = Path(custom_path)
        return p if p.is_absolute() else (BASE_DIR / p)
    for name in ("confidential.txt", "confidencial.txt"):
        cand = BASE_DIR / name
        if cand.exists():
            return cand
    return BASE_DIR / "confidential.txt"


def parse_kv_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        log.warning("Impossible de lire %s : %s", path.name, exc)
        return values
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        values[key] = val
    return values


def _sanitize_kv_value(val: str) -> str:
    return val.replace("\r", "").replace("\n", "").strip()


def write_keys_file(path: Path, values: Dict[str, str]) -> None:
    lines = [
        "# ============================================================",
        "# Fichier de clés confidentielles PCBot — NE JAMAIS PUBLIER !",
        "# Ajoute confidential.txt dans ton .gitignore.",
        "# Format : CLE=VALEUR (sans espace inutile autour du =)",
        "# ============================================================",
        "",
    ]
    known_keys = set()
    for key, desc, required, secret, default in CONFIDENTIAL_KEYS:
        known_keys.add(key)
        tag = "OBLIGATOIRE" if required else "OPTIONNEL"
        sec = " | SECRET" if secret else ""
        def_hint = f" (défaut: {default})" if default else ""
        lines.append(f"# [{tag}{sec}] {desc}{def_hint}")
        raw_val = _sanitize_kv_value(str(values.get(key, "")))
        if key == "EMAIL_PASS":
            raw_val = re.sub(r"\s+", "", raw_val)
        lines.append(f"{key}={raw_val}")
        lines.append("")

    extras = {k: v for k, v in values.items() if k not in known_keys and _sanitize_kv_value(str(v))}
    if extras:
        lines.append("# === Variables supplémentaires conservées ===")
        for k, v in extras.items():
            lines.append(f"{k}={_sanitize_kv_value(str(v))}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def create_template_if_missing(path: Path) -> bool:
    if path.exists():
        return False
    defaults = {k: d for k, _, _, _, d in CONFIDENTIAL_KEYS}
    write_keys_file(path, defaults)
    return True


def validate_pricing_b64(raw_b64: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    clean = re.sub(r"\s+", "", raw_b64 or "")
    if not clean:
        return None, "vide"
    try:
        decoded = base64.b64decode(clean, validate=True)
        data = json.loads(decoded.decode("utf-8"))
        if not isinstance(data, dict):
            return None, "le JSON décodé doit être un objet {...}"
        data.setdefault("sell_inventory", [])
        data.setdefault("buy_targets", [])
        return data, None
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"{exc} (longueur={len(clean)}, mod 4={len(clean) % 4})"


def _prompt_single_key(key: str, desc: str, required: bool, is_secret: bool, current: str, default: str) -> str:
    req_lbl = "OBLIGATOIRE" if required else "optionnel"
    if current:
        shown = f"déjà défini ({len(current)} car.)" if is_secret else current[:60] + ("..." if len(current) > 60 else "")
        hint = f"[Entrée pour garder : {shown}]"
    elif default:
        hint = f"[Entrée pour défaut : {default}]"
    else:
        hint = "[Entrée pour laisser vide]"

    prompt_txt = f"\n{key} ({req_lbl}) — {desc}\n> {hint}{' (saisie masquée)' if is_secret else ''} : "
    while True:
        val = getpass.getpass(prompt_txt) if is_secret else input(prompt_txt)
        val = _sanitize_kv_value(val)
        if not val:
            if current:
                val = current
            elif default:
                val = default
        if key == "EMAIL_PASS":
            val = re.sub(r"\s+", "", val)
        if required and not val:
            print(f"  ! {key} est obligatoire pour faire tourner le bot.")
            continue
        if key == "PRICING_JSON_B64" and val:
            _, err = validate_pricing_b64(val)
            if err:
                print(f"  ! PRICING_JSON_B64 invalide : {err}")
                retry = input("  Réessayer cette valeur ? [O/n] : ").strip().lower()
                if retry in ("", "o", "oui", "y", "yes"):
                    continue
                val = ""
        return val


def interactive_setup(keys_file: Path) -> None:
    print("=" * 60)
    print(f"Configuration interactive -> {keys_file.name}")
    print("Les valeurs seront enregistrées localement dans ce fichier .txt.")
    print("Rappel : n'envoie JAMAIS ce fichier sur GitHub.")
    print("=" * 60)

    existing = parse_kv_file(keys_file)
    updated: Dict[str, str] = dict(existing)

    # 1) Clés principales (toujours demandées)
    core_keys = CONFIDENTIAL_KEYS[:7]
    for key, desc, required, is_secret, default in core_keys:
        current = existing.get(key, "") or INITIAL_OS_ENV.get(key, "").strip()
        updated[key] = _prompt_single_key(key, desc, required, is_secret, current, default)

    # 2) Clés optionnelles
    print()
    ask_opt = input("Configurer aussi les clés optionnelles (Groq, eBay, WebPC API, filtres) ? [o/N] : ").strip().lower()
    if ask_opt in ("o", "oui", "y", "yes"):
        for key, desc, required, is_secret, default in CONFIDENTIAL_KEYS[7:]:
            current = existing.get(key, "") or INITIAL_OS_ENV.get(key, "").strip()
            updated[key] = _prompt_single_key(key, desc, required, is_secret, current, default)
    else:
        for key, _, _, _, default in CONFIDENTIAL_KEYS[7:]:
            if key not in updated:
                updated[key] = default

    write_keys_file(keys_file, updated)
    print(f"\nConfiguration enregistrée dans : {keys_file}")
    print("Tu peux maintenant lancer : python main.py --check")


def _m_str(merged: Dict[str, str], keys: List[str], default: str = "") -> str:
    for k in keys:
        v = merged.get(k, "").strip()
        if v:
            return v
    return default


def _m_int(merged: Dict[str, str], key: str, default: int) -> int:
    raw = merged.get(key, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _m_float(merged: Dict[str, str], key: str, default: float) -> float:
    raw = merged.get(key, "").strip().replace(",", ".")
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _m_bool(merged: Dict[str, str], key: str, default: bool = False) -> bool:
    raw = merged.get(key, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "oui"}


def load_config(keys_file: Path, force_dry_run: bool = False) -> Config:
    # Ordre de priorité : ENV panneau > confidential.txt > .env > défauts
    merged: Dict[str, str] = {}

    dotenv_vals = parse_kv_file(BASE_DIR / ".env")
    for k, v in dotenv_vals.items():
        if v.strip():
            merged[k] = v.strip()

    txt_exists = keys_file.exists()
    txt_vals = parse_kv_file(keys_file) if txt_exists else {}
    for k, v in txt_vals.items():
        if v.strip():
            merged[k] = v.strip()

    for k, v in INITIAL_OS_ENV.items():
        if v.strip():
            merged[k] = v.strip()

    raw_fallbacks = _m_str(merged, ["GROQ_FALLBACK_MODELS"], "openai/gpt-oss-20b")
    fallbacks = [m.strip() for m in raw_fallbacks.split(",") if m.strip()]

    return Config(
        keys_file=keys_file,
        keys_file_exists=txt_exists,
        discord_webhook=_m_str(merged, KEY_ALIASES["DISCORD_WEBHOOK"]),
        discord_ping=_m_str(merged, ["DISCORD_PING"]),
        email_user=_m_str(merged, KEY_ALIASES["EMAIL_USER"]),
        email_pass=re.sub(r"\s+", "", _m_str(merged, KEY_ALIASES["EMAIL_PASS"])),
        imap_host=_m_str(merged, ["IMAP_HOST"], "imap.gmail.com"),
        imap_port=_m_int(merged, "IMAP_PORT", 993),
        imap_folder=_m_str(merged, ["IMAP_FOLDER"], "INBOX"),
        imap_lookback_days=max(1, _m_int(merged, "IMAP_LOOKBACK_DAYS", 2)),
        imap_max_emails=max(10, _m_int(merged, "IMAP_MAX_EMAILS", 50)),
        pricing_json_b64=_m_str(merged, ["PRICING_JSON_B64"]),
        pricing_json_raw=_m_str(merged, ["PRICING_JSON"]),
        webpc_url=_m_str(merged, ["WEBPC_URL"]),
        webpc_api_path=_m_str(merged, ["WEBPC_API_PATH"]),
        webpc_api_token=_m_str(merged, ["WEBPC_API_TOKEN"]),
        default_location=_m_str(merged, ["WEBPC_DEFAULT_LOCATION"], "Lamballe"),
        max_discount_pct=max(0.0, min(50.0, _m_float(merged, "WEBPC_DEFAULT_MAX_DISCOUNT_PCT", 10.0))),
        search_radius_km=max(1.0, _m_float(merged, "SEARCH_RADIUS_KM", 70.0)),
        search_postal_code=_m_str(merged, ["SEARCH_POSTAL_CODE"]),
        allow_unknown_location=_m_bool(merged, "ALLOW_UNKNOWN_LOCATION", False),
        poll_interval_seconds=max(60, _m_int(merged, "POLL_INTERVAL_SECONDS", 180)),
        dry_run=force_dry_run or _m_bool(merged, "DRY_RUN", False),
        groq_api_key=_m_str(merged, ["GROQ_API_KEY"]),
        groq_model=_m_str(merged, ["GROQ_MODEL"], "openai/gpt-oss-120b"),
        groq_fallback_models=fallbacks,
        groq_api_url=_m_str(merged, ["GROQ_API_URL"], "https://api.groq.com/openai/v1/chat/completions"),
        ebay_client_id=_m_str(merged, ["EBAY_CLIENT_ID"]),
        ebay_client_secret=_m_str(merged, ["EBAY_CLIENT_SECRET"]),
        ebay_marketplace_id=_m_str(merged, ["EBAY_MARKETPLACE_ID"], "EBAY_FR"),
        ebay_include_shipping_fr=_m_bool(merged, "EBAY_INCLUDE_SHIPPING_FR", False),
    )


def ensure_required_keys(cfg: Config, needed: List[str], force_dry_run: bool) -> Config:
    missing = [k for k in needed if not getattr(cfg, k.lower(), "")]
    if not missing:
        return cfg

    if sys.stdin.isatty():
        print(f"\nClés manquantes détectées : {', '.join(missing)}")
        interactive_setup(cfg.keys_file)
        new_cfg = load_config(cfg.keys_file, force_dry_run=force_dry_run)
        still_missing = [k for k in needed if not getattr(new_cfg, k.lower(), "")]
        if still_missing:
            log.error("Clés encore manquantes après configuration : %s", ", ".join(still_missing))
            sys.exit(1)
        return new_cfg

    created = create_template_if_missing(cfg.keys_file)
    if created:
        log.error("Modèle créé : %s", cfg.keys_file)
    log.error(
        "Clés manquantes : %s. Remplis '%s' (ou les variables du panneau) puis relance le bot.",
        ", ".join(missing),
        cfg.keys_file.name,
    )
    sys.exit(1)


# ============================================================
# Chargement & validation de PRICING_JSON_B64 / pricing.json
# ============================================================
def load_pricing_config(cfg: Config) -> Tuple[Dict[str, Any], str]:
    default_cfg: Dict[str, Any] = {"sell_inventory": [], "buy_targets": []}
    if cfg.pricing_json_b64:
        data, err = validate_pricing_b64(cfg.pricing_json_b64)
        if data is not None:
            return data, "PRICING_JSON_B64"
        log.error(
            "PRICING_JSON_B64 invalide : %s — vérifie la chaîne dans %s.",
            err, cfg.keys_file.name,
        )
    if cfg.pricing_json_raw:
        try:
            data = json.loads(cfg.pricing_json_raw)
            if isinstance(data, dict):
                data.setdefault("sell_inventory", [])
                data.setdefault("buy_targets", [])
                return data, "PRICING_JSON"
        except json.JSONDecodeError as exc:
            log.error("PRICING_JSON invalide : %s", exc)
    local_file = BASE_DIR / "pricing.json"
    if local_file.exists():
        try:
            data = json.loads(local_file.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                data.setdefault("sell_inventory", [])
                data.setdefault("buy_targets", [])
                return data, "pricing.json"
        except (OSError, json.JSONDecodeError) as exc:
            log.error("pricing.json invalide : %s", exc)
    return default_cfg, "vide"


# ============================================================
# Base SQLite (déduplication & cache géo)
# ============================================================
def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            event_key TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            source TEXT NOT NULL,
            label TEXT,
            title TEXT,
            url TEXT,
            price REAL,
            decision TEXT,
            status TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS geo_cache (
            cache_key TEXT PRIMARY KEY,
            name TEXT,
            postal_code TEXT,
            lat REAL,
            lon REAL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def seen_event(conn: sqlite3.Connection, event_key: str) -> bool:
    row = conn.execute("SELECT 1 FROM events WHERE event_key = ?", (event_key,)).fetchone()
    return row is not None


def record_event(
    conn: sqlite3.Connection,
    event_key: str,
    kind: str,
    source: str,
    label: str,
    title: str,
    url: str,
    price: Optional[float],
    decision: str,
    status: str,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO events
        (event_key, kind, source, label, title, url, price, decision, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (event_key, kind, source, label[:120], title[:220], url[:500], price, decision[:60], status[:60], now_iso()),
    )
    conn.commit()


# ============================================================
# Géolocalisation (<= SEARCH_RADIUS_KM de default_location)
# ============================================================
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def geo_lookup(conn: sqlite3.Connection, cache_key: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    row = conn.execute("SELECT * FROM geo_cache WHERE cache_key = ?", (cache_key,)).fetchone()
    if row:
        if row["lat"] is None:
            return None
        return {"name": row["name"], "postal_code": row["postal_code"], "lat": row["lat"], "lon": row["lon"]}
    try:
        resp = HTTP.get(
            "https://geo.api.gouv.fr/communes",
            params={**params, "fields": "nom,codesPostaux,centre,population", "limit": 1},
            timeout=8,
        )
        data = resp.json() if resp.status_code == 200 else []
        if data and "centre" in data[0]:
            lon, lat = data[0]["centre"]["coordinates"]
            name = str(data[0].get("nom") or "")
            cps = data[0].get("codesPostaux") or []
            cp = cps[0] if cps else str(params.get("codePostal", ""))
            conn.execute(
                "INSERT OR REPLACE INTO geo_cache (cache_key, name, postal_code, lat, lon, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (cache_key, name, cp, float(lat), float(lon), now_iso()),
            )
            conn.commit()
            return {"name": name, "postal_code": cp, "lat": float(lat), "lon": float(lon)}
        conn.execute(
            "INSERT OR REPLACE INTO geo_cache (cache_key, name, postal_code, lat, lon, updated_at) VALUES (?, NULL, NULL, NULL, NULL, ?)",
            (cache_key, now_iso()),
        )
        conn.commit()
    except Exception as exc:
        log.debug("geo.api.gouv.fr erreur (%s): %s", cache_key, exc)
    return None


def get_origin(conn: sqlite3.Connection, cfg: Config) -> Tuple[float, float, str, str]:
    cache_key = (cfg.default_location.lower(), cfg.search_postal_code)
    if cache_key in _ORIGIN_CACHE:
        return _ORIGIN_CACHE[cache_key]
    res = None
    if cfg.search_postal_code:
        res = geo_lookup(conn, f"cp:{cfg.search_postal_code}", {"codePostal": cfg.search_postal_code, "boost": "population"})
    if not res and cfg.default_location:
        res = geo_lookup(conn, f"nom:{cfg.default_location.lower()}", {"nom": cfg.default_location, "boost": "population"})
    if res:
        val = (res["lat"], res["lon"], res["name"], res["postal_code"] or cfg.search_postal_code)
    else:
        val = (LAMBALLE_FALLBACK[0], LAMBALLE_FALLBACK[1], cfg.default_location or "Lamballe", LAMBALLE_FALLBACK[2])
    _ORIGIN_CACHE[cache_key] = val
    return val


def strip_footer(text: str) -> str:
    cleaned = " ".join((text or "").split())
    low = cleaned.lower()
    cut = len(cleaned)
    for m in FOOTER_MARKERS:
        idx = low.find(m)
        if 40 < idx < cut:
            cut = idx
    return cleaned[:cut].strip()


def resolve_location(conn: sqlite3.Connection, cfg: Config, text: str) -> Tuple[Optional[str], Optional[str], Optional[float]]:
    cleaned = strip_footer(text)
    if not cleaned:
        return None, None, None
    o_lat, o_lon, _, _ = get_origin(conn, cfg)

    for m in POSTAL_RE.finditer(cleaned):
        cp = m.group(1)
        res = geo_lookup(conn, f"cp:{cp}", {"codePostal": cp, "boost": "population"})
        if res:
            return res["name"], cp, round(haversine_km(o_lat, o_lon, res["lat"], res["lon"]), 1)

    for m in CITY_DEPT_RE.finditer(cleaned):
        city_raw, dept = m.group(1).strip(), m.group(2)
        res = geo_lookup(conn, f"cd:{city_raw.lower()}:{dept}", {"nom": city_raw, "codeDepartement": dept, "boost": "population"})
        if res and res["name"].lower().startswith(city_raw.lower()[:4]):
            return res["name"], res["postal_code"], round(haversine_km(o_lat, o_lon, res["lat"], res["lon"]), 1)

    for rx in (CITY_MARKER_RE, CITY_AT_RE):
        for m in rx.finditer(cleaned):
            city_raw = m.group(1).strip(" .,-:;")
            if len(city_raw) < 3 or city_raw.lower() in CITY_STOPWORDS:
                continue
            res = geo_lookup(conn, f"nom:{city_raw.lower()}", {"nom": city_raw, "boost": "population"})
            if res and city_raw.lower()[:4] in res["name"].lower():
                return res["name"], res["postal_code"], round(haversine_km(o_lat, o_lon, res["lat"], res["lon"]), 1)
    return None, None, None


# ============================================================
# Utilitaires texte / prix / matching
# ============================================================
def kw_match(kw: str, haystack: str) -> bool:
    k = str(kw).strip().lower()
    if not k:
        return False
    if len(k) <= 4 and k.replace("-", "").isalnum():
        return re.search(rf"(?<!\w){re.escape(k)}(?!\w)", haystack) is not None
    return k in haystack


def parse_price(text: str) -> Optional[float]:
    matches = []
    for m in PRICE_RE.finditer(text or ""):
        raw = re.sub(r"[^\d]", "", m.group(1))
        if raw:
            val = float(raw)
            if 1.0 <= val <= 100000.0:
                matches.append(val)
    return matches[0] if matches else None


def detect_scams(text: str) -> List[str]:
    low = (text or "").lower()
    return [label for needle, label in SCAM_PATTERNS if needle in low]


def match_sell_item(text: str, pricing: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    hay = (text or "").lower()
    for item in pricing.get("sell_inventory", []):
        kws = item.get("match_keywords") or []
        if any(kw_match(k, hay) for k in kws):
            return item
        title = str(item.get("title") or "").strip()
        if title and kw_match(title, hay):
            return item
    return None


def match_buy_target(title: str, desc: str, pricing: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    hay = f"{title} {desc[:450]}".lower()
    for bad in GLOBAL_EXCLUDE:
        if kw_match(bad, hay):
            return None, f"exclude:{bad}"
    title_low = (title or "").lower()
    for target in pricing.get("buy_targets", []):
        if any(kw_match(ex, hay) for ex in (target.get("exclude_keywords") or [])):
            continue
        search_name = str(target.get("search_name") or "").strip().lower()
        kws = [str(k).strip().lower() for k in (target.get("keywords") or []) if str(k).strip()]
        if search_name and search_name in title_low:
            return target, ""
        if kws:
            matched_count = sum(1 for k in kws if kw_match(k, hay))
            needed = len(kws) if target.get("match_all") else min(2, len(kws))
            if matched_count >= needed:
                return target, ""
    return None, "no_match"


# ============================================================
# Groq optionnel + logique locale déterministe
# ============================================================
def _extract_json(raw: str) -> Dict[str, Any]:
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw or "").strip())
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not m:
            raise
        return json.loads(m.group(0))


def _call_groq(cfg: Config, prompt: str, system_prompt: str) -> Tuple[Optional[Dict[str, Any]], str]:
    if not cfg.groq_api_key:
        return None, "regles-locales"
    models: List[str] = []
    for m in [cfg.groq_model] + cfg.groq_fallback_models:
        if m and m not in models:
            models.append(m)
    headers = {"Authorization": f"Bearer {cfg.groq_api_key}", "Content-Type": "application/json"}
    for model in models:
        payload: Dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "max_completion_tokens": 900,
        }
        for attempt in range(2):
            try:
                r = HTTP.post(cfg.groq_api_url, headers=headers, json=payload, timeout=30)
                if r.status_code == 400 and "response_format" in payload:
                    payload.pop("response_format", None)
                    r = HTTP.post(cfg.groq_api_url, headers=headers, json=payload, timeout=30)
                if r.status_code == 429 and attempt == 0:
                    time.sleep(3.0)
                    continue
                if r.status_code == 200:
                    txt = (r.json().get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
                    if txt:
                        return _extract_json(txt), model
                log.warning("Groq HTTP %s (%s): %s", r.status_code, model, r.text[:140])
                break
            except Exception as exc:
                log.warning("Groq erreur (%s): %s", model, exc)
                if attempt == 0:
                    time.sleep(1.5)
    return None, "regles-locales"


def evaluate_sell_message(
    cfg: Config,
    source: str,
    subject: str,
    body_txt: str,
    offer_price: Optional[float],
    item: Dict[str, Any],
) -> Tuple[Dict[str, Any], str]:
    listed = float(item.get("listed_price") or 0)
    min_sell = float(item.get("min_sell_price") or 0)
    cost = float(item.get("cost_price") or 0)
    discount_floor = listed * (1.0 - cfg.max_discount_pct / 100.0) if listed > 0 else 0.0
    floor = max(min_sell, discount_floor) if min_sell > 0 else discount_floor
    title = str(item.get("title") or "l'article")
    loc = str(item.get("location") or cfg.default_location)
    ship_txt = "Envoi possible." if item.get("shipping_allowed") else "Remise en main propre uniquement."
    cond = str(item.get("condition") or "Bon état")
    specs = str(item.get("specs_summary") or "")

    if offer_price is None:
        decision = "A_REPONDRE"
        counter = round(listed) if listed > 0 else None
        reply = (
            f"Bonjour, oui {title} ({cond}) est toujours disponible à {listed:.0f} € sur {loc}. "
            f"{ship_txt} {specs}".strip()
        )
        reason = "Message ou question sans offre chiffrée détectée."
    elif offer_price >= listed and listed > 0:
        decision = "ACCEPTER"
        counter = round(offer_price)
        reply = f"Bonjour, c'est d'accord pour {offer_price:.0f} € pour {title}. Disponible sur {loc}. {ship_txt}"
        reason = f"Offre ({offer_price:.0f} €) égale ou supérieure au prix affiché ({listed:.0f} €)."
    elif offer_price >= floor and floor > 0:
        decision = "ACCEPTER"
        counter = round(offer_price)
        margin = offer_price - cost
        reply = f"Bonjour, ok pour {offer_price:.0f} € pour {title} ({cond}). Disponible sur {loc}. {ship_txt}"
        reason = f"Offre ({offer_price:.0f} €) ≥ plancher ({floor:.0f} €). Marge estimée : {margin:+.0f} €."
    else:
        decision = "CONTRE_OFFRE"
        counter = round(floor) if floor > 0 else round(listed)
        reply = (
            f"Bonjour, merci pour votre message, mais {offer_price:.0f} € est un peu juste pour {title} ({cond}). "
            f"Je peux descendre à {counter} € maximum. {ship_txt}"
        )
        reason = f"Offre ({offer_price:.0f} €) sous le plancher de {floor:.0f} € (max -{cfg.max_discount_pct:.0f}%)."

    fallback = {"decision": decision, "contre_offre_eur": counter, "raison": reason, "reponse": reply}
    if not cfg.groq_api_key:
        return fallback, "regles-locales"

    prompt = (
        f"Tu gères la vente de : {title} ({cond}, {specs}).\n"
        f"Prix affiché : {listed:.0f} € | Coût : {cost:.0f} € | Min absolu : {min_sell:.0f} € | "
        f"Remise max autorisée : {cfg.max_discount_pct:.0f}% -> Plancher effectif : {floor:.0f} €.\n"
        f"Lieu : {loc} | Envoi autorisé : {bool(item.get('shipping_allowed'))}\n"
        f"Plateforme : {source} | Sujet : {subject}\n"
        f"Message acheteur : {body_txt[:600]}\n"
        f"Offre chiffrée détectée : {offer_price}\n\n"
        "Réponds en JSON strict :\n"
        '{"decision": "<ACCEPTER|CONTRE_OFFRE|REFUSER|A_REPONDRE>", "contre_offre_eur": <int ou null>, '
        '"raison": "<1-2 phrases>", "reponse": "<2-3 phrases polies en français, sans lien ni numéro>"}'
    )
    ai_res, model_used = _call_groq(cfg, prompt, "Assistant commercial achat-revente francophone. JSON strict uniquement.")
    if ai_res:
        dec = str(ai_res.get("decision") or decision).upper()
        if dec not in ("ACCEPTER", "CONTRE_OFFRE", "REFUSER", "A_REPONDRE"):
            dec = decision
        return {
            "decision": dec,
            "contre_offre_eur": ai_res.get("contre_offre_eur", counter),
            "raison": str(ai_res.get("raison") or reason)[:500],
            "reponse": str(ai_res.get("reponse") or reply)[:800],
        }, model_used
    return fallback, "regles-locales"


def evaluate_buy_deal(cfg: Config, ad: Dict[str, Any], target: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    total_p = float(ad["price"]) + float(ad.get("shipping") or 0.0)
    tgt_p = float(target.get("target_buy_price") or 0)
    max_p = float(target.get("max_buy_price") or tgt_p)
    opening_style = str(target.get("opening_style") or "courtois")
    checks = [str(c) for c in (target.get("required_checks") or [])]
    checks_txt = (" Est-ce possible d'avoir : " + ", ".join(checks) + " ?") if checks else ""

    if total_p <= tgt_p:
        score, verdict = 9, "ACHAT_IMMEDIAT"
        offer = round(total_p)
        reason = f"Prix ({total_p:.0f} €) ≤ cible ({tgt_p:.0f} €)."
    elif total_p <= max_p:
        score, verdict = 7, "A_NEGOCIER"
        offer = round(max(total_p * (1.0 - cfg.max_discount_pct / 100.0), tgt_p))
        reason = f"Prix ({total_p:.0f} €) dans la fourchette ({tgt_p:.0f}–{max_p:.0f} €), négociation suggérée à {offer} €."
    else:
        score, verdict = 5, "A_NEGOCIER"
        offer = round(max_p)
        reason = f"Prix ({total_p:.0f} €) légèrement au-dessus du max ({max_p:.0f} €)."

    reply = f"Bonjour, votre {target.get('search_name', 'article')} est-il toujours disponible ?{checks_txt}"
    if verdict == "A_NEGOCIER" and offer < total_p:
        reply += f" Seriez-vous ouvert à une offre à {offer} € ?"

    fallback = {"score": score, "verdict": verdict, "offre_eur": offer, "raison": reason, "alerte": "", "message": reply}
    if not cfg.groq_api_key:
        return fallback, "regles-locales"

    dist_txt = f"{ad['distance_km']:.1f} km" if ad.get("distance_km") is not None else "inconnue"
    prompt = (
        "Tu es un expert achat-revente hardware en Bretagne.\n"
        f"Cible recherchée : {target.get('search_name')} | Cible : {tgt_p:.0f} € | Max : {max_p:.0f} €\n"
        f"Style d'ouverture : {opening_style} | Vérifications exigées : {checks}\n"
        f"Annonce ({ad['source'].upper()}) : {ad['title']}\n"
        f"Prix total : {total_p:.0f} € | Lieu : {ad.get('city') or '?'} ({dist_txt} de {cfg.default_location})\n"
        f"Détail : {ad.get('desc', '')[:600]}\n\n"
        "Évalue la légitimité (arnaque, boîte vide, HS, faux modèle) et réponds en JSON strict :\n"
        '{"score": <1..10>, "verdict": "<ACHAT_IMMEDIAT|A_NEGOCIER|PASSER>", "offre_eur": <int>, '
        '"alerte": "<risque court ou vide>", "raison": "<1-2 phrases>", '
        '"message": "<2-3 phrases en français naturel, sans lien ni numéro>"}'
    )
    ai_res, model_used = _call_groq(cfg, prompt, "Expert achat-revente francophone. JSON strict uniquement.")
    if ai_res:
        try:
            sc = max(1, min(10, int(ai_res.get("score", score))))
        except (TypeError, ValueError):
            sc = score
        vd = str(ai_res.get("verdict") or verdict).upper()
        if vd not in ("ACHAT_IMMEDIAT", "A_NEGOCIER", "PASSER"):
            vd = verdict
        return {
            "score": sc,
            "verdict": vd,
            "offre_eur": ai_res.get("offre_eur", offer),
            "alerte": str(ai_res.get("alerte") or "")[:200],
            "raison": str(ai_res.get("raison") or reason)[:500],
            "message": str(ai_res.get("message") or reply)[:800],
        }, model_used
    return fallback, "regles-locales"


# ============================================================
# Notifications Discord & sync optionnelle WEBPC_URL
# ============================================================
def send_discord(cfg: Config, payload: Dict[str, Any]) -> bool:
    if cfg.dry_run:
        emb = (payload.get("embeds") or [{}])[0]
        log.info("[DRY_RUN Discord] %s", emb.get("title", "message"))
        return True
    if not cfg.discord_webhook:
        log.error("DISCORD_WEBHOOK manquant.")
        return False
    try:
        r = HTTP.post(cfg.discord_webhook, json=payload, timeout=15)
        if r.status_code == 429:
            retry_s = float((r.json() or {}).get("retry_after", 3))
            time.sleep(min(max(retry_s, 1.0), 15.0))
            r = HTTP.post(cfg.discord_webhook, json=payload, timeout=15)
        return r.status_code in (200, 204)
    except Exception as exc:
        log.warning("Discord erreur: %s", exc)
        return False


def sync_webpc(cfg: Config, event_data: Dict[str, Any]) -> None:
    if cfg.dry_run or not (cfg.webpc_url and cfg.webpc_api_path):
        return
    endpoint = urljoin(cfg.webpc_url.rstrip("/") + "/", cfg.webpc_api_path.lstrip("/"))
    headers = {"Content-Type": "application/json"}
    if cfg.webpc_api_token:
        headers["Authorization"] = f"Bearer {cfg.webpc_api_token}"
    try:
        r = HTTP.post(endpoint, headers=headers, json=event_data, timeout=15)
        if r.status_code not in (200, 201, 202, 204):
            log.warning("WebPC sync HTTP %s sur %s", r.status_code, endpoint)
    except Exception as exc:
        log.debug("WebPC sync ignoré (%s): %s", endpoint, exc)


def ping_webpc(cfg: Config) -> str:
    if not cfg.webpc_url:
        return "OFF"
    try:
        r = HTTP.get(cfg.webpc_url, timeout=15)
        return f"HTTP {r.status_code}"
    except Exception as exc:
        return f"injoignable ({exc.__class__.__name__})"


# ============================================================
# Lecture Gmail IMAP (Leboncoin, Vinted, Facebook, eBay)
# ============================================================
def _decode_hdr(val: Optional[str]) -> str:
    if not val:
        return ""
    parts = []
    for chunk, ch in decode_header(val):
        parts.append(chunk.decode(ch or "utf-8", errors="replace") if isinstance(chunk, bytes) else chunk)
    return "".join(parts)


def _extract_email_body(msg: email.message.Message) -> Tuple[str, str]:
    html_parts, txt_parts = [], []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_disposition() == "attachment":
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            dec = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            if part.get_content_type() == "text/html":
                html_parts.append(dec)
            elif part.get_content_type() == "text/plain":
                txt_parts.append(dec)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            dec = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html_parts.append(dec)
            else:
                txt_parts.append(dec)
    html_s = "\n".join(html_parts)
    txt_s = "\n".join(txt_parts)
    if not txt_s and html_s:
        soup = BeautifulSoup(html_s, "html.parser")
        for tg in soup(["script", "style"]):
            tg.decompose()
        txt_s = " ".join(soup.get_text(" ", strip=True).split())
    return html_s, txt_s


def _unwrap_url(href: str) -> str:
    parsed = urlparse((href or "").strip())
    qs = parse_qs(parsed.query)
    for k in ("url", "u", "redirect", "target", "to"):
        if k in qs and qs[k]:
            cand = unquote(qs[k][0])
            if any(d in cand.lower() for d in ("leboncoin.fr", "vinted.", "facebook.com", "ebay.")):
                return cand
    return (href or "").strip()


def _detect_link(url: str) -> Tuple[Optional[str], Optional[str], str]:
    u = _unwrap_url(url)
    for regex, plat, prefix in (
        (LBC_AD_RE, "leboncoin", "lbc"),
        (VINTED_ITEM_RE, "vinted", "vinted"),
        (FB_ITEM_RE, "facebook", "fb"),
        (EBAY_ITEM_RE, "ebay", "ebay"),
    ):
        m = regex.search(u)
        if m:
            if plat == "facebook":
                clean = f"https://www.facebook.com/marketplace/item/{m.group(1)}/"
            else:
                p = urlparse(u)
                clean = f"{p.scheme or 'https'}://{p.netloc}{p.path}"
            return plat, f"{prefix}:{m.group(1)}", clean
    return None, None, ""


def _source_from_sender(sender: str) -> str:
    s = sender.lower()
    for name in ("leboncoin", "vinted", "facebook", "ebay"):
        if name in s or (name == "facebook" and "fbmail" in s):
            return name
    return "email"


def _extract_ads_from_email(html_s: str, txt_s: str, subject: str) -> List[Dict[str, Any]]:
    found: Dict[str, Dict[str, Any]] = {}
    if html_s:
        soup = BeautifulSoup(html_s, "html.parser")
        for tg in soup(["script", "style"]):
            tg.decompose()
        for a in soup.find_all("a", href=True):
            plat, key, clean_u = _detect_link(a["href"])
            if not plat or not key:
                continue
            link_txt = " ".join(a.get_text(" ", strip=True).split())
            if link_txt.lower() in {"voir", "voir l'annonce", "voir l’annonce", "afficher", "découvrir"}:
                link_txt = ""
            best_txt, best_price, node = "", None, a
            for _ in range(5):
                if node is None or not hasattr(node, "get_text"):
                    break
                if hasattr(node, "find_all"):
                    ids = set()
                    for ln in node.find_all("a", href=True):
                        _, k2, _ = _detect_link(ln["href"])
                        if k2:
                            ids.add(k2)
                    if len(ids) > 1:
                        break
                t = " ".join(node.get_text(" ", strip=True).split())
                if len(t) > 900:
                    break
                if t:
                    best_txt = t
                    if best_price is None:
                        best_price = parse_price(t)
                node = getattr(node, "parent", None)
            ctx = strip_footer(best_txt)
            if key not in found:
                found[key] = {
                    "ad_key": key,
                    "source": plat,
                    "title": (link_txt or subject)[:220],
                    "desc": (ctx or subject)[:800],
                    "url": clean_u,
                    "price": best_price,
                    "shipping": 0.0,
                    "city": None,
                    "postal_code": None,
                    "distance_km": None,
                }
            else:
                if link_txt and len(found[key]["title"]) < len(link_txt) <= 140:
                    found[key]["title"] = link_txt
                if found[key]["price"] is None and best_price is not None:
                    found[key]["price"] = best_price
    else:
        for m in re.finditer(r"https?://[^\s<>\"']+", txt_s):
            plat, key, clean_u = _detect_link(m.group(0))
            if plat and key and key not in found:
                local = strip_footer(txt_s[max(0, m.start() - 220):min(len(txt_s), m.end() + 220)])
                found[key] = {
                    "ad_key": key,
                    "source": plat,
                    "title": subject[:220],
                    "desc": local[:800],
                    "url": clean_u,
                    "price": parse_price(local),
                    "shipping": 0.0,
                    "city": None,
                    "postal_code": None,
                    "distance_km": None,
                }
    return list(found.values())


# ============================================================
# API eBay Browse optionnelle
# ============================================================
def _get_ebay_token(cfg: Config) -> Optional[str]:
    if not (cfg.ebay_client_id and cfg.ebay_client_secret):
        return None
    if _EBAY_TOKEN["token"] and time.time() < float(_EBAY_TOKEN["expires_at"]):
        return str(_EBAY_TOKEN["token"])
    try:
        r = HTTP.post(
            "https://api.ebay.com/identity/v1/oauth2/token",
            data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
            auth=(cfg.ebay_client_id, cfg.ebay_client_secret),
            timeout=15,
        )
        if r.status_code == 200:
            data = r.json()
            _EBAY_TOKEN["token"] = str(data.get("access_token", ""))
            _EBAY_TOKEN["expires_at"] = time.time() + max(60, int(data.get("expires_in", 7200)) - 120)
            return str(_EBAY_TOKEN["token"])
        log.warning("eBay OAuth HTTP %s", r.status_code)
    except Exception as exc:
        log.warning("eBay OAuth erreur: %s", exc)
    return None


def fetch_ebay_targets(conn: sqlite3.Connection, cfg: Config, pricing: Dict[str, Any]) -> List[Dict[str, Any]]:
    token = _get_ebay_token(cfg)
    if not token:
        return []
    _, _, _, origin_cp = get_origin(conn, cfg)
    headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": cfg.ebay_marketplace_id}
    radius_int = max(1, int(round(cfg.search_radius_km)))
    pickup_filter = (
        "buyingOptions:{FIXED_PRICE},deliveryOptions:{SELLER_ARRANGED_LOCAL_PICKUP},"
        f"pickupCountry:FR,pickupPostalCode:{origin_cp},pickupRadius:{radius_int},pickupRadiusUnit:km"
    )
    out: List[Dict[str, Any]] = []
    seen = set()
    for t in pricing.get("buy_targets", []):
        q = str(t.get("ebay_query") or t.get("search_name") or "").strip()
        if not q:
            continue
        filters = [(pickup_filter, True)]
        if cfg.ebay_include_shipping_fr:
            filters.append(("buyingOptions:{FIXED_PRICE},itemLocationCountry:FR", False))
        for flt, is_local in filters:
            try:
                r = HTTP.get(
                    "https://api.ebay.com/buy/browse/v1/item_summary/search",
                    headers=headers,
                    params={"q": q, "limit": 15, "sort": "distance" if is_local else "newlyListed", "filter": flt},
                    timeout=15,
                )
                if r.status_code != 200:
                    continue
                for obj in r.json().get("itemSummaries") or []:
                    if str(obj.get("conditionId") or "") == "7000":
                        continue
                    p_obj = obj.get("price") or {}
                    if str(p_obj.get("currency") or "EUR").upper() != "EUR" or p_obj.get("value") is None:
                        continue
                    item_id = str(obj.get("itemId") or "")
                    key = "ebay:" + hashlib.sha256(item_id.encode("utf-8")).hexdigest()[:18]
                    if key in seen:
                        continue
                    seen.add(key)
                    d_obj = obj.get("distanceFromPickupLocation") or {}
                    dist = None
                    if d_obj.get("value") is not None:
                        dv = float(d_obj["value"])
                        unit = str(d_obj.get("unitOfMeasure") or "km").lower()
                        dist = round(dv * 1.60934 if unit.startswith("mi") else dv, 1)
                    ship = 0.0
                    if not is_local and obj.get("shippingOptions"):
                        sc = ((obj["shippingOptions"][0] or {}).get("shippingCost") or {}).get("value")
                        ship = float(sc) if sc is not None else 0.0
                    loc = obj.get("itemLocation") or {}
                    out.append({
                        "ad_key": key,
                        "source": "ebay",
                        "title": str(obj.get("title") or "").strip()[:220],
                        "desc": f"État: {obj.get('condition', '?')}",
                        "url": str(obj.get("itemWebUrl") or "").split("?")[0],
                        "price": float(p_obj["value"]),
                        "shipping": ship,
                        "city": str(loc.get("city") or "") or None,
                        "postal_code": str(loc.get("postalCode") or "") or None,
                        "distance_km": dist,
                        "ebay_fr_ship": not is_local,
                    })
            except Exception as exc:
                log.debug("eBay erreur (%s): %s", q, exc)
    return out


# ============================================================
# Traitement principal d'un cycle
# ============================================================
def process_buy_ad(
    conn: sqlite3.Connection,
    cfg: Config,
    ad: Dict[str, Any],
    pricing: Dict[str, Any],
    stats: Dict[str, int],
) -> None:
    if seen_event(conn, ad["ad_key"]):
        return
    if ad.get("price") is None:
        return
    target, _ = match_buy_target(ad["title"], ad.get("desc", ""), pricing)
    if target is None:
        return

    if not ad.get("ebay_fr_ship"):
        if ad.get("distance_km") is None:
            city, cp, dist = resolve_location(
                conn,
                cfg,
                f"{ad.get('city') or ''} {ad.get('postal_code') or ''} {ad.get('desc') or ''}",
            )
            if city:
                ad["city"] = city
            if cp:
                ad["postal_code"] = cp
            if dist is not None:
                ad["distance_km"] = dist
        if ad.get("distance_km") is not None and float(ad["distance_km"]) > cfg.search_radius_km:
            stats["geo_out"] += 1
            record_event(conn, ad["ad_key"], "buy", ad["source"], str(target.get("search_name", "")), ad["title"], ad["url"], ad["price"], "PASSER", "filtered_geo")
            return
        if ad.get("distance_km") is None and not cfg.allow_unknown_location:
            stats["no_loc"] += 1
            record_event(conn, ad["ad_key"], "buy", ad["source"], str(target.get("search_name", "")), ad["title"], ad["url"], ad["price"], "PASSER", "filtered_no_loc")
            return

    total_p = float(ad["price"]) + float(ad.get("shipping") or 0.0)
    max_buy = float(target.get("max_buy_price") or target.get("target_buy_price") or 0)
    tol_max = max_buy * (1.0 + cfg.max_discount_pct / 100.0) if max_buy > 0 else total_p
    if max_buy > 0 and total_p > tol_max:
        stats["too_expensive"] += 1
        record_event(conn, ad["ad_key"], "buy", ad["source"], str(target.get("search_name", "")), ad["title"], ad["url"], total_p, "PASSER", "too_expensive")
        return

    ev, model_used = evaluate_buy_deal(cfg, ad, target)
    if ev.get("verdict") == "PASSER" or int(ev.get("score", 0)) < 6:
        stats["rejected"] += 1
        record_event(conn, ad["ad_key"], "buy", ad["source"], str(target.get("search_name", "")), ad["title"], ad["url"], total_p, "PASSER", "ai_rejected")
        return

    scams = detect_scams(f"{ad['title']} {ad.get('desc', '')}")
    dist_txt = f"{ad['distance_km']:.1f} km" if ad.get("distance_km") is not None else "Non précisée"
    color = 0x2ECC71 if int(ev["score"]) >= 8 else 0x3498DB
    if scams or ev.get("alerte"):
        color = 0xE67E22

    fields = [
        {"name": "Prix", "value": f"**{total_p:.0f} €**" + (f" (port {ad['shipping']:.0f} €)" if ad.get("shipping") else ""), "inline": True},
        {"name": "Cible / Max", "value": f"{target.get('target_buy_price', '?')} € / {target.get('max_buy_price', '?')} €", "inline": True},
        {"name": "Score", "value": f"**{ev['score']}/10** ({ev['verdict']})", "inline": True},
        {"name": "Zone", "value": f"{ad.get('city') or '?'} • **{dist_txt}**", "inline": True},
        {"name": "Recherche", "value": str(target.get("search_name", "?")), "inline": True},
        {"name": "Analyse", "value": (ev.get("raison") or "—")[:900], "inline": False},
    ]
    alerts = scams + ([ev["alerte"]] if ev.get("alerte") else [])
    if alerts:
        fields.append({"name": "Vigilance", "value": " • ".join(alerts)[:500], "inline": False})
    if ev.get("message"):
        fields.append({"name": "Message d'approche prêt", "value": "```" + ev["message"][:900] + "```", "inline": False})
    if cfg.webpc_url:
        fields.append({"name": "WebPC", "value": cfg.webpc_url, "inline": False})

    payload: Dict[str, Any] = {
        "allowed_mentions": {"parse": []} if not cfg.discord_ping else {"parse": ["users", "roles"]},
        "embeds": [{
            "title": f"[{ad['source'].upper()} | ACHAT] {ad['title']}"[:250],
            "url": ad["url"],
            "color": color,
            "fields": fields,
            "footer": {"text": f"PCBot ({cfg.default_location} ≤{cfg.search_radius_km:.0f} km) • {model_used} • {ad['ad_key']}"},
            "timestamp": now_iso(),
        }],
    }
    if cfg.discord_ping and int(ev["score"]) >= 9:
        payload["content"] = cfg.discord_ping

    ok = send_discord(cfg, payload)
    sync_webpc(cfg, {
        "kind": "buy_deal",
        "source": ad["source"],
        "target": target.get("search_name"),
        "price": total_p,
        "score": ev["score"],
        "url": ad["url"],
        "distance_km": ad.get("distance_km"),
        "reply": ev.get("message"),
    })
    record_event(conn, ad["ad_key"], "buy", ad["source"], str(target.get("search_name", "")), ad["title"], ad["url"], total_p, str(ev["verdict"]), "notified" if ok else "notify_failed")
    if ok:
        stats["buy_sent"] += 1
        time.sleep(0.8)


def _fetch_raw_email(msg_data: Any) -> Optional[bytes]:
    if not msg_data:
        return None
    for part in msg_data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None


def run_cycle(conn: sqlite3.Connection, keys_file: Path, force_dry_run: bool) -> None:
    t0 = time.monotonic()
    cfg = load_config(keys_file, force_dry_run=force_dry_run)
    pricing, cfg_src = load_pricing_config(cfg)
    stats = {"emails": 0, "buy_sent": 0, "sell_sent": 0, "geo_out": 0, "no_loc": 0, "too_expensive": 0, "rejected": 0}

    # 1) Gmail IMAP (messages acheteurs + alertes achat LBC/Vinted/FB/eBay)
    if cfg.email_user and cfg.email_pass:
        mail = None
        try:
            mail = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port, timeout=30)
            mail.login(cfg.email_user, cfg.email_pass)
            st, _ = mail.select(cfg.imap_folder, readonly=True)
            if st == "OK":
                dt = datetime.now(timezone.utc) - timedelta(days=cfg.imap_lookback_days)
                since = f"{dt.day:02d}-{MONTHS_EN[dt.month - 1]}-{dt.year}"
                st, data = mail.uid("search", None, "SINCE", since)
                if st == "OK" and data and data[0]:
                    uids = data[0].split()[-cfg.imap_max_emails:]
                    for uid in uids:
                        if not running:
                            break
                        st, msg_data = mail.uid("fetch", uid, "(BODY.PEEK[])")
                        raw_bytes = _fetch_raw_email(msg_data) if st == "OK" else None
                        if not raw_bytes:
                            continue
                        msg = email.message_from_bytes(raw_bytes)
                        sender = _decode_hdr(msg.get("From", ""))
                        if not any(s in sender.lower() for s in ALLOWED_SENDERS):
                            continue
                        stats["emails"] += 1
                        subject = _decode_hdr(msg.get("Subject", "")).strip()
                        msg_id = _decode_hdr(msg.get("Message-ID", "")).strip() or f"uid:{uid.decode(errors='ignore')}:{subject}"
                        src = _source_from_sender(sender)
                        html_s, txt_s = _extract_email_body(msg)
                        clean_txt = strip_footer(txt_s)
                        full_low = f"{subject} {clean_txt[:700]}".lower()

                        # A) Détection message acheteur pour sell_inventory
                        is_buyer_msg = any(cue in full_low for cue in BUYER_MSG_CUES)
                        sell_item = match_sell_item(f"{subject} {clean_txt[:500]}", pricing) if is_buyer_msg else None
                        if sell_item is not None:
                            ev_key = "sell:" + hashlib.sha256(msg_id.encode("utf-8")).hexdigest()[:20]
                            if not seen_event(conn, ev_key):
                                offer_p = parse_price(f"{subject} {clean_txt[:500]}")
                                ev, model_used = evaluate_sell_message(cfg, src, subject, clean_txt, offer_p, sell_item)
                                ads_in_mail = _extract_ads_from_email(html_s, txt_s, subject)
                                link_u = ads_in_mail[0]["url"] if ads_in_mail else (cfg.webpc_url or "https://www.leboncoin.fr")
                                color_map = {"ACCEPTER": 0x2ECC71, "CONTRE_OFFRE": 0xF1C40F, "REFUSER": 0xE74C3C, "A_REPONDRE": 0x3498DB}
                                fields = [
                                    {"name": "Article", "value": str(sell_item.get("title", "?")), "inline": True},
                                    {"name": "Offre détectée", "value": f"**{offer_p:.0f} €**" if offer_p else "Aucune", "inline": True},
                                    {"name": "Décision", "value": f"**{ev['decision']}**" + (f" ({ev['contre_offre_eur']} €)" if ev.get("contre_offre_eur") else ""), "inline": True},
                                    {"name": "Repères", "value": f"Affiché {sell_item.get('listed_price', '?')} € | Min {sell_item.get('min_sell_price', '?')} € | Remise max -{cfg.max_discount_pct:.0f}%", "inline": False},
                                    {"name": "Analyse", "value": ev["raison"][:900], "inline": False},
                                    {"name": "Réponse prête", "value": "```" + ev["reponse"][:900] + "```", "inline": False},
                                ]
                                if cfg.webpc_url:
                                    fields.append({"name": "WebPC", "value": cfg.webpc_url, "inline": False})
                                payload = {
                                    "allowed_mentions": {"parse": []},
                                    "embeds": [{
                                        "title": f"[{src.upper()} | VENTE] {subject}"[:250],
                                        "url": link_u,
                                        "color": color_map.get(ev["decision"], 0x3498DB),
                                        "fields": fields,
                                        "footer": {"text": f"PCBot Vente • {model_used}"},
                                        "timestamp": now_iso(),
                                    }],
                                }
                                ok = send_discord(cfg, payload)
                                sync_webpc(cfg, {
                                    "kind": "sell_message",
                                    "source": src,
                                    "item": sell_item.get("title"),
                                    "offer": offer_p,
                                    "decision": ev["decision"],
                                    "reply": ev["reponse"],
                                })
                                record_event(conn, ev_key, "sell", src, str(sell_item.get("title", "")), subject, link_u, offer_p, ev["decision"], "notified" if ok else "notify_failed")
                                if ok:
                                    stats["sell_sent"] += 1
                                    time.sleep(0.8)
                            continue

                        # B) Alertes annonces pour buy_targets
                        for ad in _extract_ads_from_email(html_s, txt_s, subject):
                            process_buy_ad(conn, cfg, ad, pricing, stats)
        except Exception as exc:
            log.warning("IMAP erreur: %s", exc)
        finally:
            if mail is not None:
                try:
                    mail.logout()
                except Exception:
                    pass
    else:
        log.warning("EMAIL_USER / EMAIL_PASS absents — IMAP ignoré.")

    # 2) API eBay Browse optionnelle
    for ad in fetch_ebay_targets(conn, cfg, pricing):
        if not running:
            break
        process_buy_ad(conn, cfg, ad, pricing, stats)

    log.info(
        "Cycle %.1fs [cfg=%s] | emails=%d | vente=%d achat=%d | geo_out=%d no_loc=%d cher=%d rej=%d",
        time.monotonic() - t0, cfg_src, stats["emails"], stats["sell_sent"], stats["buy_sent"],
        stats["geo_out"], stats["no_loc"], stats["too_expensive"], stats["rejected"],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="PCBot — Vente & Achat auto avec clés dans confidential.txt")
    parser.add_argument("--keys-file", default=None, help="Chemin du fichier .txt contenant les clés (défaut: confidential.txt)")
    parser.add_argument("--setup", action="store_true", help="Pose les questions et enregistre toutes les clés dans confidential.txt")
    parser.add_argument("--create-template", action="store_true", help="Crée un modèle confidential.txt vide si absent")
    parser.add_argument("--check", action="store_true", help="Vérifie config, confidential.txt, Base64, géo et WebPC")
    parser.add_argument("--test-discord", action="store_true", help="Envoie un message test Discord")
    parser.add_argument("--test-imap", action="store_true", help="Teste la connexion Gmail IMAP")
    parser.add_argument("--once", action="store_true", help="Exécute un seul cycle")
    parser.add_argument("--dry-run", action="store_true", help="Sans envoi Discord/WebPC")
    args = parser.parse_args()

    keys_file = resolve_keys_file(args.keys_file)

    if args.create_template:
        if create_template_if_missing(keys_file):
            print(f"Modèle créé : {keys_file}")
        else:
            print(f"Le fichier existe déjà (non écrasé) : {keys_file}")
        return

    if args.setup:
        interactive_setup(keys_file)
        if not (args.check or args.test_discord or args.test_imap or args.once):
            return

    cfg = load_config(keys_file, force_dry_run=args.dry_run)
    conn = init_db()
    try:
        if args.check:
            pricing, src = load_pricing_config(cfg)
            lat, lon, city, cp = get_origin(conn, cfg)
            missing = cfg.missing_required()
            print(f"FICHIER   : {keys_file.name} ({'trouvé' if cfg.keys_file_exists else 'absent'})")
            print(f"MANQUANTES: {', '.join(missing) if missing else 'aucune'}")
            print(f"PRICING   : source={src} | sell_inventory={len(pricing['sell_inventory'])} | buy_targets={len(pricing['buy_targets'])}")
            print(f"ZONE      : {city} ({cp}) [{lat:.4f}, {lon:.4f}] | rayon={cfg.search_radius_km:.0f} km | allow_no_loc={cfg.allow_unknown_location}")
            print(f"REMISE    : max {cfg.max_discount_pct:.1f}% | WebPC={cfg.webpc_url or 'OFF'} ({ping_webpc(cfg)})")
            print(f"DISCORD   : {'OK (' + str(len(cfg.discord_webhook)) + ' car.)' if cfg.discord_webhook else 'MANQUANT'}")
            print(f"EMAIL     : {cfg.email_user or 'MANQUANT'} | pass={'OK (' + str(len(cfg.email_pass)) + ' car.)' if cfg.email_pass else 'MANQUANT'}")
            print(f"GROQ      : {'OK (' + cfg.groq_model + ', secours=' + ','.join(cfg.groq_fallback_models) + ')' if cfg.groq_api_key else 'OFF (mode règles locales)'}")
            print(f"EBAY API  : {'OK' if (cfg.ebay_client_id and cfg.ebay_client_secret) else 'OFF (optionnel)'}")
            return

        if args.test_discord:
            cfg = ensure_required_keys(cfg, ["DISCORD_WEBHOOK"], force_dry_run=args.dry_run)
            ok = send_discord(cfg, {
                "allowed_mentions": {"parse": []},
                "embeds": [{
                    "title": "✅ PCBot connecté",
                    "description": f"Zone : **{cfg.default_location}** (≤ {cfg.search_radius_km:.0f} km) • Remise max : **{cfg.max_discount_pct:.0f}%**",
                    "color": 0x2ECC71,
                    "timestamp": now_iso(),
                }],
            })
            print("Discord :", "OK" if ok else "ÉCHEC")
            sys.exit(0 if ok else 1)

        if args.test_imap:
            cfg = ensure_required_keys(cfg, ["EMAIL_USER", "EMAIL_PASS"], force_dry_run=args.dry_run)
            mail = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port, timeout=20)
            mail.login(cfg.email_user, cfg.email_pass)
            st, info = mail.select(cfg.imap_folder, readonly=True)
            mail.logout()
            print(f"IMAP OK : {st} ({info[0].decode() if info and info[0] else '?'} messages dans {cfg.imap_folder})")
            return

        cfg = ensure_required_keys(cfg, ["DISCORD_WEBHOOK", "EMAIL_USER", "EMAIL_PASS"], force_dry_run=args.dry_run)

        if args.once:
            run_cycle(conn, keys_file, force_dry_run=args.dry_run)
            return

        log.info(
            "Démarrage PCBot | fichier=%s | %s (≤%.0f km) | remise_max=%.0f%% | intervalle=%ss | groq=%s",
            keys_file.name, cfg.default_location, cfg.search_radius_km,
            cfg.max_discount_pct, cfg.poll_interval_seconds,
            "ON" if cfg.groq_api_key else "OFF",
        )
        while running:
            run_cycle(conn, keys_file, force_dry_run=args.dry_run)
            cfg = load_config(keys_file, force_dry_run=args.dry_run)
            for _ in range(cfg.poll_interval_seconds):
                if not running:
                    break
                time.sleep(1)
    finally:
        conn.close()
        log.info("PCBot arrêté.")


if __name__ == "__main__":
    main()
