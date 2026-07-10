"""Persistance SQLite : historique relances, matchs de paiement, cache factures.
Aucune logique métier, aucun appel réseau. Stocke et rend.

Tables : reminders_log, payment_matches, invoice_cache, cache_meta.
Les listes de numéros de facture sont sérialisées en JSON ; les montants Decimal
sont stockés en texte pour préserver la précision.
"""
import json
import os
import sqlite3
import threading
from datetime import date, datetime
from decimal import Decimal

import config
from core.models import (Invoice, MatchConfidence, PaymentMatch,
                         ReminderLevel, ReminderLogEntry)

# Clé du cache_meta : horodatage du dernier remplissage du cache factures.
_CACHE_TS_KEY = "invoices_cached_at"

# Gros payeurs fiables masqués par défaut (seed_default_hidden).
# Ids exacts des comptes 411 — surtout PAS les variantes régionales.
#   411LACR  KELIAS-LACROIX CITY ST HERBLAIN
#   411MYS   MYSIGNALISATION-PROZON
#   411GIR   SIGNAUX GIROD
_DEFAULT_HIDDEN: tuple[tuple[int, str], ...] = (
    (1115754418, "KELIAS-LACROIX CITY ST HERBLAIN"),
    (1115754406, "MYSIGNALISATION-PROZON"),
    (1115754420, "SIGNAUX GIROD"),
)


