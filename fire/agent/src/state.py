"""SQLite-backed state for processed messages, reply choices, and quote history.

The processed-message record keeps inbox polling idempotent. Candidate reply
bodies and their attachments stay here until a human selects one for Gmail.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", Path(__file__).resolve().parents[1] / "data"))
DB_PATH = DATA / "state.db"


class ProcessedStore:
    def __init__(self, path: Path | None = None):
        self.path = path or DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(self.path))
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS processed ("
            "  message_id TEXT PRIMARY KEY,"
            "  thread_id TEXT,"
            "  processed_at TEXT DEFAULT (datetime('now')),"
            "  draft_id TEXT,"
            "  status TEXT,"
            "  intent TEXT,"
            "  audience TEXT,"
            "  quote_ref TEXT"
            ")"
        )
        # Migrate older DBs that pre-date the intent/audience/quote_ref columns.
        existing_cols = {row[1] for row in self.con.execute("PRAGMA table_info(processed)").fetchall()}
        for col in ("intent", "audience", "quote_ref"):
            if col not in existing_cols:
                self.con.execute(f"ALTER TABLE processed ADD COLUMN {col} TEXT")
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS counters ("
            "  name TEXT PRIMARY KEY,"
            "  value INTEGER NOT NULL DEFAULT 0"
            ")"
        )
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS metrics ("
            "  ts TEXT DEFAULT (datetime('now')),"
            "  event TEXT NOT NULL,"
            "  detail TEXT"
            ")"
        )
        # Cross-thread customer memory.
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS customers ("
            "  email TEXT PRIMARY KEY,"
            "  name TEXT,"
            "  company TEXT,"
            "  gstin TEXT,"
            "  first_seen TEXT DEFAULT (datetime('now')),"
            "  last_seen TEXT DEFAULT (datetime('now')),"
            "  total_threads INTEGER DEFAULT 0,"
            "  total_quotes INTEGER DEFAULT 0,"
            "  notes TEXT"
            ")"
        )
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS quote_history ("
            "  quote_ref TEXT PRIMARY KEY,"
            "  thrid TEXT,"
            "  customer_email TEXT,"
            "  audience TEXT,"
            "  items_summary TEXT,"
            "  total_inr REAL,"
            "  drafted_at TEXT DEFAULT (datetime('now'))"
            ")"
        )
        self.con.execute(
            "CREATE INDEX IF NOT EXISTS idx_quote_customer ON quote_history(customer_email)"
        )
        # Four candidate replies are held locally until a reviewer chooses one.
        # Only the selected body is then written to Gmail as a real draft.
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS draft_option_batches ("
            "  message_id TEXT PRIMARY KEY,"
            "  thread_id TEXT NOT NULL,"
            "  sender TEXT,"
            "  sender_name TEXT,"
            "  subject TEXT,"
            "  final_status TEXT NOT NULL,"
            "  labels_json TEXT NOT NULL DEFAULT '[]',"
            "  quote_items_summary TEXT,"
            "  selected_option INTEGER,"
            "  selected_draft_id TEXT,"
            "  created_at TEXT DEFAULT (datetime('now')),"
            "  selected_at TEXT"
            ")"
        )
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS draft_options ("
            "  message_id TEXT NOT NULL,"
            "  option_index INTEGER NOT NULL,"
            "  label TEXT NOT NULL,"
            "  body TEXT NOT NULL,"
            "  PRIMARY KEY(message_id, option_index)"
            ")"
        )
        self.con.execute(
            "CREATE TABLE IF NOT EXISTS draft_option_attachments ("
            "  message_id TEXT NOT NULL,"
            "  attachment_index INTEGER NOT NULL,"
            "  filename TEXT NOT NULL,"
            "  mime_type TEXT NOT NULL,"
            "  content BLOB NOT NULL,"
            "  PRIMARY KEY(message_id, attachment_index)"
            ")"
        )
        self.con.commit()

    def is_processed(self, message_id: str) -> bool:
        cur = self.con.execute(
            "SELECT 1 FROM processed WHERE message_id = ?", (message_id,)
        )
        return cur.fetchone() is not None

    def mark_processed(
        self,
        *,
        message_id: str,
        thread_id: str,
        draft_id: str | None,
        status: str,
        intent: str | None = None,
        audience: str | None = None,
        quote_ref: str | None = None,
    ) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO processed("
            "  message_id, thread_id, draft_id, status, intent, audience, quote_ref"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (message_id, thread_id, draft_id, status, intent, audience, quote_ref),
        )
        self.con.commit()

    def queue_draft_options(
        self,
        *,
        message_id: str,
        thread_id: str,
        sender: str,
        sender_name: str,
        subject: str,
        options: list[dict],
        attachments: list[tuple[str, bytes, str]] | None,
        status: str,
        final_status: str,
        final_labels: list[str],
        intent: str | None = None,
        audience: str | None = None,
        quote_ref: str | None = None,
        quote_items_summary: str = "",
    ) -> None:
        """Atomically mark a message handled and persist its reply choices."""
        clean_options = []
        for i, option in enumerate(options):
            body = str(option.get("body") or "").strip()
            if not body:
                continue
            clean_options.append((i, str(option.get("label") or f"Option {i + 1}"), body))
        if not clean_options:
            raise ValueError("at least one non-empty draft option is required")

        with self.con:
            self.con.execute(
                "INSERT OR REPLACE INTO processed("
                "  message_id, thread_id, draft_id, status, intent, audience, quote_ref"
                ") VALUES (?, ?, NULL, ?, ?, ?, ?)",
                (message_id, thread_id, status, intent, audience, quote_ref),
            )
            self.con.execute("DELETE FROM draft_options WHERE message_id = ?", (message_id,))
            self.con.execute(
                "DELETE FROM draft_option_attachments WHERE message_id = ?", (message_id,)
            )
            self.con.execute(
                "INSERT OR REPLACE INTO draft_option_batches("
                "  message_id, thread_id, sender, sender_name, subject, final_status,"
                "  labels_json, quote_items_summary, selected_option, selected_draft_id,"
                "  selected_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
                (
                    message_id, thread_id, sender, sender_name, subject, final_status,
                    json.dumps(final_labels), quote_items_summary,
                ),
            )
            self.con.executemany(
                "INSERT INTO draft_options(message_id, option_index, label, body) "
                "VALUES (?, ?, ?, ?)",
                [(message_id, i, label, body) for i, label, body in clean_options],
            )
            self.con.executemany(
                "INSERT INTO draft_option_attachments("
                "  message_id, attachment_index, filename, mime_type, content"
                ") VALUES (?, ?, ?, ?, ?)",
                [
                    (message_id, i, filename, mime_type, sqlite3.Binary(content))
                    for i, (filename, content, mime_type) in enumerate(attachments or [])
                ],
            )

    def pending_draft_options(self, *, limit: int = 40) -> list[dict]:
        """Return unselected message batches with their four reply bodies."""
        rows = self.con.execute(
            "SELECT b.message_id, b.thread_id, b.sender, b.sender_name, b.subject,"
            "       b.created_at, p.intent, p.audience, p.quote_ref, p.status "
            "FROM draft_option_batches b "
            "JOIN processed p ON p.message_id = b.message_id "
            "WHERE b.selected_draft_id IS NULL "
            "ORDER BY b.created_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        keys = [
            "message_id", "thread_id", "sender", "sender_name", "subject",
            "created_at", "intent", "audience", "quote_ref", "status",
        ]
        out = []
        for row in rows:
            batch = dict(zip(keys, row))
            opts = self.con.execute(
                "SELECT option_index, label, body FROM draft_options "
                "WHERE message_id = ? ORDER BY option_index",
                (batch["message_id"],),
            ).fetchall()
            batch["options"] = [
                {"index": i, "label": label, "body": body}
                for i, label, body in opts
            ]
            batch["attachments"] = [r[0] for r in self.con.execute(
                "SELECT filename FROM draft_option_attachments "
                "WHERE message_id = ? ORDER BY attachment_index",
                (batch["message_id"],),
            ).fetchall()]
            out.append(batch)
        return out

    def draft_option_for_selection(self, message_id: str, option_index: int) -> dict | None:
        """Load one choice plus batch metadata and attachment bytes."""
        row = self.con.execute(
            "SELECT b.thread_id, b.sender, b.subject, b.final_status, b.labels_json,"
            "       b.quote_items_summary, b.selected_option, b.selected_draft_id,"
            "       p.intent, p.audience, p.quote_ref, o.label, o.body "
            "FROM draft_option_batches b "
            "JOIN processed p ON p.message_id = b.message_id "
            "JOIN draft_options o ON o.message_id = b.message_id "
            "WHERE b.message_id = ? AND o.option_index = ?",
            (message_id, int(option_index)),
        ).fetchone()
        if not row:
            return None
        keys = [
            "thread_id", "sender", "subject", "final_status", "labels_json",
            "quote_items_summary", "selected_option", "selected_draft_id",
            "intent", "audience", "quote_ref", "option_label", "body",
        ]
        result = dict(zip(keys, row))
        try:
            result["final_labels"] = json.loads(result.pop("labels_json") or "[]")
        except json.JSONDecodeError:
            result["final_labels"] = []
            result.pop("labels_json", None)
        result["attachments"] = [
            (filename, bytes(content), mime_type)
            for filename, mime_type, content in self.con.execute(
                "SELECT filename, mime_type, content FROM draft_option_attachments "
                "WHERE message_id = ? ORDER BY attachment_index",
                (message_id,),
            ).fetchall()
        ]
        return result

    def mark_draft_option_selected(
        self,
        *,
        message_id: str,
        option_index: int,
        draft_id: str,
        final_status: str,
    ) -> None:
        with self.con:
            self.con.execute(
                "UPDATE draft_option_batches SET selected_option = ?,"
                " selected_draft_id = ?, selected_at = datetime('now') "
                "WHERE message_id = ?",
                (int(option_index), draft_id, message_id),
            )
            self.con.execute(
                "UPDATE processed SET draft_id = ?, status = ?,"
                " processed_at = datetime('now') WHERE message_id = ?",
                (draft_id, final_status, message_id),
            )

    def next_quote_seq(self) -> int:
        """Atomically reserve the next sequential quote number."""
        with self.con:
            self.con.execute(
                "INSERT OR IGNORE INTO counters(name, value) VALUES ('quote_seq', 0)"
            )
            self.con.execute(
                "UPDATE counters SET value = value + 1 WHERE name = 'quote_seq'"
            )
            cur = self.con.execute("SELECT value FROM counters WHERE name = 'quote_seq'")
            return cur.fetchone()[0]

    def log_event(self, event: str, detail: str | None = None) -> None:
        self.con.execute("INSERT INTO metrics(event, detail) VALUES (?, ?)", (event, detail))
        self.con.commit()

    def lookup_customer(self, email: str) -> dict | None:
        if not email:
            return None
        cur = self.con.execute(
            "SELECT email, name, company, gstin, first_seen, last_seen, "
            "       total_threads, total_quotes, notes FROM customers WHERE email = ?",
            (email.lower(),),
        )
        row = cur.fetchone()
        if not row:
            return None
        keys = ["email", "name", "company", "gstin", "first_seen", "last_seen",
                "total_threads", "total_quotes", "notes"]
        return dict(zip(keys, row))

    def recent_quotes_for(self, email: str, *, limit: int = 5) -> list[dict]:
        cur = self.con.execute(
            "SELECT quote_ref, thrid, audience, items_summary, total_inr, drafted_at "
            "FROM quote_history WHERE customer_email = ? "
            "ORDER BY drafted_at DESC LIMIT ?",
            (email.lower(), limit),
        )
        keys = ["quote_ref", "thrid", "audience", "items_summary", "total_inr", "drafted_at"]
        return [dict(zip(keys, r)) for r in cur.fetchall()]

    def upsert_customer(
        self,
        *,
        email: str,
        name: str | None = None,
        company: str | None = None,
        gstin: str | None = None,
    ) -> None:
        if not email:
            return
        email = email.lower()
        # Insert if missing.
        self.con.execute(
            "INSERT OR IGNORE INTO customers(email, name, company, gstin) VALUES (?, ?, ?, ?)",
            (email, name, company, gstin),
        )
        # Always bump last_seen and increment thread count. Update name/etc.
        # only if we have a non-null value (don't blank existing data).
        self.con.execute(
            "UPDATE customers SET "
            "  last_seen = datetime('now'),"
            "  total_threads = total_threads + 1,"
            "  name = COALESCE(?, name),"
            "  company = COALESCE(?, company),"
            "  gstin = COALESCE(?, gstin) "
            "WHERE email = ?",
            (name, company, gstin, email),
        )
        self.con.commit()

    def record_quote(
        self,
        *,
        quote_ref: str,
        thrid: str,
        customer_email: str,
        audience: str | None,
        items_summary: str,
        total_inr: float | None,
    ) -> None:
        if not quote_ref:
            return
        self.con.execute(
            "INSERT OR REPLACE INTO quote_history("
            "  quote_ref, thrid, customer_email, audience, items_summary, total_inr"
            ") VALUES (?, ?, ?, ?, ?, ?)",
            (quote_ref, thrid, (customer_email or "").lower(), audience, items_summary, total_inr),
        )
        self.con.execute(
            "UPDATE customers SET total_quotes = total_quotes + 1 WHERE email = ?",
            ((customer_email or "").lower(),),
        )
        self.con.commit()

    def daily_counts(self) -> dict[str, dict[str, int]]:
        """Return {date: {status: count}} from the processed table for the last 14 days."""
        cur = self.con.execute(
            "SELECT date(processed_at) AS d, status, COUNT(*) "
            "FROM processed "
            "WHERE date(processed_at) >= date('now', '-14 days') "
            "GROUP BY d, status ORDER BY d DESC"
        )
        out: dict[str, dict[str, int]] = {}
        for d, s, c in cur.fetchall():
            out.setdefault(d, {})[s] = c
        return out

    def close(self) -> None:
        self.con.close()
