# Veille d'alertes Leboncoin

Deux modes indépendants surveillent les alertes reçues par IMAP :

- **`alert_bot.py` (recommandé)** ne dépend que de la bibliothèque standard Python et envoie sur Discord le sujet, le lien et un message prêt à copier. Il est léger et évite l'automatisation du site ; une IP résidentielle peut mieux correspondre à un usage normal, mais cela ne garantit pas la réception des alertes.
- **`bot.py`** ouvre les annonces avec Playwright/Chromium dans Docker et préremplit le formulaire de contact. C'est plus lourd et une IP de datacenter peut provoquer CAPTCHA ou blocages. Le bot n'essaie jamais de les contourner : les erreurs sont journalisées et signalées sur Discord si le webhook est configuré. `AUTO_SEND=false` par défaut ; passez-le à `true` uniquement si vous acceptez l'envoi automatique et ses conséquences.

## Préparation

1. **Gmail** : activez la validation en deux étapes et créez un mot de passe d'application dans les paramètres de sécurité Google. Utilisez-le comme `EMAIL_PASS`, jamais votre mot de passe principal. Renseignez `EMAIL_USER` et les autres variables dans l'environnement, pas dans le code.
2. **Tester la session Playwright (facultatif, mode `bot.py`)** : localement uniquement, installez les dépendances (`pip install -r requirements.txt`, puis `playwright install chromium`), lancez `python save_session.py`, connectez-vous et acceptez les cookies dans la fenêtre ouverte, puis appuyez sur Entrée dans le terminal. Le fichier `storage_state.json` est sensible et ignoré par Git. Utilisez la commande affichée pour copier son base64 dans le secret `LBC_STORAGE_STATE_B64` de Render ; ne le collez pas dans un dépôt, un ticket ou des logs.
3. **Vérifier le lien des e-mails** : examinez localement le format exact d'une alerte Leboncoin et, si nécessaire, ajustez `AD_URL_REGEX`. Par défaut, le premier groupe capturé correspond à l'ID de l'annonce. Si un lien de redirection est utilisé, les logs `[INFO]` affichent les domaines trouvés pour faciliter l'adaptation ; ne désactivez pas les protections du site.
4. **Vérifier les sélecteurs (mode `bot.py`)** : sur une annonce réelle, ouvrez F12 et vérifiez les noms des boutons et le champ de message. Les constantes du script sont génériques ; adaptez-les si nécessaire. Commencez avec `AUTO_SEND=false` et contrôlez le comportement avant tout envoi.

Exécutez les tests avec `python -m unittest -v test_common.py test_automation.py`. Ils ne se connectent ni à Leboncoin ni à IMAP.

## Déploiement Render

Pour une veille continue, préférez un **Background Worker**. Un **Web Service** est possible si `PORT` est défini (health check `GET /`), mais l'offre gratuite peut mettre le service en veille. Définissez `STATE_DIR=/var/data` uniquement si un Persistent Disk est monté sur `/var/data` ; sinon l'état sous `/tmp/lbc` peut disparaître lors d'un redéploiement.

### Mode recommandé : `alert_bot.py`

- **Runtime** : Python
- **Build Command** : vide (ou `pip --version`)
- **Start Command** : `python alert_bot.py`
- **Type de service** : Background Worker recommandé ; Web Service possible avec `PORT`.

### Mode Playwright : `bot.py`

- **Runtime** : Docker (Render utilise le `Dockerfile` à la racine)
- **Start Command** : géré par `CMD ["python", "bot.py"]` dans le Dockerfile.
- **Type de service** : Background Worker recommandé ; Web Service possible avec `PORT`.

### Variables d'environnement Render

