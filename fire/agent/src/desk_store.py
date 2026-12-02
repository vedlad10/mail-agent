"""SQLite tables for the sales desk, in the same state.db as the watcher.

Kept separate from ProcessedStore so the watcher's tables stay exactly as they
were; the desk only adds tables. Every row is something a person can act on:
a quote to chase, an enquiry nobody answered, a tender about to close, a
customer due for a refill, a payment to match.
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from pathlib import Path

from desk_common import iso, now_utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracked_quotes (
  quote_ref TEXT PRIMARY KEY,
  thread_id TEXT NOT NULL,
  message_id TEXT,
  customer_email TEXT,
  customer_name TEXT,
  subject TEXT,
  items_summary TEXT,
  total_inr REAL,
  quoted_at TEXT NOT NULL,           -- draft chosen; replaced by send time once seen
  sent_confirmed INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'open',  -- open | replied | won | lost | cold
  followups INTEGER NOT NULL DEFAULT 0,
  last_followup_at TEXT,
  last_followup_draft TEXT,
  customer_replied_at TEXT,
  outcome_note TEXT,
  source TEXT NOT NULL DEFAULT 'agent', -- agent | sent-mail
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS inquiry_watch (
  message_id TEXT PRIMARY KEY,
  thread_id TEXT NOT NULL,
  sender TEXT,
  sender_name TEXT,
  subject TEXT,
  received_at TEXT NOT NULL,
  answered_at TEXT,
  alerted_at TEXT
);
CREATE TABLE IF NOT EXISTS tenders (
  event_key TEXT PRIMARY KEY,
  source TEXT,
  buyer TEXT,
  title TEXT,
  items TEXT,
  opens_at TEXT,
  closes_at TEXT,
  closing_soon INTEGER NOT NULL DEFAULT 0,
  thread_id TEXT,
  message_id TEXT,
  first_seen TEXT,
  last_seen TEXT,
  reminded TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS service_events (
  customer_key TEXT NOT NULL,
  customer_email TEXT,
  customer_name TEXT,
  kind TEXT NOT NULL,                -- supply | refill | amc
  happened_on TEXT NOT NULL,         -- YYYY-MM-DD
  detail TEXT,
  thread_id TEXT,
  PRIMARY KEY (customer_key, kind, happened_on)
);
CREATE TABLE IF NOT EXISTS renewal_offers (
  customer_key TEXT NOT NULL,
  kind TEXT NOT NULL,
  due_on TEXT NOT NULL,
  draft_id TEXT,
  created_at TEXT,
  PRIMARY KEY (customer_key, kind, due_on)
);
CREATE TABLE IF NOT EXISTS payments (
  message_id TEXT PRIMARY KEY,
  thread_id TEXT,
  received_at TEXT,
  payer TEXT,
  amount_inr REAL,
  reference TEXT,
  invoice_refs TEXT,
  matched_quote_ref TEXT,
  status TEXT,                       -- matched | short | unmatched | unread
  note TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  code TEXT PRIMARY KEY,
  message_id TEXT NOT NULL,
  option_index INTEGER NOT NULL,
  phones TEXT,
  notified_at TEXT,
  decided_at TEXT,
  decision TEXT
);
CREATE TABLE IF NOT EXISTS draft_edits (
  message_id TEXT PRIMARY KEY,
  thread_id TEXT,
  similarity REAL,
  removed_json TEXT,
  added_json TEXT,
  learned_at TEXT
);
CREATE TABLE IF NOT EXISTS customer_history (
  customer_key TEXT PRIMARY KEY,
  stats_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desk_state (
  k TEXT PRIMARY KEY,
  v TEXT
);
"""

