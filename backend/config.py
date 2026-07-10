"""Variables d'environnement centralisées. Aucun secret hardcodé."""
import os

PENNYLANE_TOKEN = os.environ.get("PENNYLANE_TOKEN", "")
PENNYLANE_BASE_URL = os.environ.get(
    "PENNYLANE_BASE_URL", "https://app.pennylane.com/api/external/v2")
# Fenêtre temporelle (en jours) pour la récupération des transactions bancaires.
REMINDER_LOOKBACK_DAYS = int(os.environ.get("REMINDER_LOOKBACK_DAYS", "90"))
# Débit maximal vers l'API Pennylane (requêtes/seconde), toutes requêtes
# confondues (pagination parallèle des comptes 411 comprise). Le client espace
# les départs de requêtes de 1/PENNYLANE_MAX_RPS ; les 429 restent gérés par
# retry/backoff. 0 ou négatif = pas de limitation.
PENNYLANE_MAX_RPS = float(os.environ.get("PENNYLANE_MAX_RPS", "5"))
# Encours client : la fenêtre de rapprochement débit/crédit démarre au 1er janvier
# de (année courante − offset). Avec offset = 1, on part du 1er janvier de l'année
# N-1 : cette fenêtre inclut déjà les reports « A-Nouveau » de l'exercice, donc le
# solde d'ouverture, sans avoir à remonter au-delà.
RECEIVABLE_WINDOW_START_YEAR_OFFSET = int(
    os.environ.get("RECEIVABLE_WINDOW_START_YEAR_OFFSET", "1"))
DATABASE_PATH = os.environ.get("DATABASE_PATH", "/data/relance.db")
CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",")

# Clients exclus du poste client (créances). Leurs comptes auxiliaires 411 ne
# sont PAS récupérés depuis Pennylane : ils disparaissent des relances, de
# l'encours et des stats, ET le fetching est plus rapide (moins de comptes à
# paginer). Sert à sortir les bons payeurs à gros volume qui ralentissent tout.
# Liste de fragments de nom séparés par des virgules ; la comparaison ignore la
# casse, les accents et les séparateurs (un fragment matche si on le retrouve
# dans le libellé du compte 411). Surchargeable via la variable d'env homonyme.
EXCLUDED_CUSTOMER_NAMES = [
    name.strip()
    for name in os.environ.get(
        "EXCLUDED_CUSTOMER_NAMES",
        "Kelias,Lacroix city st herblain,MySignalisation Prozon",
    ).split(",")
    if name.strip()
]

# Clients exclus du poste client par NUMÉRO de compte 411 EXACT. Contrairement à
# EXCLUDED_CUSTOMER_NAMES (correspondance par sous-chaîne du libellé, qui écarte
# d'un coup toute une famille au nom proche), la correspondance est ici EXACTE
# sur le numéro : on cible précisément un compte. Ex. « 411GIR » (SIGNAUX GIROD)
# sans écarter « SIGNAUX GIROD EST » (411SIG), « OUEST » (411SGO), etc.
# Liste de numéros séparés par des virgules ; surchargeable via la variable d'env
# homonyme. La comparaison ignore la casse et les espaces.
EXCLUDED_CUSTOMER_ACCOUNT_NUMBERS = [
    number.strip()
    for number in os.environ.get(
        "EXCLUDED_CUSTOMER_ACCOUNT_NUMBERS", "411GIR").split(",")
    if number.strip()
]
