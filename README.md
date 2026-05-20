# sub_tracker

Scanne une boîte Gmail (12 derniers mois) pour les factures/reçus, détecte les
charges récurrentes (même sender + même montant sur 2+ mois distincts), repère
les cartes qui expirent, et poste un résumé sur un webhook Discord.

## Setup (une seule fois)

### 1. Credentials Gmail API

1. Aller sur <https://console.cloud.google.com/>, créer un project (ou en
   réutiliser un).
2. Activer la **Gmail API** : APIs & Services → Library → "Gmail API" → Enable.
3. Configurer le OAuth consent screen :
   - User type **External**, mettre le nom de l'app + ton email.
   - Ajouter le scope `.../auth/gmail.readonly`.
   - Ajouter ton adresse Gmail comme **Test user**.
4. Créer les credentials : Credentials → Create credentials → **OAuth client ID**
   → type **Desktop app**.
5. Télécharger le JSON, le renommer `credentials.json`, le placer à côté de
   `sub_tracker.py`.

### 2. Le fichier `.env`

```bash
cp .env.example .env
```

Puis éditer `.env` :

```ini
DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
GOOGLE_CREDENTIALS_FILE=credentials.json
```

Les paths relatifs partent du dossier du script. `.env` et `credentials.json`
contiennent des secrets — à ne pas commit.

### 3. Dépendances

Géré avec [uv](https://docs.astral.sh/uv/). Ça se sync tout seul au prochain
`uv run`, ou explicitement avec `uv sync`.

## Lancer le script

Deux modes. Les deux font le **même scan Gmail de 12 mois** (le récurrent ne se
détecte que sur l'historique) — ils diffèrent juste sur ce qu'ils rapportent.

```bash
uv run sub_tracker.py scan            # rapport complet : tous les abonnements
uv run sub_tracker.py upcoming        # rappel : seulement les paiements qui s'en viennent
uv run sub_tracker.py upcoming --days 31
uv run sub_tracker.py                 # sans sous-commande → comme `scan`
```

- **`scan`** — l'audit long terme. Liste tous les abonnements actifs + les
  warnings de carte. À rouler de temps en temps.
- **`upcoming`** — le rappel. Liste seulement les abonnements dont le prochain
  paiement tombe dans `--days` (défaut 16, calibré pour un run 2x/mois ;
  `--days 31` pour un run 1x/mois).

Le premier run ouvre une fenêtre browser pour le OAuth Gmail et sauvegarde
`token.json`. Les runs suivants sont non-interactifs.

## Automatiser

Le OAuth se fait une fois à la main (pour avoir `token.json`), après ça les runs
schedulés sont non-interactifs. Manquer un run ne perd rien — chaque run
rescanne les 12 mois au complet, donc le prochain rattrape tout.

Cadence typique : `scan` 1x/semaine ou 1x/mois, `upcoming` 2x/mois (genre le 1er
et le 15, ce que la window de 16 jours couvre).

### Windows (recommandé)

Le `cron` dans WSL roule seulement quand WSL est up. Le Task Scheduler de
Windows roule au niveau OS, peut lancer WSL lui-même, et peut rattraper un run
manqué pendant que la machine dormait.

1. `run.sh` (déjà dans le repo), à côté de `sub_tracker.py` :

   ```bash
   #!/bin/bash
   cd "$(dirname "$0")" && uv run sub_tracker.py "$@"
   ```

2. **Task Scheduler → Create Task** (une task par mode) :
   - **Trigger** : weekly pour `scan`, 2x/mois pour `upcoming`.
   - **Action** : program `wsl.exe`, arguments :
     - scan : `-e bash -lc "/mnt/c/Users/trott/sub_tracker/run.sh scan"`
     - upcoming : `-e bash -lc "/mnt/c/Users/trott/sub_tracker/run.sh upcoming"`
   - **Settings** : l'option **"Run task as soon as possible after a scheduled
     start is missed"** rattrape un run manqué.

### Linux / machine toujours allumée — cron

```cron
0 9 * * 1     cd /path/to/sub_tracker && uv run sub_tracker.py scan
0 9 1,15 * *  cd /path/to/sub_tracker && uv run sub_tracker.py upcoming
```

### Si l'ordi est souvent éteint

Mieux vaut sortir ça de la machine — un petit host toujours allumé (Raspberry
Pi, VPS) ou un workflow GitHub Actions avec un `schedule:`. Pour GitHub Actions,
le contenu de `credentials.json` et `token.json` va dans des repository secrets
chiffrés, écrits sur disque au début du workflow.

## Plusieurs comptes Gmail

Le même `credentials.json` marche pour tous les comptes — il identifie l'*app*,
pas une mailbox. Pas besoin de nouveaux credentials. Pour chaque compte de plus :

1. Ajouter son adresse comme **Test user** sur le OAuth consent screen.
2. Pointer `GOOGLE_TOKEN_FILE` sur un nouveau fichier et rouler, connecté avec
   ce compte-là :

   ```bash
   GOOGLE_TOKEN_FILE=token-other.json uv run sub_tracker.py
   ```

Chaque compte garde son propre token file. Le script est à rouler une fois par
compte.

## Comment ça marche

- Cherche les messages qui matchent des mots-clés invoice/receipt/subscription
  de moins de 12 mois, en excluant la catégorie Promotions de Gmail (les blasts
  marketing dont les prix de template se faisaient lire comme du récurrent).
- Extrait un montant de chacun (symboles/codes de dollar ; formats de nombre
  anglais et français-canadien).
- Groupe par `(domain du sender, montant exact)`, puis split chaque groupe par
  **jour de facturation** — les charges sur un jour constant = un abonnement ;
  une charge one-off un autre jour est mise de côté.
- Tout ce qui apparaît sur **2+ mois distincts** est flaggé comme abonnement.
- Les emails **sans montant** mais avec du langage membership / plan /
  auto-renewal (anglais ou français — genre Audible et les emails de "credit" de
  Claude) sont flaggés comme **memberships**. Tuné pour le recall, donc un faux
  positif occasionnel est normal — à supprimer via `MEMBERSHIP_SKIP`.
- Un abonnement compte comme **actif** seulement si sa dernière charge est dans
  `ACTIVE_DAYS` (défaut 60).
- Le **prochain paiement** est estimé : dernière date vue + 1 mois, roulé vers
  la prochaine date future.
- Un scan séparé (`CARD_QUERY`) repère les **cartes qui expirent** et les
  rapporte dans son propre embed Discord.

## Tuning

- `GMAIL_QUERY` / `CARD_QUERY` se modifient pour élargir/rétrécir chaque recherche.
- `SKIP_DOMAINS` accueille les senders connus à ignorer.
- `MEMBERSHIP_SKIP` accueille les domains à drop pour les faux positifs de membership.
- Le seuil de 2 mois est dans `detect_subscriptions` ; la fenêtre active est
  `ACTIVE_DAYS`, et `DAY_TOLERANCE` est la marge sur le jour de facturation.
