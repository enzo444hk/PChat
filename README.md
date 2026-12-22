# PChat — veille et négociation Leboncoin

Deux points d'entrée sont disponibles. `alert_bot.py` reste léger et stdlib-only (aucun navigateur) ; il classe les courriels, prépare un brouillon IA ou un texte générique, puis le route sur Discord. `bot.py` ajoute la lecture d'annonce/conversation et l'envoi Playwright. L'envoi est **désactivé par défaut** (`AUTO_SEND=false`).

L'automatisation est conservatrice : expéditeurs et formats d'objets sont validés strictement, les prix et messages sont revérifiés en Python après Gemini, les articles non configurés sont escaladés, et des limites de cadence, de tours, de doublons et un coupe-circuit sont appliqués. Aucun CAPTCHA/DataDome n'est contourné. En cas de blocage/403, le navigateur est mis en pause pendant `BLOCK_COOLDOWN_MINUTES` et le brouillon est notifié pour reprise manuelle. N'activez `AUTO_SEND=true` qu'après plusieurs cycles dry-run vérifiés.

## Préparation

1. **IMAP Gmail** : activez la validation en deux étapes et créez un mot de passe d'application. Configurez `EMAIL_USER` et `EMAIL_PASS` dans les secrets Render ou un fichier `.env` local ignoré par Git. Ne mettez jamais un secret dans le dépôt.
2. **Gemini (facultatif)** : créez une clé dans Google AI Studio et configurez `GEMINI_API_KEY`. Les appels utilisent l'API REST standard avec `urllib.request`, sans SDK Python. Sans clé, les achats ont un brouillon générique à valider manuellement ; aucune réponse de vente n'est envoyée.
3. **Tarification** : copiez `pricing.example.json` vers `pricing.json` en local, puis remplacez les exemples par vos données réelles. `pricing.json` est ignoré par Git et Docker. Sur Render, encodez le JSON pour la variable `PRICING_JSON_B64` sans l'écrire dans les logs :
   - PowerShell : `[Convert]::ToBase64String([IO.File]::ReadAllBytes("pricing.json")) | Set-Clipboard`
   - Bash Linux : `base64 -w 0 pricing.json | xclip -selection clipboard`
   - macOS : `base64 < pricing.json | pbcopy`

Le chargeur privilégie `PRICING_JSON_B64`, puis `PRICING_FILE` (défaut `pricing.json`). Si une recherche ou un article de vente n'a pas d'entrée correspondante, l'envoi automatique est bloqué et l'événement est escaladé. Le `cost_price` de l'exemple est fictif : gardez vos valeurs réelles uniquement dans le fichier local ignoré ou le secret base64 Render, jamais dans les logs.

4. **Session du navigateur (mode `bot.py` uniquement)** : en local, installez `pip install -r requirements.txt` et `playwright install chromium`, exécutez `python save_session.py`, connectez-vous manuellement et acceptez les cookies puis appuyez sur Entrée. Copiez le base64 affiché dans le secret Render `LBC_STORAGE_STATE_B64`. Le fichier `storage_state.json` est sensible, reste local et est exclu de Git/Docker ; ne le partagez pas et ne l'affichez pas dans les logs.

Les annonces publiées sur WebPC sont synchronisées périodiquement dans `sell_inventory` : l'API JSON est essayée en premier, puis la page HTML publique est analysée si nécessaire. En cas d'indisponibilité ou de réveil lent du service Render, le dernier résultat valide est conservé en mémoire ; sans cache, la tarification locale reste utilisable. Les valeurs locales `cost_price`, `min_sell_price`, `shipping_allowed` et `location` priment toujours sur WebPC.

## Format de `pricing.json`

Le dépôt contient `pricing.example.json` comme exemple factice. La structure attendue :

```json
{
  "sell_inventory": [
    {
      "match_keywords": ["rtx 4060"],
      "title": "Carte graphique RTX 4060",
      "cost_price": 250,
      "listed_price": 340,
      "min_sell_price": 315,
      "shipping_allowed": true,
      "location": "À compléter",
      "specs_summary": "Caractéristiques vérifiées",
      "condition": "État vérifié"
    }
  ],
  "buy_targets": [
    {
      "search_name": "pc rtx 4060 sans processeur",
      "keywords": ["RTX 4060"],
      "target_buy_price": 350,
      "max_buy_price": 420,
      "opening_style": "Poli et bref",
      "required_checks": ["Facture", "Boîte", "Test"]
    }
  ]
}
```

Configurez des planchers/plafonds réalistes ; les prix ne sont jamais déduits par le modèle. Les offres de prix formelles Leboncoin ne sont jamais utilisées : seul un message texte peut être envoyé.

## Déploiement Render

Un **Background Worker** est préférable pour une veille continue. Un **Web Service** fonctionne avec `PORT` et un health check `/`, mais une offre gratuite peut se mettre en veille. Montez un Persistent Disk avant de définir `STATE_DIR=/var/data`; sinon l'état sous `/tmp/lbc` peut être perdu au redéploiement.

### Mode léger `alert_bot.py`

- **Runtime** : Python
- **Build Command** : vide (ou `pip --version`)
- **Start Command** : `python alert_bot.py`
- **Service** : Background Worker recommandé.
- **Dépendances** : aucune dépendance Python externe requise par ce mode.

### Mode navigateur `bot.py`

