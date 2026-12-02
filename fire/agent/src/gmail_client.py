"""Thin Gmail API wrapper used by the watcher.

Operations needed:
  - load saved credentials and refresh if expired
  - list unread messages in INBOX
  - fetch one message (headers + best text body) by id
  - create a draft reply on the original thread (does NOT send)
  - add / remove labels (creates labels on first use)

The watcher uses these primitives. We never call messages.send() — sending is
the human's job in Gmail UI.
"""
from __future__ import annotations

import base64
import http.client
import os
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html import unescape
from pathlib import Path

from dotenv import load_dotenv
from google.auth.exceptions import RefreshError
from google.auth.exceptions import TransportError as GoogleAuthTransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2.error import ServerNotFoundError

load_dotenv()

CRED_PATH = Path(os.environ.get("GMAIL_CREDENTIALS_PATH", "./secrets/credentials.json"))
TOKEN_PATH = Path(os.environ.get("GMAIL_TOKEN_PATH", "./secrets/token.json"))

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]


# Connectivity failures. socket.gaierror and requests' ConnectionError are both
# OSError subclasses, but google-auth and httplib2 wrap theirs in hierarchies
# that do NOT inherit from OSError -- naming them explicitly is the difference
# between a dropped link being retried here and it escaping every retry path
# below as an unhandled traceback.
_NETWORK_ERRORS = (
    ConnectionError,
    TimeoutError,
    socket.gaierror,
    ssl.SSLError,
    http.client.HTTPException,
    GoogleAuthTransportError,
    ServerNotFoundError,
)

# What we retry: the above plus bare OSError, which mid-request is always a
# socket problem. Kept out of _NETWORK_ERRORS so is_network_error() can't
# mistake e.g. a missing file for the internet being down.
_RETRYABLE = _NETWORK_ERRORS + (OSError,)

# A failed certificate check is NOT a transient outage. It subclasses ssl.SSLError
# so it would otherwise be caught by _NETWORK_ERRORS above and retried forever --
# but no amount of retrying fixes a broken chain of trust. It means something is
# intercepting HTTPS (a debugging proxy, a VPN, or AV TLS inspection), which the
# operator has to resolve, so it gets its own classification and a loud message.
_TLS_TRUST_ERRORS = (ssl.SSLCertVerificationError,)


