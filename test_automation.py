import base64
import email.message
import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from classifier import classify_email
from common import (
    StateStore,
    _fallback_webpc_inventory,
    find_buy_target,
    find_sell_item,
    load_pricing_config,
    merge_sell_inventory,
)
from negotiator import Decision, negotiate
from notifier import route_webhook, _chunks
from webpc_sync import (
    clear_webpc_cache,
    get_webpc_inventory,
    parse_inventory_html,
    parse_inventory_json,
)


BUY_PRICING = {
    "sell_inventory": [
        {
            "match_keywords": ["rtx 4060"],
            "title": "RTX 4060",
            "cost_price": 250,
            "listed_price": 360,
            "min_sell_price": 350,
            "shipping_allowed": True,
            "location": "Paris",
            "specs_summary": "GPU",
            "condition": "Bon état",
        }
    ],
    "buy_targets": [
        {
            "search_name": "rtx 4060",
            "keywords": ["RTX 4060"],
            "target_buy_price": 400,
            "max_buy_price": 500,
            "opening_style": "polite",
            "required_checks": ["facture"],
        }
    ],
}


def make_email(sender, subject, body=""):
    message = email.message.EmailMessage()
    message["From"] = sender
    message["Subject"] = subject
    message.set_content(body)
    return message


class ClassificationTests(unittest.TestCase):
    def test_saved_search_email_one_and_two_results(self):
        body = (
            "1 nouvelle annonce correspondant à votre recherche a été publiée !\n"
            "https://www.leboncoin.fr/vi/123456.htm#xtor=ES-3999-[MYSRCH]"
        )
        result = classify_email(
            make_email(
                "Leboncoin <no.reply@leboncoin.fr>",
                "PC RTX 4060 : 1 nouveau résultat",
                body,
            )
        )
        self.assertEqual(result.category, "saved_search_alert")
        self.assertEqual(result.ad_urls, ["https://www.leboncoin.fr/vi/123456.htm"])

        result = classify_email(
            make_email(
                "no.reply@leboncoin.fr",
                "PC RTX 4060 : 2 nouveaux résultats",
                "Voir les résultats : https://www.leboncoin.fr/vi/123456.htm?utm_source=x "
                "https://www.leboncoin.fr/vi/789012.htm#xtor=ES-3999-[MYSRCH]",
            )
        )
        self.assertEqual(
            result.ad_urls,
            [
                "https://www.leboncoin.fr/vi/123456.htm",
                "https://www.leboncoin.fr/vi/789012.htm",
            ],
        )

    def test_filter_and_buyer_subjects(self):
        alert = make_email(
            "no.reply@leboncoin.fr",
            "PC RTX : 1 nouveau résultat",
            "Correspondant à votre recherche https://www.leboncoin.fr/vi/1.htm",
        )
        self.assertEqual(classify_email(alert, "pc rtx").category, "saved_search_alert")
        self.assertEqual(classify_email(alert, "console").reason, "filtered_search_name")

        for subject in (
            'Nouveau message pour "Vélo route" sur leboncoin',
            'Un nouveau contact pour "Vélo route" sur leboncoin',
        ):
            result = classify_email(
                make_email("vendeur@messagerie.leboncoin.fr", subject, "Message acheteur")
            )
            self.assertEqual(result.category, "buyer_message")
            self.assertEqual(result.listing_title, "Vélo route")

    def test_informative_and_ignored_emails(self):
        order = classify_email(
            make_email("no.reply@leboncoin.fr", "Confirmation d'envoi de votre colis")
        )
        self.assertEqual(order.category, "order_or_sale")
        listing = classify_email(
            make_email("no.reply@leboncoin.fr", "Votre annonce est en ligne")
        )
        self.assertEqual(listing.category, "listing_status")
        ignored_cases = [
            ("no.reply@leboncoin.fr", "Nouvelle annonce de vendeur"),
            ("info@news.leboncoin.fr", "Votre offre a été refusée"),
            ("enquete@satisfaction.leboncoin.fr", "Donnez votre avis"),
            ("noreply@trustpilotmail.com", "Avis"),
            ("noreply@qemailserver.com", "Enquête"),
            ('"leboncoin" <spoof@example.net>', "PC RTX : 1 nouveau résultat"),
        ]
        for sender, subject in ignored_cases:
            with self.subTest(sender=sender):
                self.assertEqual(
                    classify_email(make_email(sender, subject)).category, "ignored"
                )

    def test_listing_urls_reject_other_hosts_ports_and_multiple_from_addresses(self):
        result = classify_email(
            make_email(
                "no.reply@leboncoin.fr",
                "Recherche : 1 nouveau résultat",
                "Correspondant à votre recherche "
                "https://leboncoin.fr:8443/vi/123.htm "
                "https://evil.example/vi/456.htm",
            )
        )
        self.assertEqual(result.category, "ignored")
        self.assertEqual(result.reason, "no_listing_url")
        result = classify_email(
            make_email(
                "no.reply@leboncoin.fr, spoof@example.net",
                "Recherche : 1 nouveau résultat",
                "Correspondant à votre recherche https://www.leboncoin.fr/vi/123.htm",
            )
        )
        self.assertEqual(result.category, "ignored")