- **Runtime** : Docker ; Render construit le `Dockerfile` à la racine.
- **Start Command** : celle du Dockerfile, `python bot.py`.
- **Service** : Background Worker recommandé.
- L'IP de datacenter peut être refusée ou afficher DataDome/CAPTCHA. Dans ce cas, le coupe-circuit arrête les interactions ; utilisez une machine Linux locale autorisée si l'accès depuis Render est bloqué. N'utilisez ni proxy ni contournement.

Pour tester le même conteneur sur un serveur Linux local avec Docker installé, placez les secrets dans `.env` (jamais dans Git), montez un dossier d'état, puis lancez :

```bash
docker build -t pchat .
mkdir -p ./lbc-data
docker run --rm --env-file .env -e STATE_DIR=/var/data \
  -v "$PWD/lbc-data:/var/data" pchat
```

Comme `pricing.json` est volontairement exclu de l'image, encodez-le dans `PRICING_JSON_B64` de ce `.env` pour l'utiliser dans le conteneur.

## Variables Render

Variables requises pour les deux modes : `EMAIL_USER`, `EMAIL_PASS`. `DISCORD_WEBHOOK` est un repli facultatif, mais configurez au moins un webhook si vous souhaitez recevoir des notifications. `GEMINI_API_KEY` est facultative.

| Variable | Défaut / usage |
|---|---|
| `IMAP_SERVER` | `imap.gmail.com` |
| `IMAP_PORT` | `993` |
| `EMAIL_USER` | Adresse IMAP, obligatoire |
| `EMAIL_PASS` | Mot de passe d'application Gmail, obligatoire |
| `POLL_SECONDS` | `30` |
| `MARK_AS_SEEN` | `true` |
| `MAX_EMAIL_AGE_HOURS` | `6`, ignore les courriels plus anciens |
| `SAVED_SEARCH_FILTER` | Vide = toutes ; noms séparés par des virgules |
| `GEMINI_API_KEY` | Facultative ; secret d'API Gemini |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` |
| `NEGOTIATION_MODE` | `both` (`sell_only`, `buy_only`, `off`) |
| `MAX_BUY_ASK_RATIO` | `1.25` |
| `MAX_MESSAGE_LENGTH` | `450` |
| `PRICING_FILE` | `pricing.json` |
| `PRICING_JSON_B64` | JSON de tarification encodé en base64 ; prioritaire |
| `MAX_AUTO_MESSAGES_PER_HOUR` | `5` |
| `MAX_AUTO_MESSAGES_PER_DAY` | `20` |
| `MAX_CONVERSATION_TURNS` | `4` |
| `MIN_SECONDS_BETWEEN_SENDS` | `90` |
| `BLOCK_COOLDOWN_MINUTES` | `60` |
| `AUTO_SEND` | `false` ; ne passer à `true` qu'après validation humaine des brouillons |
| `DISCORD_WEBHOOK` | Webhook de repli facultatif |
| `DISCORD_WEBHOOK_BUY` | Salon des alertes d'achat |
| `DISCORD_WEBHOOK_SELL` | Salon des messages acheteurs |
| `DISCORD_WEBHOOK_ORDERS` | Salon commandes/ventes |
| `DISCORD_WEBHOOK_LISTINGS` | Salon statut des annonces |
| `DISCORD_WEBHOOK_SYSTEM` | Salon erreurs et coupe-circuit |
| `SHEETS_WEBHOOK_URL` | Webhook Apps Script facultatif, timeout 8 s |
| `STATE_DIR` | `/tmp/lbc`; `/var/data` uniquement avec disque persistant |
| `PORT` | Facultatif ; uniquement pour un Web Service |
| `LBC_STORAGE_STATE_B64` | Session Playwright encodée ; uniquement `bot.py` |
| `WEBPC_URL` | `https://webpc-ezic.onrender.com/`; vide pour désactiver |
| `WEBPC_API_TOKEN` | Facultatif ; active `/api/internal/inventory` avec Bearer |
| `WEBPC_CACHE_SECONDS` | `600` secondes |
| `WEBPC_DEFAULT_MAX_DISCOUNT_PCT` | `10` % ; plancher calculé si l'API n'en fournit pas |
| `WEBPC_DEFAULT_LOCATION` | `Lamballe` |

`MAX_AUTO_MESSAGES_PER_HOUR`, `MAX_AUTO_MESSAGES_PER_DAY`, `MAX_CONVERSATION_TURNS`, `MIN_SECONDS_BETWEEN_SENDS`, les planchers/plafonds prix et les filtres de contenu sont des garde-fous côté Python. Un message LLM invalide, trop long, contenant des coordonnées, un lien, un mot interdit ou un prix hors limites est escaladé et jamais envoyé.

## Contrôle avant activation

1. Déployez d'abord avec `AUTO_SEND=false` et contrôlez les classifications, brouillons, montants et événements Discord.
2. Complétez des données précises dans `pricing.json` ; ajoutez les entrées de recherche et d'inventaire avant d'envisager l'envoi.
3. En mode `bot.py`, vérifiez les constantes `CONTACT_BTN_PATTERN`, `TEXTAREA_SELECTOR`, `SEND_BTN_PATTERN` via F12 sur l'interface actuelle.
4. N'activez `AUTO_SEND=true` que si les brouillons sont corrects et les sélecteurs validés. Un timeout après clic est considéré comme ambigu, l'élément est dédupliqué et aucun renvoi automatique n'est tenté.

Exécutez les tests hors réseau avec :

```bash
python -m py_compile *.py
python -m unittest -v test_common.py test_automation.py
```