def _chain(exc: BaseException):
    """Walk exc and everything it was raised from, cycle-safe."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        cur = cur.__cause__ or cur.__context__


def is_tls_trust_error(exc: BaseException) -> bool:
    """True if the failure was a certificate that could not be verified."""
    return any(isinstance(e, _TLS_TRUST_ERRORS) for e in _chain(exc))


def is_auth_error(exc: BaseException) -> bool:
    """True if Google rejected the saved token (expired, revoked, scope change).

    google-auth raises TransportError for connectivity and RefreshError for a
    refusal at the OAuth layer, so this never overlaps with is_network_error().
    Retrying cannot help -- the token has to be re-issued by a human.
    """
    return any(isinstance(e, RefreshError) for e in _chain(exc))


def is_network_error(exc: BaseException) -> bool:
    """True if exc, or anything it was raised from, is a connectivity failure."""
    if is_tls_trust_error(exc):
        return False
    return any(isinstance(e, _NETWORK_ERRORS) for e in _chain(exc))


def net_reason(exc: BaseException) -> str:
    """The innermost cause of a failure chain, as one short line."""
    innermost = exc
    for innermost in _chain(exc):
        pass
    # OSError subclasses built from a single string render str() as a tuple
    # repr, so prefer the bare argument when there is exactly one.
    args = getattr(innermost, "args", ())
    detail = args[0] if len(args) == 1 and isinstance(args[0], str) else str(innermost)
    text = " ".join(str(detail).split())
    return f"{type(innermost).__name__}: {text}"[:160]


def _log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}")


def _retry_network(fn, *, what: str, attempts: int = 5):
    """Run fn(), retrying transient connectivity failures with backoff."""
    delay = 1.0
    last_err = ""
    for attempt in range(attempts):
        try:
            result = fn()
            if attempt:
                _log(f"gmail {what}: recovered on attempt {attempt + 1} (was: {last_err})")
            return result
        except _RETRYABLE as exc:
            if attempt == attempts - 1 or is_tls_trust_error(exc):
                raise
            last_err = net_reason(exc)
            time.sleep(delay)
            delay = min(delay * 2, 16.0)


_TAG = re.compile(r"<[^>]+>")
_SCRIPT = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.DOTALL | re.IGNORECASE)


def _html_to_text(html: str) -> str:
    return unescape(_TAG.sub(" ", _SCRIPT.sub(" ", html)))


def _decode(payload_data: str) -> bytes:
    return base64.urlsafe_b64decode(payload_data + "=" * (-len(payload_data) % 4))


@dataclass
class GmailAttachment:
    filename: str
    mime_type: str
    size: int
    attachment_id: str  # Gmail handle to fetch the actual bytes


@dataclass
class GmailMessage:
    id: str
    thread_id: str
    history_id: str
    sender: str
    sender_name: str
    to: list[str]
    cc: list[str]
    subject: str
    body: str
    references: str
    in_reply_to: str
    label_ids: list[str]
    date: str = ""
    internal_date_ms: int = 0
    attachments: list[GmailAttachment] = None  # type: ignore[assignment]


class GmailClient:
    def __init__(self) -> None:
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                # Retried: a refresh lands on oauth2.googleapis.com, so a brief
                # DNS/link outage here used to abort startup outright.
                _retry_network(lambda: creds.refresh(Request()), what="token refresh")
                TOKEN_PATH.write_text(creds.to_json())
            else:
                raise RuntimeError(
                    f"Gmail token at {TOKEN_PATH} is invalid. Run scripts/gmail_auth.py."
                )
        self.creds = creds
        self.svc = self._build_service()
        self._label_cache: dict[str, str] = {}

    def _build_service(self):
        return build("gmail", "v1", credentials=self.creds, cache_discovery=False)

    def _reset_service(self) -> None:
        self.svc = self._build_service()

    def _execute(self, request, *, what: str = "gmail request"):
        """Execute a Gmail API request with retries for transient network errors.

        Individual attempts are deliberately silent. During a sustained outage
        the caller already reports it once, and four lines per poll here is
        what buried the operator's activity log. One line is emitted only when
        a retry actually rescued the request -- which the caller, seeing only
        success, has no other way to know.
        """
        delay = 1.0
        last_err = ""
        for attempt in range(5):
            req = request() if isinstance(request, Callable) else request
            try:
                result = req.execute()
                if attempt:
                    _log(f"gmail {what}: recovered on attempt {attempt + 1} (was: {last_err})")
                return result
            except HttpError as exc:
                status = getattr(exc.resp, "status", None)
                if status not in {429, 500, 502, 503, 504} or attempt == 4:
                    raise
                last_err = f"HTTP {status}"
            except _RETRYABLE as exc:
                # Burning 15s of backoff on an unverifiable certificate is
                # pointless -- it will fail identically every time.
                if attempt == 4 or is_tls_trust_error(exc):
                    raise
                last_err = net_reason(exc)
                self._reset_service()
            time.sleep(delay)
            delay = min(delay * 2, 16.0)

    # ---------- listing & fetching ----------

    def list_unread(self, *, query: str = "label:inbox is:unread", max_results: int = 25) -> list[str]:
        resp = self._execute(lambda: self.svc.users().messages().list(
            userId="me", q=query, maxResults=max_results
        ), what="message list")
        return [m["id"] for m in resp.get("messages", [])]

    def fetch(self, message_id: str) -> GmailMessage:
        msg = self._execute(lambda: self.svc.users().messages().get(
            userId="me", id=message_id, format="full"
        ), what=f"message fetch {message_id}")
        return self._message_from_api(msg)

    def fetch_thread(self, thread_id: str, *, max_messages: int = 20) -> list[GmailMessage]:
        thread = self._execute(lambda: self.svc.users().threads().get(
            userId="me", id=thread_id, format="full"
        ), what=f"thread fetch {thread_id}")
        messages = [self._message_from_api(m) for m in (thread.get("messages") or [])]
        messages.sort(key=lambda m: (m.internal_date_ms, m.id))
        return messages[-max_messages:]

    def _message_from_api(self, msg: dict) -> GmailMessage:
        headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
        sender_raw = headers.get("from", "")
        sender_name, sender_addr = self._split_addr(sender_raw)
        body = self._extract_body(msg["payload"])
        attachments = self._extract_attachments(msg["payload"])
        internal_date = int(msg.get("internalDate") or 0)
        return GmailMessage(
            id=msg["id"],
            thread_id=msg["threadId"],
            history_id=msg.get("historyId", ""),
            sender=sender_addr,
            sender_name=sender_name,
            to=[a for _, a in self._split_addrs(headers.get("to", ""))],
            cc=[a for _, a in self._split_addrs(headers.get("cc", ""))],
            subject=headers.get("subject", ""),
            body=body,
            references=headers.get("references", ""),
            in_reply_to=headers.get("message-id", ""),  # for reply threading
            label_ids=msg.get("labelIds", []),
            date=headers.get("date", ""),
            internal_date_ms=internal_date,
            attachments=attachments,
        )

    @staticmethod
    def _extract_attachments(payload: dict) -> list["GmailAttachment"]:
        out: list[GmailAttachment] = []

        def walk(part: dict) -> None:
            mime = part.get("mimeType", "")
            disp = ""
            for h in part.get("headers", []) or []:
                if h.get("name", "").lower() == "content-disposition":
                    disp = h.get("value", "")
                    break
            filename = part.get("filename") or ""
            body = part.get("body") or {}
            attach_id = body.get("attachmentId")
            size = body.get("size", 0)
            # Treat as attachment when filename is present AND we have an attachmentId
            # (these are real attachments, not inline parts).
            if filename and attach_id:
                out.append(GmailAttachment(
                    filename=filename,
                    mime_type=mime or "application/octet-stream",
                    size=size,
                    attachment_id=attach_id,
                ))
            for sub in part.get("parts", []) or []:
                walk(sub)

        walk(payload)
        return out

    def fetch_attachment_bytes(self, message_id: str, attachment_id: str) -> bytes:
        """Fetch the actual bytes of one attachment."""
        resp = self._execute(lambda: self.svc.users().messages().attachments().get(
            userId="me", messageId=message_id, id=attachment_id,
        ), what=f"attachment fetch {message_id}")
        return _decode(resp["data"])

    @staticmethod
    def _split_addr(s: str) -> tuple[str, str]:
        from email.utils import parseaddr
        name, addr = parseaddr(s)
        return name, addr

    @staticmethod
    def _split_addrs(s: str) -> list[tuple[str, str]]:
        from email.utils import getaddresses
        return [(n, a) for n, a in getaddresses([s]) if a]

    @staticmethod
    def _extract_body(payload: dict) -> str:
        plain: list[str] = []
        html: list[str] = []

        def walk(part: dict) -> None:
            mime = part.get("mimeType", "")
            data = part.get("body", {}).get("data")
            if mime == "text/plain" and data:
                plain.append(_decode(data).decode("utf-8", errors="replace"))
            elif mime == "text/html" and data:
                html.append(_html_to_text(_decode(data).decode("utf-8", errors="replace")))
            for sub in part.get("parts", []) or []:
                walk(sub)

        walk(payload)
        return "\n".join(plain) if plain else "\n".join(html)

    # ---------- writing drafts & labels ----------

    def create_draft_reply(
        self,
        original: GmailMessage,
        body_text: str,
        *,
        attachments: list[tuple[str, bytes, str]] | None = None,
    ) -> str:
        """Create a Gmail draft on the original thread.

        attachments: list of (filename, bytes, mime_type) tuples.
        """
        msg = EmailMessage()
        msg["To"] = original.sender
        subject = original.subject or ""
        if not subject.lower().startswith("re:"):
            subject = "Re: " + subject
        msg["Subject"] = subject
        if original.in_reply_to:
            msg["In-Reply-To"] = original.in_reply_to
            refs = (original.references + " " if original.references else "") + original.in_reply_to
            msg["References"] = refs.strip()
        msg.set_content(body_text)

        for filename, content, mime in (attachments or []):
            maintype, subtype = (mime.split("/", 1) if "/" in mime else ("application", "octet-stream"))
            msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        draft = self._execute(lambda: self.svc.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw, "threadId": original.thread_id}},
        ), what=f"draft create {original.id}")
        return draft["id"]

    def add_attachments_to_draft(
        self,
        draft_id: str,
        attachments: list[tuple[str, bytes, str]],
    ) -> list[str]:
        """Add missing files to an existing Gmail draft without duplicating it.

        The current raw MIME is used as the source so any edits the reviewer
        made in Gmail are preserved. Gmail's draft update replaces the message
        inside the same draft container; the draft ID remains stable.
        """
        if not attachments:
            return []

        draft = self._execute(lambda: self.svc.users().drafts().get(
            userId="me", id=draft_id, format="raw",
        ), what=f"draft fetch {draft_id}")
        draft_message = draft.get("message") or {}
        raw_data = draft_message.get("raw")
        if not raw_data:
            raise RuntimeError(f"Gmail draft {draft_id} did not contain raw message data")

        msg = BytesParser(policy=policy.default).parsebytes(_decode(raw_data))
        existing_names = {
            str(part.get_filename()).casefold()
            for part in msg.walk()
            if part.get_filename()
        }
        added: list[str] = []
        for filename, content, mime in attachments:
            if filename.casefold() in existing_names:
                continue
            maintype, subtype = (
                mime.split("/", 1) if "/" in mime
                else ("application", "octet-stream")
            )
            msg.add_attachment(
                content, maintype=maintype, subtype=subtype, filename=filename,
            )
            existing_names.add(filename.casefold())
            added.append(filename)

        if not added:
            return []

        message_body = {
            "raw": base64.urlsafe_b64encode(msg.as_bytes()).decode(),
        }
        if draft_message.get("threadId"):
            message_body["threadId"] = draft_message["threadId"]
        self._execute(lambda: self.svc.users().drafts().update(
            userId="me", id=draft_id, body={"message": message_body},
        ), what=f"draft update {draft_id}")
        return added

    def create_draft(self, *, to: str, subject: str, body_text: str) -> str:
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body_text)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        draft = self._execute(lambda: self.svc.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}},
        ), what=f"draft create {subject[:40]}")
        return draft["id"]

    def get_or_create_label(self, name: str) -> str:
        if name in self._label_cache:
            return self._label_cache[name]
        labels = self._execute(lambda: self.svc.users().labels().list(userId="me"), what="label list").get("labels", [])
        for lbl in labels:
            if lbl["name"] == name:
                self._label_cache[name] = lbl["id"]
                return lbl["id"]
        created = self._execute(lambda: self.svc.users().labels().create(
            userId="me",
            body={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        ), what=f"label create {name}")
        self._label_cache[name] = created["id"]
        return created["id"]

    def modify_labels(self, message_id: str, *, add: list[str] | None = None, remove: list[str] | None = None) -> None:
        body: dict = {}
        if add:
            body["addLabelIds"] = [self.get_or_create_label(n) if not n.startswith("Label_") and not n.isupper() else n for n in add]
        if remove:
            body["removeLabelIds"] = [self.get_or_create_label(n) if not n.startswith("Label_") and not n.isupper() else n for n in remove]
        if not body:
            return
        self._execute(
            lambda: self.svc.users().messages().modify(userId="me", id=message_id, body=body),
            what=f"label modify {message_id}",
        )

    def get_profile_email(self) -> str:
        profile = self._execute(lambda: self.svc.users().getProfile(userId="me"), what="gmail profile")
        return profile["emailAddress"]

    def send_message(
        self,
        *,
        to: str,
        subject: str,
        body_text: str,
        from_addr: str | None = None,
        attachments: list[tuple[str, bytes, str]] | None = None,
        mark_unread: bool = False,
    ) -> str:
        sender = from_addr or self.get_profile_email()
        msg = EmailMessage()
        msg["From"] = sender
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body_text)
        for filename, content, mime in (attachments or []):
            maintype, subtype = (mime.split("/", 1) if "/" in mime else ("application", "octet-stream"))
            msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        sent = self._execute(
            lambda: self.svc.users().messages().send(userId="me", body={"raw": raw}),
            what=f"message send {subject[:40]}",
        )
        if mark_unread:
            self._execute(
                lambda: self.svc.users().messages().modify(
                    userId="me",
                    id=sent["id"],
                    body={"addLabelIds": ["UNREAD"]},
                ),
                what=f"mark unread {sent['id']}",
            )
        return sent["id"]
