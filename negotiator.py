"""Gemini negotiation and mandatory Python safety guards."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import Mapping

from common import find_pricing_item, load_pricing


EURO_AMOUNT_RE = re.compile(r"\d+(?:[.,]\d{1,2})?\s*(?:€|euros?|eur)(?![A-Za-z])", re.IGNORECASE)
FORBIDDEN_KEYWORDS = (
    "paypal", "lydia", "wero", "virement", "iban", "rib", "whatsapp", "telegram",
    "sms", "hors plateforme", "hors leboncoin", "cheque", "chèque",
)


@dataclass
class NegotiationDecision:
    action: str
    message: str
    proposed_price: int | None
    reason: str

    def to_dict(self) -> dict:
        return asdict(self)


def parse_amount(text: str) -> float:
    match = re.match(r"(\d+(?:[.,]\d{1,2})?)", text)
    return float(match.group(1).replace(",", ".")) if match else 0.0


def apply_hard_guards(
    decision: Mapping | NegotiationDecision,
    mode: str,
    *,
    pricing: Mapping | None = None,
    title: str = "",
    search_name: str = "",
) -> NegotiationDecision:
    if isinstance(decision, NegotiationDecision):
        result = decision
    elif isinstance(decision, Mapping):
        action = str(decision.get("action", "escalate_human"))
        message = str(decision.get("message", "") or "")
        proposed = decision.get("proposed_price")
        proposed_price = int(proposed) if isinstance(proposed, (int, float)) and not isinstance(proposed, bool) else None
        result = NegotiationDecision(action, message, proposed_price, str(decision.get("reason", "") or ""))
    else:
        result = NegotiationDecision("escalate_human", "", None, "invalid_llm_response")

    if not os.getenv("GEMINI_API_KEY", "").strip():
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "gemini_api_key_missing")
    if result.action not in {"send", "escalate_human", "ignore"}:
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "invalid_llm_action")
    if result.action != "send":
        return result

    configured_mode = os.getenv("NEGOTIATION_MODE", "both").strip().casefold()
    allowed = {
        "both": mode in {"sell", "buy"},
        "sell_only": mode == "sell",
        "buy_only": mode == "buy",
    }
    if configured_mode == "off" or not allowed.get(configured_mode, False):
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "negotiation_mode_disabled")

    message_lower = result.message.casefold()
    if re.search(r"https?://|www\.", message_lower):
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "external_url")
    if re.search(r"\b[\w.-]+@[\w.-]+\.[A-Za-z]{2,}\b", result.message):
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "email_address")
    if re.search(r"(?<!\d)(?:0[1-9](?:[ .-]?\d{2}){4})(?!\d)", result.message):
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "phone_number")
    if any(keyword in message_lower for keyword in FORBIDDEN_KEYWORDS):
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "forbidden_keyword")
    if len(result.message) > int(os.getenv("MAX_MESSAGE_LENGTH", "450")):
        return NegotiationDecision("escalate_human", result.message, result.proposed_price, "message_too_long")

    pricing = load_pricing() if pricing is None else pricing
    if mode == "sell":
        item = find_pricing_item(pricing, "sell_inventory", title=title)
        if item is None:
            return NegotiationDecision("escalate_human", result.message, result.proposed_price, "pricing_item_not_found")
        minimum = float(item["min_sell_price"])
        if result.proposed_price is not None and result.proposed_price < minimum:
            return NegotiationDecision("escalate_human", result.message, result.proposed_price, "below_min_sell_price")
        for match in EURO_AMOUNT_RE.findall(result.message):
            if parse_amount(match) < minimum:
                return NegotiationDecision("escalate_human", result.message, result.proposed_price, "below_min_sell_price")
    elif mode == "buy":
        item = find_pricing_item(pricing, "buy_targets", search_name=search_name)
        if item is None:
            return NegotiationDecision("escalate_human", result.message, result.proposed_price, "pricing_item_not_found")
        maximum = float(item["max_buy_price"])
        if result.proposed_price is not None and result.proposed_price > maximum:
            return NegotiationDecision("escalate_human", result.message, result.proposed_price, "above_max_buy_price")
        for match in EURO_AMOUNT_RE.findall(result.message):
            if parse_amount(match) > maximum:
                return NegotiationDecision("escalate_human", result.message, result.proposed_price, "above_max_buy_price")

    return result


def _gemini_request(payload: Mapping) -> Mapping:
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    api_key = os.getenv("GEMINI_API_KEY", "")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
        method="POST",
    )

    for attempt in range(2):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                result = json.loads(response.read().decode("utf-8"))
            candidates = result.get("candidates", [])
            if not candidates:
                raise ValueError("Réponse Gemini sans candidat")
            content = candidates[0].get("content", {}).get("parts", [])
            text = "".join(part.get("text", "") for part in content)
            parsed = json.loads(text)
            if not isinstance(parsed, dict):
                raise ValueError("Réponse Gemini JSON invalide")
            return parsed
        except urllib.error.HTTPError as exc:
            if exc.code not in {429} and not 500 <= exc.code < 600:
                raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
            pass
        if attempt == 0:
            time.sleep(0.5)
    raise RuntimeError("Gemini indisponible après une seule relance")


def generate_negotiation(
    mode: str,
    *,
    title: str = "",
    search_name: str = "",
    price: int | None = None,
    description: str = "",
    history: list[dict] | None = None,
    pricing: Mapping | None = None,
) -> NegotiationDecision:
    pricing = load_pricing() if pricing is None else pricing
    item = find_pricing_item(
        pricing,
        "sell_inventory" if mode == "sell" else "buy_targets",
        title=title,
        search_name=search_name,
    )
    if item is None:
        return NegotiationDecision("escalate_human", "", None, "pricing_item_not_found")
    if not os.getenv("GEMINI_API_KEY", "").strip():
        return NegotiationDecision("escalate_human", "", None, "gemini_api_key_missing")

    if mode == "sell":
        system_prompt = (
            "Tu es un vendeur Leboncoin. Réponds en français courant, naturellement. "
            "S'appuie uniquement sur les spécifications, l'état, la livraison, le lieu et l'historique réel. "
            f"Fourchette autorisée: {item['min_sell_price']} à {item['listed_price']} euros."
        )
    else:
        system_prompt = (
            "Tu es un acheteur Leboncoin. Rédige un premier message humain et court. "
            "Pose les vérifications pertinentes et demande disponibilité/remise ou envoi."
        )
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps({
            "mode": mode,
            "title": title,
            "search_name": search_name,
            "price": price,
            "description": description,
            "history": history or [],
            "pricing": item,
        }, ensure_ascii=False)}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["send", "escalate_human", "ignore"]},
                    "message": {"type": "string"},
                    "proposed_price": {"type": ["integer", "null"]},
                    "reason": {"type": "string"},
                },
                "required": ["action", "message", "proposed_price", "reason"],
            },
        },
    }
    try:
        raw = _gemini_request(payload)
        decision = NegotiationDecision(
            str(raw.get("action", "escalate_human")),
            str(raw.get("message", "") or ""),
            raw.get("proposed_price") if isinstance(raw.get("proposed_price"), int) else None,
            str(raw.get("reason", "") or ""),
        )
    except Exception as exc:
        return NegotiationDecision("escalate_human", "", None, f"gemini_error:{type(exc).__name__}")
    return apply_hard_guards(decision, mode, pricing=pricing, title=title, search_name=search_name)


def negotiate(*args, **kwargs) -> NegotiationDecision:
    return generate_negotiation(*args, **kwargs)


def enforce_hard_guards(*args, **kwargs) -> NegotiationDecision:
    return apply_hard_guards(*args, **kwargs)


def validate_decision(*args, **kwargs) -> NegotiationDecision:
    return apply_hard_guards(*args, **kwargs)