| Variable | Valeur / défaut | Mode et notes |
|---|---|---|
| `IMAP_SERVER` | `imap.gmail.com` | Les deux modes |
| `IMAP_PORT` | `993` | Les deux modes, SSL |
| `EMAIL_USER` | Adresse du compte | Obligatoire dans les deux modes |
| `EMAIL_PASS` | Mot de passe d'application Gmail | Obligatoire dans les deux modes |
| `DISCORD_WEBHOOK` | URL du webhook | Obligatoire pour `alert_bot.py`, facultatif pour `bot.py` |
| `SENDER_FILTER` | `leboncoin` | Les deux modes |
| `SUBJECT_FILTER` | vide | Les deux modes |
| `POLL_SECONDS` | `20` | Les deux modes |
| `MAX_ADS_PER_CYCLE` | `5` en alerte, `3` avec Playwright | Les deux modes ; saisissez explicitement la valeur voulue |
| `MESSAGE_TEXT` | `Bonjour, toujours dispo ?` | Les deux modes |
| `AD_URL_REGEX` | Regex générique dans `.env.example` | Optionnel ; adaptez au lien réellement reçu |
| `MARK_AS_SEEN` | `true` | Les deux modes |
| `STATE_DIR` | `/tmp/lbc` | Les deux modes ; `/var/data` uniquement avec un Persistent Disk |
| `PORT` | Non défini | Facultatif ; nécessaire seulement pour un Web Service |
| `LBC_STORAGE_STATE_B64` | Non défini | `bot.py` uniquement ; base64 du `storage_state.json` local |
| `AUTO_SEND` | `false` | `bot.py` uniquement ; `true` active le clic d'envoi |
| `GEMINI_API_KEY` | Vide | Moteur IA facultatif |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | API Gemini REST |
| `NEGOTIATION_MODE` | `both` | `both`, `sell_only`, `buy_only` ou `off` |
| `PRICING_FILE` | `pricing.json` | Règles locales ignorées par Git |
| `PRICING_JSON_B64` | Vide | Fichier de règles encodé en base64 sur Render |
| `SAVED_SEARCH_FILTER` | Vide | Noms de recherches séparés par des virgules |
| `MAX_EMAIL_AGE_HOURS` | `6` | Âge maximal des e-mails traités |
| `MAX_AUTO_MESSAGES_PER_HOUR` | `5` | Plafond horaire |
| `MAX_AUTO_MESSAGES_PER_DAY` | `20` | Plafond journalier |
| `MAX_CONVERSATION_TURNS` | `4` | Tours maximum par conversation |
| `MIN_SECONDS_BETWEEN_SENDS` | `90` | Délai minimum entre deux envois |
| `BLOCK_COOLDOWN_MINUTES` | `60` | Durée du coupe-circuit |
| `MAX_MESSAGE_LENGTH` | `450` | Longueur maximale des messages |
| `MAX_BUY_ASK_RATIO` | `1.25` | Ratio d'alerte achat |
| `DISCORD_WEBHOOK_BUY` | Vide | Repli sur `DISCORD_WEBHOOK` |
| `DISCORD_WEBHOOK_SELL` | Vide | Repli sur `DISCORD_WEBHOOK` |
| `DISCORD_WEBHOOK_ORDERS` | Vide | Repli sur `DISCORD_WEBHOOK` |
| `DISCORD_WEBHOOK_LISTINGS` | Vide | Repli sur `DISCORD_WEBHOOK` |
| `DISCORD_WEBHOOK_SYSTEM` | Vide | Repli sur `DISCORD_WEBHOOK` |
| `SHEETS_WEBHOOK_URL` | Vide | Journalisation Google Sheets optionnelle |

`EMAIL_USER` et `EMAIL_PASS` sont requis dans les deux modes. N'utilisez jamais le mot de passe Gmail principal. Le webhook Discord peut être renouvelé s'il a été exposé.

Le fichier `pricing.example.json` documente le format attendu. Copiez-le en `pricing.json`, adaptez les inventaires et cibles, puis encodez-le pour Render :

```bash
base64 -w 0 pricing.json
```

Collez le résultat dans `PRICING_JSON_B64`. `pricing.json` reste ignoré par Git et Docker.

Exécution locale du conteneur Playwright :

```bash
docker build -t pchat .
docker run --env-file .env pchat
```

## Fichiers sensibles et modes

`storage_state.json`, les variables d'environnement et `lbc_seen.json` ne doivent pas être publiés. Le fichier de session peut donner accès à votre compte Leboncoin. En mode `bot.py`, l'action Playwright ne confirme pas la livraison du message ; un timeout après clic est traité comme ambigu et n'est pas retenté automatiquement afin d'éviter un doublon.