class PricingTests(unittest.TestCase):
    def test_pricing_base64_precedes_file_and_lookup(self):
        encoded = base64.b64encode(json.dumps(BUY_PRICING).encode()).decode()
        loaded = load_pricing_config(
            {
                "PRICING_JSON_B64": encoded,
                "PRICING_FILE": "/missing",
                "WEBPC_URL": "",
            },
        )
        self.assertEqual(find_sell_item(loaded, "Carte RTX 4060"), BUY_PRICING["sell_inventory"][0])
        self.assertEqual(find_buy_target(loaded, "unknown"), None)
        self.assertEqual(find_buy_target(loaded, "rtx 4060"), BUY_PRICING["buy_targets"][0])


class _MockResponse(io.BytesIO):
    def __init__(self, body, content_type):
        super().__init__(body)
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


class WebPCSyncTests(unittest.TestCase):
    def setUp(self):
        clear_webpc_cache()

    def test_public_json_parsing_computes_floor_and_ignores_sold(self):
        payload = {
            "pcs": [
                {
                    "title": "PC Ryzen 7 RTX 4070",
                    "price": "1 000 €",
                    "description": "Configuration performante",
                },
                {
                    "title": "PC Ryzen 5 vendu",
                    "price": "700 €",
                    "description": "Vendu",
                },
                {
                    "title": "PC Ryzen 9 9950X",
                    "price": "2000 €",
                    "available": False,
                },
            ]
        }
        inventory = parse_inventory_json(payload)
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["listed_price"], 1000)
        self.assertEqual(inventory[0]["min_sell_price"], 900)
        self.assertEqual(inventory[0]["cost_price"], None)
        self.assertEqual(inventory[0]["source"], "webpc")
        self.assertTrue(inventory[0]["match_keywords"])

    def test_public_json_endpoint_is_used_first(self):
        response = _MockResponse(
            b'{"pcs":[{"name":"PC Ryzen 7 7800X3D","price":1500}]}',
            "application/json",
        )
        env = {
            "WEBPC_URL": "https://shop.example/",
            "WEBPC_CACHE_SECONDS": "600",
        }
        with patch("webpc_sync.urllib.request.urlopen", return_value=response) as urlopen:
            inventory = get_webpc_inventory(env, now=1000)
        self.assertEqual(inventory[0]["min_sell_price"], 1350)
        self.assertTrue(urlopen.call_args.args[0].full_url.endswith("/api/pcs"))

    def test_html_fallback_extracts_title_price_and_specs(self):
        page = """
        <html><article class="pc-card">
          <h2>PC Ryzen 5 5600 RTX 3060</h2>
          <p>Ryzen 5, 16 Go RAM et SSD 1 To.</p>
          <strong>850 €</strong>
        </article></html>
        """
        inventory = parse_inventory_html(page)
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["title"], "PC Ryzen 5 5600 RTX 3060")
        self.assertEqual(inventory[0]["listed_price"], 850)
        self.assertEqual(inventory[0]["min_sell_price"], 765)
        self.assertIn("16 Go RAM", inventory[0]["specs_summary"])

    def test_api_unavailable_falls_back_to_public_html(self):
        page = (
            b'<article class="pc-card"><h2>PC Ryzen 5 RTX 3060</h2>'
            b'<p>PC en excellent etat</p><strong>850 EUR</strong></article>'
        )
        failure = HTTPError(
            "https://shop.example/api/pcs", 404, "Not found", {}, None
        )
        with patch(
            "webpc_sync.urllib.request.urlopen",
            side_effect=[failure, _MockResponse(page, "text/html")],
        ):
            inventory = get_webpc_inventory(
                {"WEBPC_URL": "https://shop.example/", "WEBPC_CACHE_SECONDS": "600"},
                now=5000,
            )
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["listed_price"], 850)

    def test_local_pricing_overrides_sensitive_synced_fields(self):
        local = {
            "title": "PC Ryzen 7 RTX 4070",
            "match_keywords": ["rtx 4070"],
            "cost_price": 650,
            "listed_price": 1100,
            "min_sell_price": 1000,
            "shipping_allowed": False,
            "location": "Saint-Brieuc",
        }
        remote = {
            "title": "PC Ryzen 7 RTX 4070",
            "match_keywords": ["pc", "ryzen", "4070"],
            "cost_price": None,
            "listed_price": 1200,
            "min_sell_price": 1080,
            "shipping_allowed": True,
            "location": "Lamballe",
            "specs_summary": "Specs WebPC",
            "condition": "Bon état",
            "source": "webpc",
        }
        merged = merge_sell_inventory([local], [remote])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["cost_price"], 650)
        self.assertEqual(merged[0]["min_sell_price"], 1000)
        self.assertFalse(merged[0]["shipping_allowed"])
        self.assertEqual(merged[0]["location"], "Saint-Brieuc")
        self.assertEqual(merged[0]["listed_price"], 1200)
        self.assertEqual(merged[0]["specs_summary"], "Specs WebPC")

    def test_load_pricing_merges_webpc_without_changing_local_file(self):
        local_config = {
            "sell_inventory": [BUY_PRICING["sell_inventory"][0]],
            "buy_targets": BUY_PRICING["buy_targets"],
        }
        remote = {
            **BUY_PRICING["sell_inventory"][0],
            "listed_price": 380,
            "min_sell_price": 342,
            "source": "webpc",
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pricing.json"
            path.write_text(json.dumps(local_config), encoding="utf-8")
            with patch("webpc_sync.get_webpc_inventory", return_value=[remote]):
                loaded = load_pricing_config(
                    {"PRICING_FILE": str(path), "WEBPC_URL": "https://shop.example/"}
                )
        self.assertEqual(loaded["sell_inventory"][0]["min_sell_price"], 350)
        self.assertEqual(loaded["sell_inventory"][0]["listed_price"], 380)

    def test_unreachable_webpc_returns_last_valid_cache_or_empty(self):
        env = {
            "WEBPC_URL": "https://shop.example/",
            "WEBPC_CACHE_SECONDS": "1",
        }
        body = b'{"pcs":[{"title":"PC Ryzen 7 7800X3D","price":"1000 EUR"}]}'
        with patch(
            "webpc_sync.urllib.request.urlopen",
            return_value=_MockResponse(body, "application/json"),
        ):
            cached = get_webpc_inventory(env, now=1000)
        with patch(
            "webpc_sync.urllib.request.urlopen",
            side_effect=TimeoutError("sleeping Render"),
        ):
            stale = get_webpc_inventory(env, now=1002)
        self.assertEqual(stale, cached)

        clear_webpc_cache()
        with patch(
            "webpc_sync.urllib.request.urlopen",
            side_effect=HTTPError("https://shop.example/api/pcs", 404, "Not found", {}, None),
        ):
            self.assertEqual(get_webpc_inventory(env, now=2000), [])

    def test_docker_bundled_fallback_uses_html_parser_without_webpc_module(self):
        clear_webpc_cache()
        env = {
            "WEBPC_URL": "https://shop.example/",
            "WEBPC_CACHE_SECONDS": "0",
        }
        html_body = (
            b'<article class="pc-card"><h2>PC Ryzen 7 RTX 4070</h2>'
            b'<p>Configuration 32 Go et SSD 1 To</p><strong>1200 EUR</strong></article>'
        )
        failure = HTTPError("https://shop.example/api/pcs", 404, "Not found", {}, None)
        with patch(
            "common.urllib.request.urlopen",
            side_effect=[failure, _MockResponse(html_body, "text/html")],
        ):
            inventory = _fallback_webpc_inventory(env)
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["min_sell_price"], 1080)


