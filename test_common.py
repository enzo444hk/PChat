import email
import email.message
import email.policy
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from alert_bot import (
    MAX_STATE_IDS,
    classify_saved_search_email,
    decode_mime_header,
    extract_saved_search_ads,
    extract_link_domains,
    extract_message_text,
    find_ad_links,
    imap_internal_date,
    is_recent_email,
    load_state,
    save_state,
)


class MimeTests(unittest.TestCase):
    def test_decodes_mime_subject_and_body(self):
        subject = decode_mime_header("=?utf-8?b?QWxlcnRlIMOpbGVjdHJvbmlxdWU=?=")
        self.assertEqual(subject, "Alerte électronique")

        message = email.message_from_string(
            "MIME-Version: 1.0\r\n"
            "Content-Type: multipart/alternative; boundary=split\r\n\r\n"
            "--split\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
            "Une annonce\r\n"
            "--split\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
            "<a href=\"https://www.leboncoin.fr/ad/voitures/123456.htm\">annonce</a>"
            "&amp; suite\r\n--split--\r\n",
            policy=email.policy.default,
        )
        body = extract_message_text(message)
        self.assertIn("Une annonce", body)
        self.assertIn("& suite", body)


class LinkTests(unittest.TestCase):
    def test_extracts_unique_ad_urls_and_decodes_html_entities(self):
        body = (
            "Voir https://www.leboncoin.fr/ad/voitures/123456.htm?x=1&amp;y=2 "
            "ou <a href=\"https://www.leboncoin.fr/ad/voitures/123456.htm\">ici</a>"
        )
        ads = find_ad_links(body, r"https?://(?:www\.)?leboncoin\.fr/(?:ad/)?[a-zA-Z0-9_-]+/(\d+)(?:\.htm)?")
        self.assertEqual(len(ads), 1)
        self.assertEqual(ads[0][0], "123456")
        self.assertIn("&y=2", ads[0][1])

    def test_unrecognized_links_still_expose_domains(self):
        body = (
            "https://redirect.example/click?id=7 "
            "<a href=\"https://mail.leboncoin.fr/track\">alerte</a>"
        )
        self.assertEqual(find_ad_links(body, r"leboncoin\.fr/ad/(\d+)"), [])
        self.assertEqual(
            extract_link_domains(body),
            ["redirect.example", "mail.leboncoin.fr"],
        )


