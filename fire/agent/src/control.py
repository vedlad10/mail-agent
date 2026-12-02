"""Control panel for the drafting agent.

Built for someone who should not have to open a terminal. Three jobs:

  1. Start and stop the watcher, safely.
  2. Show four reply choices for each enquiry, then create exactly the one the
     reviewer selects as a Gmail draft.
  3. Make stopping trivial. If the agent starts producing bad drafts, whoever
     is watching must be able to halt it in one click without calling anyone.

Deliberate constraints:

  * Binds to 127.0.0.1 by default. This panel can start a process that writes
    into a live business inbox, so it is not something to expose on a network
    without putting auth in front of it.
  * The watcher PID is written to a file, so Stop still works after the panel
    itself is restarted. A panel that loses track of its own child process is
    worse than no panel.
  * Nothing here can send email. Selection only creates a Gmail draft; a person
    still opens Gmail and clicks send. That boundary is not configurable here.
"""
from __future__ import annotations

import hmac
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = Path(os.environ.get("DATA_DIR", ROOT / "data"))
STATE_DB = DATA / "state.db"
PIDFILE = DATA / "watcher.pid"
LOGFILE = DATA / "watcher.log"
LABEL_OPTIONS = "BFA/Reply-Options"
LABEL_RETRY = "BFA/Retry"


def _token_path() -> Path:
    raw = os.environ.get("GMAIL_TOKEN_PATH", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (ROOT / p)
    return ROOT / "secrets" / "token.json"


def _cred_path() -> Path:
    raw = os.environ.get("GMAIL_CREDENTIALS_PATH", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (ROOT / p)
    return ROOT / "secrets" / "credentials.json"


def _bootstrap_secrets() -> None:
    """Materialize Gmail OAuth JSON files from env vars or /etc/secrets (e.g., Render)."""
    for env_key, filename, dest in (
        ("GMAIL_CREDENTIALS_JSON", "credentials.json", _cred_path()),
        ("GMAIL_TOKEN_JSON", "token.json", _token_path()),
    ):
        if dest.exists():
            continue
        val = os.environ.get(env_key, "").strip()
        if val:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(val, encoding="utf-8")
            continue
        for fallback in (Path("/etc/secrets") / filename, ROOT / filename):
            if fallback.exists() and fallback != dest:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(fallback.read_text(encoding="utf-8"), encoding="utf-8")
                break


def _gmail_connected() -> bool:
    _bootstrap_secrets()
    return _token_path().exists()


_bootstrap_secrets()

# watch_inbox.py logs Unicode (arrows, em dashes). A console attached to a
# real terminal gets UTF-8 on Windows, but a piped/captured child falls back
# to the system ANSI codepage and crashes on the first such character --
# force UTF-8 for the child regardless of how its output is consumed.
# PYTHONUNBUFFERED: the watcher's stdout is a file, not a tty, so Python would
# block-buffer it in 8 KB chunks and the panel's activity log would lag minutes
# behind what the agent is actually doing.
_CHILD_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}

app = FastAPI(title="Bharati Fire — agent control", docs_url=None, redoc_url=None)
_selection_lock = threading.Lock()

WINDOWS = sys.platform == "win32"
if WINDOWS:
    # os.kill(pid, 0) is not a safe existence check on Windows: signal 0 isn't
    # special-cased there the way POSIX treats it, so it can both misreport
    # and terminate the very process it was only meant to check. Query the
    # process handle directly instead, and use CTRL_BREAK_EVENT / TerminateProcess
    # for stop() -- which requires the child to be its own process group
    # (see start()'s CREATE_NEW_PROCESS_GROUP).
    import ctypes

    _kernel32 = ctypes.windll.kernel32
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001
    _STILL_ACTIVE = 259


# ------------------------------------------------------------------ process

def _read_pid() -> int | None:
    if not PIDFILE.exists():
        return None
    try:
        return int(PIDFILE.read_text().strip())
    except (ValueError, OSError):
        return None


def _alive(pid: int | None) -> bool:
    if not pid:
        return False
    if WINDOWS:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)          # signal 0 = existence check, does not kill
        return True
    except (OSError, ProcessLookupError):
        return False


def watcher_status() -> dict:
    pid = _read_pid()
    running = _alive(pid)
    if not running and PIDFILE.exists():
        PIDFILE.unlink(missing_ok=True)   # clear a stale pidfile
    started = None
    if running and PIDFILE.exists():
        started = datetime.fromtimestamp(PIDFILE.stat().st_mtime,
                                         tz=timezone.utc).isoformat(timespec="seconds")
    return {"running": running, "pid": pid if running else None, "started_at": started}