class NegotiationGuardTests(unittest.TestCase):
    def model_result(self, message="", proposed_price=None):
        return {
            "action": "send",
            "message": message,
            "proposed_price": proposed_price,
            "reason": "draft",
        }

    def sell(self, message, proposed_price=None, **env):
        with patch(
            "negotiator._gemini_json",
            return_value=self.model_result(message, proposed_price),
        ):
            return negotiate(
                "sell",
                pricing=BUY_PRICING,
                listing_title="RTX 4060",
                api_key="test-key",
                env={"NEGOTIATION_MODE": "both", **env},
            )

    def buy(self, message, proposed_price=None):
        with patch(
            "negotiator._gemini_json",
            return_value=self.model_result(message, proposed_price),
        ):
            return negotiate(
                "buy",
                pricing=BUY_PRICING,
                search_name="rtx 4060",
                listing_title="Carte RTX",
                listing_price=450,
                api_key="test-key",
                env={"NEGOTIATION_MODE": "both"},
            )

    def test_sell_minimum_guards_apply_to_structured_price_and_text(self):
        for message, price in (("Je peux accepter.", 320), ("Ok pour 320€", None)):
            decision = self.sell(message, price)
            self.assertEqual(decision.action, "escalate_human")
            self.assertEqual(decision.reason, "below_min_sell_price")
        decision = self.sell("Le prix est de 350€.")
        self.assertEqual(decision.action, "escalate_human")
        self.assertEqual(decision.reason, "protected_sell_price_disclosed")

    def test_buy_maximum_guards_apply_to_structured_price_and_text(self):
        decision = self.buy("Je vous propose 450€.", 520)
        self.assertEqual(decision.action, "escalate_human")
        self.assertEqual(decision.reason, "above_max_buy_price")
        decision = self.buy("Je vous propose 520 euros.", None)
        self.assertEqual(decision.action, "escalate_human")
        self.assertEqual(decision.reason, "above_max_buy_price")

    def test_unknown_item_and_missing_api_key_escalate(self):
        result = negotiate(
            "sell",
            pricing=BUY_PRICING,
            listing_title="Objet inconnu",
            api_key="key",
        )
        self.assertEqual(result.action, "escalate_human")
        self.assertEqual(result.reason, "sell_inventory_item_not_found")
        result = negotiate(
            "buy",
            pricing=BUY_PRICING,
            search_name="rtx 4060",
            api_key="",
        )
        self.assertEqual(result.action, "escalate_human")
        self.assertEqual(result.reason, "gemini_api_key_missing")

    def test_invalid_model_shape_never_becomes_send(self):
        with patch("negotiator._gemini_json", return_value={"action": "send"}):
            result = negotiate(
                "sell",
                pricing=BUY_PRICING,
                listing_title="RTX 4060",
                api_key="test-key",
                env={"NEGOTIATION_MODE": "both"},
            )
        self.assertEqual(result.action, "escalate_human")
        self.assertTrue(result.reason.startswith("gemini_error:"))

    def test_content_safety_guards(self):
        unsafe = [
            ("Contactez-moi sur https://example.net", "forbidden_url_or_email"),
            ("Appelez-moi au 06 12 34 56 78", "forbidden_phone"),
            ("Je peux payer par PayPal", "forbidden_term"),
            ("Je peux payer par WhatsApp", "forbidden_term"),
            ("Je peux faire un virement", "forbidden_term"),
        ]
        for message, reason in unsafe:
            with self.subTest(message=message):
                decision = self.sell(message)
                self.assertEqual(decision.action, "escalate_human")
                self.assertEqual(decision.reason, reason)
        decision = self.sell("Ceci est un message trop long.", MAX_MESSAGE_LENGTH=5)
        self.assertEqual(decision.reason, "message_too_long")