class SavedSearchTests(unittest.TestCase):
    def make_message(self, sender, subject, body):
        message = email.message.EmailMessage()
        message["From"] = sender
        message["Subject"] = subject
        message["Date"] = "Mon, 21 Dec 2026 10:00:00 +0000"
        message.set_content(body)
        return message

    def classify(self, sender, subject, body, search_filter=""):
        return classify_saved_search_email(
            self.make_message(sender, subject, body),
            {"saved_search_filter": search_filter},
        )

    def test_single_saved_search_result_is_normalized(self):
        ads, reason = self.classify(
            "Leboncoin <no.reply@leboncoin.fr>",
            "pc rtx 4060 sans processeur : 1 nouveau résultat",
            "1 nouvelle annonce correspondant à votre recherche a été publiée !\n"
            "https://www.leboncoin.fr/vi/123456.htm#xtor=ES-3999-[MYSRCH]",
        )
        self.assertIsNone(reason)
        self.assertEqual(ads, [("123456", "https://www.leboncoin.fr/vi/123456.htm")])

    def test_multiple_results_are_normalized_and_deduplicated(self):
        ads, reason = self.classify(
            "no.reply@leboncoin.fr",
            "pc rtx 4060 sans processeur : 2 nouveaux résultats",
            "Voir les résultats :\n"
            "https://www.leboncoin.fr/vi/123456.htm?utm_source=mail\n"
            "https://www.leboncoin.fr/vi/789012.htm#xtor=ES-3999-[MYSRCH]\n"
            "https://www.leboncoin.fr/vi/123456.htm",
        )
        self.assertIsNone(reason)
        self.assertEqual(
            ads,
            [
                ("123456", "https://www.leboncoin.fr/vi/123456.htm"),
                ("789012", "https://www.leboncoin.fr/vi/789012.htm"),
            ],
        )

    def test_html_body_and_encoded_tracking_url_are_accepted(self):
        message = email.message.EmailMessage()
        message["From"] = "no.reply@leboncoin.fr"
        message["Subject"] = "Recherche : 1 nouveau résultat"
        message.set_content(
            '<p>1 nouvelle annonce correspondant à votre recherche a été publiée !</p>'
            '<a href="https://www.leboncoin.fr/vi/456789.htm?x=1&amp;y=2'
            '#xtor=ES-3999-[MYSRCH]">Voir l’annonce</a>',
            subtype="html",
        )
        ads, reason = classify_saved_search_email(message, {"saved_search_filter": ""})
        self.assertIsNone(reason)
        self.assertEqual(ads, [("456789", "https://www.leboncoin.fr/vi/456789.htm")])

    def test_saved_search_filter_is_case_insensitive(self):
        message = self.make_message(
            "no.reply@leboncoin.fr",
            "pc rtx 4060 sans processeur : 1 nouveau résultat",
            "Correspondant à votre recherche\nhttps://www.leboncoin.fr/vi/123456.htm",
        )
        ads, reason = classify_saved_search_email(
            message, {"saved_search_filter": "PC RTX 4060 SANS PROCESSEUR"}
        )
        self.assertIsNone(reason)
        self.assertEqual(len(ads), 1)

        ads, reason = classify_saved_search_email(
            message, {"saved_search_filter": "vélo,console"}
        )
        self.assertEqual(ads, [])
        self.assertEqual(reason, "filtered_search_name")

    def test_non_saved_search_emails_are_rejected(self):
        cases = [
            (
                "no.reply@leboncoin.fr",
                "Nouvelle annonce de vendeur123",
                "Une annonce vient d'être publiée.",
                "ignored_subject",
            ),
            (
                "contact@messagerie.leboncoin.fr",
                'Nouveau message pour "Mon annonce" sur leboncoin',
                "Message reçu.",
                "ignored_sender",
            ),
            (
                "contact@messagerie.leboncoin.fr",
                'Un nouveau contact pour "Mon annonce" sur leboncoin',
                "Contact reçu.",
                "ignored_sender",
            ),
            (
                "no.reply@leboncoin.fr",
                "Confirmation d'envoi de votre colis pour la commande 123",
                "Colis envoyé.",
                "ignored_subject",
            ),
            (
                "no.reply@leboncoin.fr",
                'Votre annonce "Mon annonce" est en ligne',
                "Annonce publiée.",
                "ignored_subject",
            ),
            (
                "no.reply@leboncoin.fr",
                "Suppression de vos annonces sur leboncoin.fr",
                "Annonce supprimée.",
                "ignored_subject",
            ),
            (
                "info@news.leboncoin.fr",
                "Votre offre a été refusée",
                "Offre refusée.",
                "ignored_sender",
            ),
            (
                "info@news.leboncoin.fr",
                'L’article "Objet" vous attend !',
                "Revenez le voir.",
                "ignored_sender",
            ),
            (
                '"leboncoin" <spoof@example.net>',
                "pc rtx 4060 sans processeur : 1 nouveau résultat",
                "Correspondant à votre recherche https://www.leboncoin.fr/vi/123456.htm",
                "ignored_sender",
            ),
        ]
        for sender, subject, body, expected_reason in cases:
            with self.subTest(sender=sender, subject=subject):
                ads, reason = self.classify(sender, subject, body)
                self.assertEqual(ads, [])
                self.assertEqual(reason, expected_reason)

    def test_body_marker_and_listing_url_are_both_required(self):
        ads, reason = self.classify(
            "no.reply@leboncoin.fr",
            "Recherche : 1 nouveau résultat",
            "Voici votre annonce : https://www.leboncoin.fr/vi/123456.htm",
        )
        self.assertEqual(ads, [])
        self.assertEqual(reason, "ignored_body")

        ads, reason = self.classify(
            "no.reply@leboncoin.fr",
            "Recherche : 1 nouveau résultat",
            "Correspondant à votre recherche, mais aucun lien d'annonce.",
        )
        self.assertEqual(ads, [])
        self.assertEqual(reason, "no_listing_url")

    def test_only_emails_since_process_start_are_recent(self):
        received_at = imap_internal_date(
            b'1 (UID 42 INTERNALDATE "21-Dec-2026 10:00:00 +0000" BODY[] {10})'
        )
        self.assertEqual(
            received_at, datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
        )
        self.assertTrue(
            is_recent_email(
                received_at, datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
            )
        )
        self.assertFalse(
            is_recent_email(
                received_at, datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)
            )
        )


class StateTests(unittest.TestCase):
    def test_state_is_written_atomically_and_capped(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lbc_seen.json"
            ids = [f"ad:{index}" for index in range(MAX_STATE_IDS + 1)]
            save_state(path, ids)
            loaded = load_state(path)
            self.assertEqual(len(loaded), MAX_STATE_IDS)
            self.assertEqual(loaded[0], "ad:1")
            self.assertEqual(loaded[-1], f"ad:{MAX_STATE_IDS}")
            self.assertEqual(list(Path(directory).iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