@app.post("/api/start")
def start(interval: int = 60):
    """Start the watcher. Idempotent -- starting twice is a no-op, not two agents."""
    st = watcher_status()
    if st["running"]:
        return {"ok": True, "already": True, **st}
    if not _gmail_connected():
        raise HTTPException(400, "Gmail is not connected yet. Run scripts/gmail_auth.py once.")

    LOGFILE.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOGFILE, "a", buffering=1, encoding="utf-8")
    log.write(f"\n=== started {datetime.now(timezone.utc).isoformat(timespec='seconds')} "
              f"interval={interval}s ===\n")
    popen_kwargs = dict(cwd=str(ROOT), stdout=log, stderr=subprocess.STDOUT, env=_CHILD_ENV)
    if WINDOWS:
        # Its own process group, so stop() can signal just this child later
        # without affecting the control panel itself.
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True   # survives the panel being restarted
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "watch_inbox.py"),
         "--interval", str(int(interval))],
        **popen_kwargs,
    )
    PIDFILE.write_text(str(proc.pid))
    time.sleep(1.2)                  # let an instant crash surface as "not running"
    return {"ok": True, **watcher_status()}


def _terminate_gently(pid: int) -> None:
    if WINDOWS:
        try:
            os.kill(pid, signal.CTRL_BREAK_EVENT)
        except OSError:
            pass
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (OSError, ProcessLookupError):
        try:
            os.kill(pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass


def _terminate_forcibly(pid: int) -> None:
    if WINDOWS:
        handle = _kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
        if handle:
            try:
                _kernel32.TerminateProcess(handle, 1)
            finally:
                _kernel32.CloseHandle(handle)
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


@app.post("/api/stop")
def stop():
    """Stop the watcher. Terminates gently, then forces it if it will not go."""
    pid = _read_pid()
    if not _alive(pid):
        PIDFILE.unlink(missing_ok=True)
        return {"ok": True, "already_stopped": True}
    _terminate_gently(pid)
    for _ in range(20):
        if not _alive(pid):
            break
        time.sleep(0.25)
    if _alive(pid):
        _terminate_forcibly(pid)
    PIDFILE.unlink(missing_ok=True)
    return {"ok": True, **watcher_status()}


@app.post("/api/check-now")
def check_now():
    """One pass over the inbox, reply choices queued. Runs to completion, then exits."""
    if not _gmail_connected():
        raise HTTPException(400, "Gmail is not connected yet. Run scripts/gmail_auth.py once.")
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "watch_inbox.py"), "--once"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=600, env=_CHILD_ENV)
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr)[-6000:]}


@app.post("/api/dry-run")
def dry_run():
    """Read the inbox and show what WOULD be drafted. Saves nothing, labels nothing."""
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "watch_inbox.py"), "--once", "--dry-run"],
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=600, env=_CHILD_ENV)
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr)[-8000:]}


# -------------------------------------------------------------------- state

def _store():
    sys.path.insert(0, str(HERE))
    from state import ProcessedStore  # noqa: E402
    return ProcessedStore(STATE_DB)


def _desk():
    sys.path.insert(0, str(HERE))
    from desk_store import DeskStore  # noqa: E402
    return DeskStore(STATE_DB)


_TOTAL = re.compile(r"Total \(excl\. freight & packing\)\s*Rs\.?\s*([\d,]+(?:\.\d+)?)")


def _quote_total(attachments: list) -> float | None:
    """The grand total printed on our own quotation PDF, so the desk knows its value."""
    for filename, content, mime in attachments:
        if not str(filename).lower().endswith(".pdf") or "pdf" not in str(mime).lower():
            continue
        try:
            import pdfplumber
            with pdfplumber.open(io.BytesIO(content)) as pdf:
                text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        except Exception:
            continue
        match = _TOTAL.search(text)
        if match:
            return float(match.group(1).replace(",", ""))
    return None


@app.get("/api/status")
def status():
    st = watcher_status()
    st["gmail_connected"] = _gmail_connected()
    st["today"] = {}
    st["totals"] = {"drafted": 0, "needs_review": 0, "skipped": 0}
    st["pending_selection"] = 0
    if STATE_DB.exists():
        s = _store()
        try:
            counts = s.daily_counts()
            today = datetime.now().strftime("%Y-%m-%d")
            st["today"] = counts.get(today, {})
            st["daily"] = counts
            for row in s.con.execute("SELECT status, COUNT(*) FROM processed GROUP BY status"):
                st["totals"][row[0]] = row[1]
                if str(row[0]).startswith("awaiting_selection"):
                    st["pending_selection"] += row[1]
            last = s.con.execute(
                "SELECT MAX(processed_at) FROM processed").fetchone()[0]
            st["last_activity"] = last
        finally:
            s.close()
    return st