class StateAndRoutingTests(unittest.TestCase):
    def test_rate_turn_and_circuit_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            state = StateStore(Path(directory) / "state.json")
            state.add("seen_ad_ids", "123456")
            state.add("replied_message_keys", "email-key")
            reloaded_ids = StateStore(state.path)
            self.assertTrue(reloaded_ids.contains("seen_ad_ids", "123456"))
            self.assertTrue(reloaded_ids.contains("replied_message_keys", "email-key"))
            now = 1_000_000.0
            self.assertEqual(state.can_send(now, 2, 3, 90), (True, "ok"))
            state.record_send(now)
            self.assertEqual(state.can_send(now + 30, 2, 3, 90)[1], "minimum_send_interval")
            state.record_send(now + 100)
            self.assertEqual(state.can_send(now + 200, 1, 3, 90)[1], "hourly_message_limit")
            state.record_send(now + 3700)
            self.assertEqual(state.can_send(now + 3701, 5, 3, 0)[1], "daily_message_limit")
            self.assertEqual(state.increment_turns("thread", 2), 1)
            self.assertEqual(state.increment_turns("thread", 2), 2)
            state.set_circuit_breaker(now + 5000)
            self.assertEqual(state.can_send(now + 4000, 5, 20, 0)[1], "circuit_breaker_active")
            reloaded = StateStore(state.path)
            self.assertTrue(reloaded.circuit_is_open(now + 4000))
            self.assertEqual(reloaded.conversation_turns("thread"), 2)

    def test_discord_category_route_falls_back_to_global(self):
        env = {
            "DISCORD_WEBHOOK": "https://discord.test/global",
            "DISCORD_WEBHOOK_BUY": "https://discord.test/buy",
            "DISCORD_WEBHOOK_ORDERS": "https://discord.test/orders",
            "DISCORD_WEBHOOK_LISTINGS": "https://discord.test/listings",
            "DISCORD_WEBHOOK_SYSTEM": "https://discord.test/system",
        }
        self.assertEqual(route_webhook("saved_search_alert", env), env["DISCORD_WEBHOOK_BUY"])
        self.assertEqual(route_webhook("buyer_message", env), env["DISCORD_WEBHOOK"])
        self.assertEqual(route_webhook("order_or_sale", env), env["DISCORD_WEBHOOK_ORDERS"])
        self.assertEqual(route_webhook("listing_status", env), env["DISCORD_WEBHOOK_LISTINGS"])
        self.assertEqual(route_webhook("system", env), env["DISCORD_WEBHOOK_SYSTEM"])
        self.assertLessEqual(max(map(len, _chunks("x" * 5000))), 1900)


if __name__ == "__main__":
    unittest.main()
