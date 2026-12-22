import os
import tempfile
import unittest
from unittest.mock import patch

from classifier import ClassifiedEmail, classify_email
from common import (
    circuit_breaker_active,
    conversation_turn_allowed,
    hourly_daily_limit_reached,
    minimum_send_interval_elapsed,
)
from negotiator import NegotiationDecision, apply_hard_guards
from notifier import route_webhook, split_discord_message


PRICING = {
    "sell_inventory": [{
        "match_keywords": ["iphone"],
        "title": "iPhone",
        "cost_price": 300,
        "listed_price": 450,
        "min_sell_price": 400,
        "shipping_allowed": True,
        "location": "Paris",
        "specs_summary": "Écran de 6 pouces",
        "condition": "Bon état",
    }],
    "buy_targets": [{
        "search_name": "Ordinateur portable",
        "keywords": ["pc", "ordinateur"],
        "target_buy_price": 450,
        "max_buy_price": 500,
        "opening_style": "courtois",
        "required_checks": ["facture"],
    }],
}


class ClassificationTests(unittest.TestCase):
    def test_saved_search_one_result(self):
        result = classify_email(
            subject="Ordinateur portable : 1 nouveau résultat",
            sender="no.reply@leboncoin.fr",
            body="Correspondant à votre recherche Voir les résultats : https://www.leboncoin.fr/vi/123.htm#xtor=EPR-1",
        )
        self.assertEqual(result.category, "saved_search_alert")
        self.assertEqual(result.search_name, "Ordinateur portable")
        self.assertEqual(result.ad_urls, ["https://www.leboncoin.fr/vi/123.htm"])

    def test_saved_search_two_results(self):
        result = classify_email(
            subject="PC : 2 nouveaux résultats",
            sender="NO.REPLY@LEBONCOIN.FR",
            body="Voir le résultat : https://leboncoin.fr/vi/456.htm?tracking=1",
        )
        self.assertEqual(result.category, "saved_search_alert")

    def test_buyer_message_forms(self):
        for subject in (
            'Nouveau message pour "iPhone 15" sur leboncoin',
            'Un nouveau contact pour "iPhone 15" sur leboncoin',
        ):
            result = classify_email(subject=subject, sender="buyer@messagerie.leboncoin.fr")
            self.assertEqual(result.category, "buyer_message")
            self.assertEqual(result.listing_title, "iPhone 15")

    def test_informational_categories(self):
        order = classify_email(subject="Votre article s'est vendu", sender="no.reply@leboncoin.fr")
        listing = classify_email(subject="Votre annonce est en ligne", sender="no.reply@leboncoin.fr")
        self.assertEqual(order.category, "order_or_sale")
        self.assertEqual(listing.category, "listing_status")

    def test_negative_senders_and_subjects(self):
        cases = (
            ("Nouvelle annonce de user123", "no.reply@leboncoin.fr"),
            ("Bon plan", "info@news.leboncoin.fr"),
            ("Votre enquête", "enquete@satisfaction.leboncoin.fr"),
            ("leboncoin", "leboncoin"),
            ("Nouvelle alerte", "attacker@example.com"),
        )
        for subject, sender in cases:
            self.assertEqual(classify_email(subject=subject, sender=sender).category, "ignored")

    def test_saved_search_filter(self):
        with patch.dict(os.environ, {"SAVED_SEARCH_FILTER": "vélo, mobilier"}):
            result = classify_email(
                subject="Ordinateur : 1 nouveau résultat",
                sender="no.reply@leboncoin.fr",
                body="Voir les résultats : https://www.leboncoin.fr/vi/123.htm",
            )
            self.assertEqual(result.category, "ignored")


class NegotiationGuardTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"GEMINI_API_KEY": "test", "NEGOTIATION_MODE": "both"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def sell(self, proposed, message="Bonjour, disponible.") -> NegotiationDecision:
        return apply_hard_guards(
            NegotiationDecision("send", message, proposed, ""),
            "sell",
            pricing=PRICING,
            title="iPhone 15",
        )

    def buy(self, proposed, message="Bonjour, disponible.") -> NegotiationDecision:
        return apply_hard_guards(
            NegotiationDecision("send", message, proposed, ""),
            "buy",
            pricing=PRICING,
            search_name="Ordinateur portable",
        )

    def test_sell_below_proposed_price(self):
        self.assertEqual(self.sell(350).action, "escalate_human")
        self.assertEqual(self.sell(350).reason, "below_min_sell_price")

    def test_sell_below_text_price(self):
        decision = self.sell(420, "Ok pour 320€.")
        self.assertEqual(decision.action, "escalate_human")
        self.assertEqual(decision.reason, "below_min_sell_price")

    def test_buy_above_proposed_price(self):
        decision = self.buy(550)
        self.assertEqual(decision.action, "escalate_human")
        self.assertEqual(decision.reason, "above_max_buy_price")

    def test_unknown_items_escalate(self):
        sell = apply_hard_guards(
            NegotiationDecision("send", "Bonjour", None, ""),
            "sell",
            pricing=PRICING,
            title="Objet inconnu",
        )
        buy = apply_hard_guards(
            NegotiationDecision("send", "Bonjour", None, ""),
            "buy",
            pricing=PRICING,
            search_name="Objet inconnu",
        )
        self.assertEqual(sell.reason, "pricing_item_not_found")
        self.assertEqual(buy.reason, "pricing_item_not_found")

    def test_content_guards(self):
        for message in (
            "Voir https://example.com",
            "Appelez-moi 06 12 34 56 78",
            "Paiement paypal possible",
            "Utilisez whatsapp",
            "Faisons un virement",
        ):
            self.assertEqual(self.sell(420, message).action, "escalate_human")

    def test_too_long_message(self):
        decision = self.sell(420, "a" * 451)
        self.assertEqual(decision.reason, "message_too_long")

    def test_missing_key_and_invalid_action(self):
        with patch.dict(os.environ, {}, clear=True):
            decision = apply_hard_guards(
                NegotiationDecision("send", "Bonjour", 420, ""),
                "sell",
                pricing=PRICING,
                title="iPhone",
            )
            self.assertEqual(decision.reason, "gemini_api_key_missing")


class RateAndRoutingTests(unittest.TestCase):
    def test_hourly_and_daily_limits(self):
        now = 100000
        stamps = [now - 100, now - 200]
        with patch.dict(os.environ, {"MAX_AUTO_MESSAGES_PER_HOUR": "2", "MAX_AUTO_MESSAGES_PER_DAY": "20"}):
            self.assertTrue(hourly_daily_limit_reached(stamps, now))

    def test_conversation_turn_limit(self):
        with patch.dict(os.environ, {"MAX_CONVERSATION_TURNS": "4"}):
            self.assertTrue(conversation_turn_allowed("thread", {"thread": 3}))
            self.assertFalse(conversation_turn_allowed("thread", {"thread": 4}))

    def test_minimum_send_interval(self):
        with patch.dict(os.environ, {"MIN_SECONDS_BETWEEN_SENDS": "90"}):
            self.assertFalse(minimum_send_interval_elapsed(100, 150))
            self.assertTrue(minimum_send_interval_elapsed(100, 200))

    def test_circuit_breaker(self):
        self.assertTrue(circuit_breaker_active(101, 100))
        self.assertFalse(circuit_breaker_active(99, 100))

    def test_discord_routes_and_fallback(self):
        env = {
            "DISCORD_WEBHOOK": "fallback",
            "DISCORD_WEBHOOK_BUY": "buy",
            "DISCORD_WEBHOOK_SELL": "sell",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(route_webhook("saved_search_alert"), "buy")
            self.assertEqual(route_webhook("buyer_message"), "sell")
            self.assertEqual(route_webhook("order_or_sale"), "fallback")

    def test_discord_message_split(self):
        chunks = split_discord_message("x" * 3801)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(max(map(len, chunks)), 1900)


if __name__ == "__main__":
    unittest.main()