@app.get("/api/draft-options")
def draft_options(limit: int = 40):
    """Messages awaiting a reviewer choice, newest first."""
    if not STATE_DB.exists():
        return []
    s = _store()
    try:
        batches = s.pending_draft_options(limit=max(1, min(int(limit), 100)))
        # Also preview catalogue files that selection will backfill for batches
        # queued before the catalogue rule was enabled.
        sys.path.insert(0, str(HERE))
        from collateral import catalogue_names_for  # noqa: E402
        for batch in batches:
            names = list(batch.get("attachments") or [])
            for name in catalogue_names_for(
                audience=batch.get("audience") or "unknown",
                intent=batch.get("intent"),
            ):
                if name not in names:
                    names.append(name)
            batch["attachments"] = names
        return batches
    finally:
        s.close()


@app.post("/api/draft-options/{message_id}/select/{option_index}")
def select_draft_option(message_id: str, option_index: int):
    """Create one Gmail draft from the chosen local reply option.

    Serialized and idempotent so a double-click cannot create two drafts.
    """
    if not _gmail_connected():
        raise HTTPException(400, "Gmail is not connected yet. Run scripts/gmail_auth.py once.")

    with _selection_lock:
        s = _store()
        try:
            choice = s.draft_option_for_selection(message_id, option_index)
            if not choice:
                raise HTTPException(404, "That reply option no longer exists.")
            if choice.get("selected_draft_id"):
                selected = choice.get("selected_option")
                if selected != option_index:
                    raise HTTPException(409, f"Option {int(selected) + 1} was already selected.")
                return {
                    "ok": True,
                    "already": True,
                    "draft_id": choice["selected_draft_id"],
                    "gmail_url": f"https://mail.google.com/mail/u/0/#all/{choice['thread_id']}",
                }

            sys.path.insert(0, str(HERE))
            from collateral import catalogue_for  # noqa: E402
            from gmail_client import GmailClient  # noqa: E402

            try:
                gmail = GmailClient()
                original = gmail.fetch(message_id)
                if original.thread_id != choice["thread_id"]:
                    raise RuntimeError("Gmail returned a different thread for the original message")
                attachments = list(choice["attachments"] or [])
                existing_names = {filename for filename, _, _ in attachments}
                for attachment in catalogue_for(
                    audience=choice.get("audience") or "unknown",
                    intent=choice.get("intent"),
                ):
                    if attachment[0] not in existing_names:
                        attachments.append(attachment)
                        existing_names.add(attachment[0])
                draft_id = gmail.create_draft_reply(
                    original,
                    choice["body"],
                    attachments=attachments or None,
                )
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(502, f"Could not create the Gmail draft: {exc}") from exc

            # Persist immediately after Gmail creation. A later label failure
            # must not make a retry create a duplicate draft.
            s.mark_draft_option_selected(
                message_id=message_id,
                option_index=option_index,
                draft_id=draft_id,
                final_status=choice["final_status"],
            )
            if choice.get("quote_ref"):
                total = _quote_total(choice.get("attachments") or [])
                s.record_quote(
                    quote_ref=choice["quote_ref"],
                    thrid=choice["thread_id"],
                    customer_email=choice.get("sender") or "",
                    audience=choice.get("audience"),
                    items_summary=choice.get("quote_items_summary") or "",
                    total_inr=total,
                )
                # From here the sales desk chases the quote until the customer
                # answers: follow-up drafts on day 3 and day 7 if they do not.
                try:
                    desk = _desk()
                    try:
                        desk.track_quote(
                            quote_ref=choice["quote_ref"], thread_id=choice["thread_id"],
                            message_id=message_id, customer_email=choice.get("sender") or "",
                            customer_name=original.sender_name,
                            subject=choice.get("subject"),
                            items_summary=choice.get("quote_items_summary"), total_inr=total)
                    finally:
                        desk.close()
                except Exception as exc:
                    s.log_event("quote_tracking_warning", f"{message_id}|{exc}")
            s.log_event(
                "draft_option_selected",
                f"{message_id}|option={option_index + 1}|draft={draft_id}",
            )

            warning = None
            try:
                gmail.modify_labels(
                    message_id,
                    add=choice.get("final_labels") or [],
                    remove=[LABEL_OPTIONS, LABEL_RETRY],
                )
            except Exception as exc:
                warning = f"Draft was created, but Gmail labels could not be updated: {exc}"
                s.log_event("draft_label_warning", f"{message_id}|{exc}")

            return {
                "ok": True,
                "draft_id": draft_id,
                "selected_option": option_index,
                "gmail_url": f"https://mail.google.com/mail/u/0/#all/{choice['thread_id']}",
                "warning": warning,
            }
        finally:
            s.close()


