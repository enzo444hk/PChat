import email
import email.policy
import tempfile
import unittest
from pathlib import Path

from alert_bot import (
    MAX_STATE_IDS,
    decode_mime_header,
    extract_link_domains,
    extract_message_text,
    find_ad_links,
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