# Codes are typed back on a phone keyboard, so no 0/O or 1/I to confuse.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class DeskStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path))
        self.con.row_factory = sqlite3.Row
        self.con.executescript(SCHEMA)
        self.con.commit()

    @classmethod
    def default(cls) -> "DeskStore":
        from state import DB_PATH
        return cls(DB_PATH)

    def close(self) -> None:
        self.con.close()

    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def get_state(self, key: str) -> str | None:
        row = self.con.execute("SELECT v FROM desk_state WHERE k=?", (key,)).fetchone()
        return row["v"] if row else None

    def set_state(self, key: str, value: str) -> None:
        self.con.execute("INSERT OR REPLACE INTO desk_state(k, v) VALUES (?, ?)", (key, value))
        self.con.commit()

    # ------------------------------------------------------------ quotes
    def track_quote(self, *, quote_ref: str, thread_id: str, message_id: str | None,
                    customer_email: str, customer_name: str | None, subject: str | None,
                    items_summary: str | None, total_inr: float | None,
                    quoted_at: str | None = None, sent_confirmed: bool = False,
                    source: str = "agent") -> bool:
        """Start tracking a quote. Returns False if it was already tracked."""
        cur = self.con.execute(
            "INSERT OR IGNORE INTO tracked_quotes(quote_ref, thread_id, message_id, customer_email,"
            " customer_name, subject, items_summary, total_inr, quoted_at, sent_confirmed, source,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (quote_ref, thread_id, message_id, (customer_email or "").lower(), customer_name,
             subject, items_summary, total_inr, quoted_at or iso(now_utc()), int(sent_confirmed),
             source, iso(now_utc())),
        )
        self.con.commit()
        return cur.rowcount > 0

    def quotes(self, *, statuses: tuple[str, ...] | None = None) -> list[dict]:
        if statuses:
            marks = ",".join("?" * len(statuses))
            return self._rows(f"SELECT * FROM tracked_quotes WHERE status IN ({marks})"
                              " ORDER BY quoted_at DESC", statuses)
        return self._rows("SELECT * FROM tracked_quotes ORDER BY quoted_at DESC")

    def quote_for_thread(self, thread_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM tracked_quotes WHERE thread_id=? LIMIT 1", (thread_id,))
        return rows[0] if rows else None

    def update_quote(self, quote_ref: str, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = iso(now_utc())
        sets = ", ".join(f"{name}=?" for name in fields)
        self.con.execute(f"UPDATE tracked_quotes SET {sets} WHERE quote_ref=?",
                         (*fields.values(), quote_ref))
        self.con.commit()

    # --------------------------------------------------------- enquiries
    def watch_inquiry(self, *, message_id: str, thread_id: str, sender: str,
                      sender_name: str | None, subject: str | None, received_at: str) -> bool:
        cur = self.con.execute(
            "INSERT OR IGNORE INTO inquiry_watch(message_id, thread_id, sender, sender_name,"
            " subject, received_at) VALUES (?,?,?,?,?,?)",
            (message_id, thread_id, (sender or "").lower(), sender_name, subject, received_at),
        )
        self.con.commit()
        return cur.rowcount > 0

    def is_watched(self, message_id: str) -> bool:
        return self.con.execute("SELECT 1 FROM inquiry_watch WHERE message_id=?",
                                (message_id,)).fetchone() is not None

    def open_inquiries(self) -> list[dict]:
        return self._rows("SELECT * FROM inquiry_watch WHERE answered_at IS NULL"
                          " ORDER BY received_at")

    def update_inquiry(self, message_id: str, **fields) -> None:
        sets = ", ".join(f"{name}=?" for name in fields)
        self.con.execute(f"UPDATE inquiry_watch SET {sets} WHERE message_id=?",
                         (*fields.values(), message_id))
        self.con.commit()

    def answered_inquiries(self, since: str) -> list[dict]:
        return self._rows("SELECT * FROM inquiry_watch WHERE answered_at IS NOT NULL"
                          " AND received_at >= ?", (since,))

    # ----------------------------------------------------------- tenders
    def upsert_tender(self, tender: dict) -> bool:
        """Insert or refresh a tender. Returns True when it is new."""
        existing = self.con.execute("SELECT * FROM tenders WHERE event_key=?",
                                    (tender["event_key"],)).fetchone()
        now = iso(now_utc())
        if existing is None:
            self.con.execute(
                "INSERT INTO tenders(event_key, source, buyer, title, items, opens_at, closes_at,"
                " closing_soon, thread_id, message_id, first_seen, last_seen)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (tender["event_key"], tender.get("source"), tender.get("buyer"),
                 tender.get("title"), tender.get("items"), tender.get("opens_at"),
                 tender.get("closes_at"), int(bool(tender.get("closing_soon"))),
                 tender.get("thread_id"), tender.get("message_id"), now, now),
            )
            self.con.commit()
            return True
        # A later mail fills gaps (a reminder knows nothing of the items; the
        # invitation does) but never erases what an earlier one stated.
        self.con.execute(
            "UPDATE tenders SET buyer=COALESCE(buyer, ?), title=COALESCE(title, ?),"
            " items=COALESCE(NULLIF(items, ''), ?), opens_at=COALESCE(opens_at, ?),"
            " closes_at=COALESCE(?, closes_at), closing_soon=MAX(closing_soon, ?), last_seen=?"
            " WHERE event_key=?",
            (tender.get("buyer"), tender.get("title"), tender.get("items"),
             tender.get("opens_at"), tender.get("closes_at"),
             int(bool(tender.get("closing_soon"))), now, tender["event_key"]),
        )
        self.con.commit()
        return False

    def tenders(self) -> list[dict]:
        return self._rows("SELECT * FROM tenders ORDER BY closes_at IS NULL, closes_at, last_seen DESC")

    def mark_reminded(self, event_key: str, stage: str) -> None:
        self.con.execute("UPDATE tenders SET reminded = reminded || ? WHERE event_key=?",
                         (f"{stage};", event_key))
        self.con.commit()

    # -------------------------------------------- service history, renewals
    def add_service_event(self, *, customer_key: str, customer_email: str | None,
                          customer_name: str | None, kind: str, happened_on: str,
                          detail: str | None, thread_id: str | None) -> bool:
        cur = self.con.execute(
            "INSERT OR IGNORE INTO service_events(customer_key, customer_email, customer_name,"
            " kind, happened_on, detail, thread_id) VALUES (?,?,?,?,?,?,?)",
            (customer_key, (customer_email or "").lower(), customer_name, kind, happened_on,
             detail, thread_id),
        )
        self.con.commit()
        return cur.rowcount > 0

    def clear_service_events(self) -> None:
        self.con.execute("DELETE FROM service_events")
        self.con.commit()

    def latest_service_events(self) -> list[dict]:
        """The newest event of each kind for each customer."""
        return self._rows(
            "SELECT e.* FROM service_events e JOIN ("
            "  SELECT customer_key, kind, MAX(happened_on) d FROM service_events"
            "  GROUP BY customer_key, kind) m"
            " ON e.customer_key=m.customer_key AND e.kind=m.kind AND e.happened_on=m.d")

    def service_events_for(self, customer_key: str) -> list[dict]:
        return self._rows("SELECT * FROM service_events WHERE customer_key=?"
                          " ORDER BY happened_on DESC", (customer_key,))

    def renewal_offered(self, customer_key: str, kind: str, due_on: str) -> bool:
        return self.con.execute(
            "SELECT 1 FROM renewal_offers WHERE customer_key=? AND kind=? AND due_on=?",
            (customer_key, kind, due_on)).fetchone() is not None

    def record_renewal_offer(self, customer_key: str, kind: str, due_on: str,
                             draft_id: str | None) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO renewal_offers(customer_key, kind, due_on, draft_id, created_at)"
            " VALUES (?,?,?,?,?)", (customer_key, kind, due_on, draft_id, iso(now_utc())))
        self.con.commit()

    def renewal_offers(self) -> list[dict]:
        return self._rows("SELECT * FROM renewal_offers ORDER BY created_at DESC")

    # ---------------------------------------------------------- payments
    def has_payment(self, message_id: str) -> bool:
        return self.con.execute("SELECT 1 FROM payments WHERE message_id=?",
                                (message_id,)).fetchone() is not None

    def record_payment(self, row: dict) -> None:
        cols = ("message_id", "thread_id", "received_at", "payer", "amount_inr", "reference",
                "invoice_refs", "matched_quote_ref", "status", "note")
        self.con.execute(
            f"INSERT OR REPLACE INTO payments({', '.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            tuple(row.get(c) for c in cols))
        self.con.commit()

    def payments(self) -> list[dict]:
        return self._rows("SELECT * FROM payments ORDER BY received_at DESC")

    # --------------------------------------------------------- approvals
    def new_approval(self, *, message_id: str, option_index: int, phones: list[str]) -> str:
        for _ in range(20):
            code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
            try:
                self.con.execute(
                    "INSERT INTO approvals(code, message_id, option_index, phones, notified_at)"
                    " VALUES (?,?,?,?,?)",
                    (code, message_id, option_index, ",".join(phones), iso(now_utc())))
                self.con.commit()
                return code
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("could not allocate an approval code")

    def approval(self, code: str) -> dict | None:
        rows = self._rows("SELECT * FROM approvals WHERE code=?", ((code or "").upper(),))
        return rows[0] if rows else None

    def decide_approval(self, code: str, decision: str) -> None:
        self.con.execute("UPDATE approvals SET decision=?, decided_at=? WHERE code=?",
                         (decision, iso(now_utc()), code.upper()))
        self.con.commit()

    # ------------------------------------------------------ learned edits
    def has_edit(self, message_id: str) -> bool:
        return self.con.execute("SELECT 1 FROM draft_edits WHERE message_id=?",
                                (message_id,)).fetchone() is not None

    def record_edit(self, *, message_id: str, thread_id: str, similarity: float,
                    removed: list[str], added: list[str]) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO draft_edits(message_id, thread_id, similarity, removed_json,"
            " added_json, learned_at) VALUES (?,?,?,?,?,?)",
            (message_id, thread_id, similarity, json.dumps(removed, ensure_ascii=False),
             json.dumps(added, ensure_ascii=False), iso(now_utc())))
        self.con.commit()

    def edits(self) -> list[dict]:
        rows = self._rows("SELECT * FROM draft_edits ORDER BY learned_at DESC")
        for row in rows:
            row["removed"] = json.loads(row.pop("removed_json") or "[]")
            row["added"] = json.loads(row.pop("added_json") or "[]")
        return rows

    # -------------------------------------------------- customer history
    def set_history(self, customer_key: str, stats: dict) -> None:
        self.con.execute("INSERT OR REPLACE INTO customer_history(customer_key, stats_json)"
                         " VALUES (?, ?)", (customer_key, json.dumps(stats, ensure_ascii=False)))

    def history(self, customer_key: str) -> dict | None:
        row = self.con.execute("SELECT stats_json FROM customer_history WHERE customer_key=?",
                               (customer_key,)).fetchone()
        return json.loads(row["stats_json"]) if row else None

    def commit(self) -> None:
        self.con.commit()