@app.get("/api/recent")
def recent(limit: int = 40):
    """Recent drafts, newest first, each with a Gmail link."""
    if not STATE_DB.exists():
        return []
    s = _store()
    try:
        rows = s.con.execute(
            "SELECT message_id, thread_id, draft_id, status, intent, audience,"
            "       quote_ref, processed_at "
            "FROM processed WHERE draft_id IS NOT NULL "
            "ORDER BY processed_at DESC LIMIT ?", (int(limit),)
        ).fetchall()
        cols = ["message_id", "thread_id", "draft_id", "status", "intent",
                "audience", "quote_ref", "processed_at"]
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            # Thread link rather than a draft-compose link: thread URLs are the
            # stable form, and the draft sits in the thread either way.
            d["gmail_url"] = (f"https://mail.google.com/mail/u/0/#all/{d['thread_id']}"
                              if d.get("thread_id") and d.get("draft_id") else None)
            out.append(d)
        return out
    finally:
        s.close()


@app.get("/api/log", response_class=PlainTextResponse)
def log(lines: int = 200):
    if not LOGFILE.exists():
        return "No activity log yet. Start the agent or run a check."
    txt = LOGFILE.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(txt[-int(lines):])


# --------------------------------------------------------------- sales desk

@app.get("/api/sales/summary")
def sales_summary():
    """Quotes to chase, unanswered enquiries, tenders, renewals, payments, style."""
    sys.path.insert(0, str(HERE))
    import sales_desk  # noqa: E402
    desk, store = _desk(), _store()
    try:
        return sales_desk.summary(desk, store)
    finally:
        desk.close()
        store.close()


@app.post("/api/sales/run")
def sales_run(dry: bool = False):
    """The daily sales-desk pass, now. Drafts and labels only; never sends mail."""
    if not _gmail_connected():
        raise HTTPException(400, "Gmail is not connected yet. Run scripts/gmail_auth.py once.")
    args = [sys.executable, str(ROOT / "scripts" / "sales_desk.py"), "run"]
    if dry:
        args.append("--dry-run")
    r = subprocess.run(args, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=900, env=_CHILD_ENV)
    return {"ok": r.returncode == 0, "output": (r.stdout + r.stderr)[-8000:]}


@app.get("/api/customers/card")
def customer_card_api(email: str):
    """Everything known about one sender: history, quotes, service, payments."""
    sys.path.insert(0, str(HERE))
    import customer_card  # noqa: E402
    desk, store = _desk(), _store()
    try:
        info = customer_card.card(email, desk=desk, store=store)
        info["line"] = customer_card.card_line(info)
        return info
    finally:
        desk.close()
        store.close()


class ApprovalDecision(BaseModel):
    decision: str = "draft"


@app.post("/api/approvals/{code}")
def approve_from_whatsapp(code: str, item: ApprovalDecision,
                          x_approval_token: str | None = Header(default=None)):
    """A reviewer's WhatsApp reply, forwarded by the BFA Brain number.

    Requires MAIL_APPROVAL_TOKEN on both sides. The result is the same Gmail
    draft a click in this panel creates; nothing is sent.
    """
    expected = os.environ.get("MAIL_APPROVAL_TOKEN", "")
    if not expected:
        raise HTTPException(503, "WhatsApp approvals are off: MAIL_APPROVAL_TOKEN is not set.")
    if not x_approval_token or not hmac.compare_digest(x_approval_token, expected):
        raise HTTPException(401, "Approval token does not match.")
    sys.path.insert(0, str(HERE))
    import approvals  # noqa: E402
    desk = _desk()
    try:
        return approvals.decide(desk, code.upper(), item.decision.lower(),
                                select=select_draft_option)
    except HTTPException as exc:
        return {"ok": False, "reply": f"Could not create the draft for {code}: {exc.detail}"}
    finally:
        desk.close()


@app.get("/", response_class=HTMLResponse)
def index():
    p = HERE / "static" / "control.html"
    if not p.exists():
        return HTMLResponse("<h1>control.html is missing from src/static/</h1>", 500)
    return HTMLResponse(p.read_text(encoding="utf-8"))
