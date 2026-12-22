#!/usr/bin/env python3
"""À exécuter localement pour enregistrer une session Playwright Leboncoin."""

from __future__ import annotations

import os
from pathlib import Path


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright n'est pas installé. Lancez `pip install -r requirements.txt`.")
        return 2

    state_path = Path("storage_state.json")
    print("Outil local uniquement : ne lancez pas ce script sur Render.")
    print("Connectez-vous manuellement, acceptez les cookies, puis revenez ici.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=False)
        try:
            context = browser.new_context(locale="fr-FR")
            page = context.new_page()
            page.goto("https://www.leboncoin.fr", wait_until="domcontentloaded", timeout=30_000)
            input("Quand la connexion et les cookies sont prêts, appuyez sur Entrée ici… ")
            context.storage_state(path=str(state_path))
            os.chmod(state_path, 0o600)
        finally:
            browser.close()

    print(f"Session enregistrée dans {state_path} (fichier sensible, ne pas committer).")
    print("Copiez le base64 directement dans le gestionnaire de secrets Render, sans le journaliser :")
    print('PowerShell : [Convert]::ToBase64String([IO.File]::ReadAllBytes("storage_state.json")) | Set-Clipboard')
    print("Bash Linux (xclip) : base64 -w 0 storage_state.json | xclip -selection clipboard")
    print("Bash macOS : base64 < storage_state.json | pbcopy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