class Storage:
    """Couche de persistance SQLite. Stocke et rend, sans logique métier."""

    def __init__(self, db_path: str | None = None) -> None:
        """db_path explicite, sinon config.DATABASE_PATH (env DATABASE_PATH)."""
        self.db_path = db_path if db_path is not None else config.DATABASE_PATH
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # check_same_thread=False : la même instance peut être partagée entre
        # threads (singleton FastAPI, endpoints sync exécutés dans le threadpool).
        # ATTENTION : un objet sqlite3.Connection n'est PAS sûr en accès
        # concurrent — deux threads qui l'utilisent en même temps corrompent
        # l'état des statements et lèvent des erreurs SQLITE_MISUSE ("bad
        # parameter or other API misuse"). On sérialise donc TOUS les accès à la
        # connexion via ``self._lock`` (réentrant : certaines méthodes publiques
        # en appellent d'autres, ex. seed_default_hidden -> hide_customer).
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()

    def init_schema(self) -> None:
        """Crée les tables si absentes. Idempotent."""
        with self._lock:
            self._init_schema_locked()

    def _init_schema_locked(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reminders_log (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id     INTEGER NOT NULL,
                customer_name   TEXT    NOT NULL,
                level           TEXT    NOT NULL,
                sent_at         TEXT    NOT NULL,
                invoice_numbers TEXT    NOT NULL,
                note            TEXT
            );

            CREATE TABLE IF NOT EXISTS payment_matches (
                id                      INTEGER PRIMARY KEY AUTOINCREMENT,
                bank_ref                TEXT    NOT NULL,
                invoice_id              INTEGER,
                invoice_number          TEXT,
                customer_name           TEXT,
                amount                  TEXT    NOT NULL,
                confidence              TEXT    NOT NULL,
                matched_invoice_numbers TEXT    NOT NULL,
                reason                  TEXT    NOT NULL DEFAULT '',
                created_at              TEXT    NOT NULL,
                paid_at                 TEXT
            );

            CREATE TABLE IF NOT EXISTS invoice_cache (
                id               INTEGER PRIMARY KEY,
                number           TEXT    NOT NULL,
                customer_id      INTEGER NOT NULL,
                customer_name    TEXT    NOT NULL,
                date             TEXT    NOT NULL,
                due_date         TEXT,
                amount           TEXT    NOT NULL,
                currency         TEXT    NOT NULL,
                paid             INTEGER NOT NULL,
                remaining_amount TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cache_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS hidden_customers (
                customer_id   INTEGER PRIMARY KEY,
                customer_name TEXT    NOT NULL,
                hidden_at     TEXT    NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_reminders_customer
                ON reminders_log (customer_id, id);
            """
        )
        # Migration : colonne paid_at (date du paiement) ajoutée après coup pour
        # les bases existantes. SQLite n'a pas de ADD COLUMN IF NOT EXISTS.
        cols = {row["name"]
                for row in self._conn.execute("PRAGMA table_info(payment_matches)")}
        if "paid_at" not in cols:
            self._conn.execute(
                "ALTER TABLE payment_matches ADD COLUMN paid_at TEXT")
        self._conn.commit()

    # --- Historique relances (écrit UNIQUEMENT via log_reminder, sur confirmation) ---
    def log_reminder(self, customer_id: int, customer_name: str,
                     level: ReminderLevel, invoice_numbers: list[str],
                     note: str | None = None) -> ReminderLogEntry:
        """Enregistre une relance envoyée. SEUL point d'écriture de l'historique."""
        sent_at = datetime.now()
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO reminders_log
                   (customer_id, customer_name, level, sent_at, invoice_numbers, note)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (customer_id, customer_name, level.value, sent_at.isoformat(),
                 json.dumps(invoice_numbers), note),
            )
            self._conn.commit()
        return ReminderLogEntry(
            id=cur.lastrowid,
            customer_id=customer_id,
            customer_name=customer_name,
            level=level,
            sent_at=sent_at,
            invoice_numbers=list(invoice_numbers),
            note=note,
        )

    def get_last_reminder(self, customer_id: int) -> ReminderLogEntry | None:
        """Dernière relance loggée pour un client, ou None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reminders_log WHERE customer_id = ? ORDER BY id DESC LIMIT 1",
                (customer_id,),
            ).fetchone()
        return self._row_to_reminder(row) if row is not None else None

    def list_reminders(self, customer_id: int | None = None,
                       limit: int = 100) -> list[ReminderLogEntry]:
        """Historique (plus récent d'abord). Filtré par client si fourni."""
        with self._lock:
            if customer_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM reminders_log ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM reminders_log WHERE customer_id = ? "
                    "ORDER BY id DESC LIMIT ?",
                    (customer_id, limit),
                ).fetchall()
        return [self._row_to_reminder(r) for r in rows]

    # --- Matchs de paiement ---
    def save_matches(self, matches: list[PaymentMatch]) -> None:
        """Ajoute des matchs calculés (n'efface pas l'existant : voir clear_matches)."""
        created_at = datetime.now().isoformat()
        with self._lock:
            self._conn.executemany(
                """INSERT INTO payment_matches
                   (bank_ref, invoice_id, invoice_number, customer_name, amount,
                    confidence, matched_invoice_numbers, reason, created_at, paid_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(m.bank_ref, m.invoice_id, m.invoice_number, m.customer_name,
                  str(m.amount), m.confidence.value,
                  json.dumps(m.matched_invoice_numbers), m.reason, created_at,
                  m.date.isoformat() if m.date is not None else None)
                 for m in matches],
            )
            self._conn.commit()

    def list_matches(self, since: date | None = None) -> list[PaymentMatch]:
        """Matchs enregistrés (plus récent d'abord), optionnellement depuis une date."""
        with self._lock:
            if since is None:
                rows = self._conn.execute(
                    "SELECT * FROM payment_matches ORDER BY id DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM payment_matches WHERE created_at >= ? ORDER BY id DESC",
                    (since.isoformat(),),
                ).fetchall()
        return [self._row_to_match(r) for r in rows]

    def clear_matches(self) -> None:
        """Vide la table des matchs de paiement."""
        with self._lock:
            self._conn.execute("DELETE FROM payment_matches")
            self._conn.commit()

    def clear_matches_before(self, boundary: date) -> int:
        """Supprime les matchs dont le paiement est antérieur ou égal à ``boundary``.

        ``paid_at`` porte la date de l'opération bancaire. Les paiements
        ``paid_at <= boundary`` sont déjà absorbés par le lettrage comptable
        (lignes 411 lettrées, donc hors encours) : on les purge pour ne pas les
        rejouer dans le blocage des relances. Les matchs sans ``paid_at`` (date
        inconnue) sont conservés. Retourne le nombre de lignes supprimées.
        """
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM payment_matches WHERE paid_at IS NOT NULL AND paid_at <= ?",
                (boundary.isoformat(),),
            )
            self._conn.commit()
            return cur.rowcount

    # --- Cache factures ---
    def cache_invoices(self, invoices: list[Invoice]) -> None:
        """Remplace intégralement le cache factures et met à jour l'horodatage."""
        with self._lock:
            self._conn.execute("DELETE FROM invoice_cache")
            self._conn.executemany(
                """INSERT INTO invoice_cache
                   (id, number, customer_id, customer_name, date, due_date, amount,
                    currency, paid, remaining_amount)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [(inv.id, inv.number, inv.customer_id, inv.customer_name,
                  inv.date.isoformat(),
                  inv.due_date.isoformat() if inv.due_date is not None else None,
                  str(inv.amount), inv.currency, 1 if inv.paid else 0,
                  str(inv.remaining_amount))
                 for inv in invoices],
            )
            self._conn.execute(
                "INSERT INTO cache_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_CACHE_TS_KEY, datetime.now().isoformat()),
            )
            self._conn.commit()

    def get_cached_invoices(self) -> list[Invoice]:
        """Factures en cache (liste vide si cache jamais rempli)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM invoice_cache ORDER BY id"
            ).fetchall()
        return [self._row_to_invoice(r) for r in rows]

    def cache_age_seconds(self) -> float | None:
        """Âge du cache factures en secondes, ou None si jamais rempli."""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM cache_meta WHERE key = ?", (_CACHE_TS_KEY,)
            ).fetchone()
        if row is None:
            return None
        cached_at = datetime.fromisoformat(row["value"])
        return (datetime.now() - cached_at).total_seconds()

    # --- Clients masqués (gros payeurs fiables, exclus des relances) ---
    def hide_customer(self, customer_id: int, customer_name: str) -> None:
        """Masque un client (idempotent : ré-appel rafraîchit nom et horodatage)."""
        with self._lock:
            self._conn.execute(
                "INSERT INTO hidden_customers (customer_id, customer_name, hidden_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(customer_id) DO UPDATE SET "
                "customer_name = excluded.customer_name, hidden_at = excluded.hidden_at",
                (customer_id, customer_name, datetime.now().isoformat()),
            )
            self._conn.commit()

    def unhide_customer(self, customer_id: int) -> None:
        """Réaffiche un client (sans effet s'il n'était pas masqué)."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM hidden_customers WHERE customer_id = ?", (customer_id,)
            )
            self._conn.commit()

    def list_hidden_customer_ids(self) -> set[int]:
        """Ensemble des ids de clients masqués (lookup rapide)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT customer_id FROM hidden_customers"
            ).fetchall()
        return {row["customer_id"] for row in rows}

    def list_hidden(self) -> list[dict]:
        """Clients masqués : [{customer_id, customer_name, hidden_at}] (plus récent d'abord)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT customer_id, customer_name, hidden_at FROM hidden_customers "
                "ORDER BY hidden_at DESC, customer_id"
            ).fetchall()
        return [
            {
                "customer_id": row["customer_id"],
                "customer_name": row["customer_name"],
                "hidden_at": row["hidden_at"],
            }
            for row in rows
        ]

    def seed_default_hidden(self) -> None:
        """Masque les 3 gros payeurs fiables par défaut. Idempotent, appelé manuellement.

        Ne masque QUE ces ids précis (pas les variantes régionales Girod
        EST/OUEST/NORD/SUD, ni Lacroix Océan Indien, ni Kelias Mayotte).
        """
        for customer_id, customer_name in _DEFAULT_HIDDEN:
            self.hide_customer(customer_id, customer_name)

    def close(self) -> None:
        """Ferme la connexion SQLite."""
        with self._lock:
            self._conn.close()

    # --- Helpers de désérialisation (privés) ---
    @staticmethod
    def _row_to_reminder(row: sqlite3.Row) -> ReminderLogEntry:
        return ReminderLogEntry(
            id=row["id"],
            customer_id=row["customer_id"],
            customer_name=row["customer_name"],
            level=ReminderLevel(row["level"]),
            sent_at=datetime.fromisoformat(row["sent_at"]),
            invoice_numbers=json.loads(row["invoice_numbers"]),
            note=row["note"],
        )

    @staticmethod
    def _row_to_match(row: sqlite3.Row) -> PaymentMatch:
        paid_at = row["paid_at"]
        return PaymentMatch(
            bank_ref=row["bank_ref"],
            invoice_id=row["invoice_id"],
            invoice_number=row["invoice_number"],
            customer_name=row["customer_name"],
            amount=Decimal(row["amount"]),
            confidence=MatchConfidence(row["confidence"]),
            matched_invoice_numbers=json.loads(row["matched_invoice_numbers"]),
            reason=row["reason"],
            date=date.fromisoformat(paid_at) if paid_at else None,
        )

    @staticmethod
    def _row_to_invoice(row: sqlite3.Row) -> Invoice:
        return Invoice(
            id=row["id"],
            number=row["number"],
            customer_id=row["customer_id"],
            customer_name=row["customer_name"],
            date=date.fromisoformat(row["date"]),
            due_date=date.fromisoformat(row["due_date"]) if row["due_date"] else None,
            amount=Decimal(row["amount"]),
            currency=row["currency"],
            paid=bool(row["paid"]),
            remaining_amount=Decimal(row["remaining_amount"]),
        )
