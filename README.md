# Relance EHS

Dashboard de relance client basé sur Pennylane (vérité comptable, lecture seule) +
rapprochement bancaire HSBC local pour ne jamais relancer un client déjà payé.

## Architecture
Voir `ARCHITECTURE.md` (modules, interfaces, vagues de parallélisation).
Voir `AGENTS.md` (prompts à coller dans N terminaux Claude Code).

## Backend (FastAPI)
```bash
cd backend
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# Variables : PENNYLANE_TOKEN, DATABASE_PATH, CORS_ORIGINS
# EXCLUDED_CUSTOMER_NAMES : clients (fragments de nom, séparés par des virgules)
#   à sortir du poste client — leurs comptes 411 ne sont pas récupérés (relances,
#   encours, stats) et le fetching est plus rapide. Casse/accents/espaces ignorés.
# PENNYLANE_MAX_RPS (défaut 5) : plafond de requêtes/seconde vers Pennylane.
#   Les comptes 411 sont paginés en parallèle sous ce plafond ; un cache périmé
#   est servi immédiatement pendant que le refresh tourne en arrière-plan
#   (le bouton « Rafraîchir » de l'UI reste, lui, synchrone).
uvicorn api.main:app --reload --port 8000
```

## Frontend (React + Vite)
```bash
cd ui
npm install
echo "VITE_API_BASE=http://localhost:8000" > .env
npm run dev
```

## Déploiement Railway
2 services : `relance-api` (backend, volume monté sur /data pour SQLite) et `relance-front` (ui).
Variables VITE_* : ARG + ENV dans le Dockerfile AVANT `npm run build`.

## Règles non négociables
- Pennylane = lecture seule. Aucun push (pas de lettrage, pas de création).
- L'historique des relances n'est loggé QUE via POST /api/reminders/{cid}/confirm.
- Pas de pandas-ta / ta-lib.
