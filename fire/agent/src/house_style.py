"""Write like the team, not like an AI: house style from real sent mail.

Reviewers' most common complaint about the drafts was "too AI, need to
humanise it". The company has fourteen years of replies its own staff wrote,
so the style is learned from those instead of described in adjectives:

* From history: how replies open and close, how long they run, and phrases the
  team reaches for again and again.
* From every reviewed draft: sentences reviewers delete before sending. A
  sentence deleted twice goes on an "avoid" list.

style_block() turns both into a short section of the drafting prompt.
"""
from __future__ import annotations

import difflib
import json
import os
import re
from collections import Counter
from pathlib import Path

from desk_common import is_customer_address, is_ours, iso, msg_time, new_part, now_utc, parse_iso
from desk_store import DeskStore

_SIGNATURE_CUT = re.compile(
    r"(?im)^\s*(thanks\s*(&|and)\s*regards|thanks\s*&\s*rgds|regards|best regards|warm regards"
    r"|thanking you|yours (?:faithfully|sincerely|truly))\b.*$")
# Where the writing stops: a sign-off, or the legal disclaimer the mail system
# appends. Searched anywhere, because HTML mail often runs them onto one line.
_END_OF_WRITING = re.compile(
    r"thanks\s*(?:&|and)\s*regards|\bthanking you\b|\bbest regards\b|\bwarm regards\b"
    r"|\byours (?:faithfully|sincerely|truly)\b|\bdisclaimer\b|this (?:e-?mail|message)\s*\(?including"
    r"|\bconfidential(?:ity)?\b.{0,40}\b(?:intended|privileged)|if you are not the intended", re.I)
_BOILERPLATE = re.compile(r"confidential|intended recipient|disclaimer|unlawful|privileged"
                          r"|omitted|warranty|attachments? are|virus|delete it", re.I)
# Signature blocks repeat the company address in every mail; that is
# letterhead, not how the team writes.
_LETTERHEAD = re.compile(r"flying|colou?rs|plot|midc|mahape|mulund|marg|road|mumbai|navi|depot"
                         r"|croma|\bttc\b|bharatifire|www|\bcom\b|office|plant|nagar|industrial"
                         r"|\btel\b|\bfax\b|\bmob|\bgst|\bpin\b|\bl b s\b|\bp d u\b"
                         r"|powder coatings|\bopp\b|\bqtn\b|\bbfe\b|\bfe gs\b", re.I)
_GREETING = re.compile(r"^\s*((?:dear|hi|hello|respected)\b[^,\n]{0,40}),?", re.I)
_WORD = re.compile(r"[a-z]+")


def style_path() -> Path:
    override = os.environ.get("MAIL_HOUSE_STYLE")
    if override:
        return Path(override)
    # Like catalog.py: the agent's own data folder, whichever process asks. The
    # control panel does not load .env, so a missing DATA_DIR must not send it
    # looking somewhere else.
    root = Path(__file__).resolve().parents[1]
    data = Path(os.environ.get("DATA_DIR") or root / "data")
    return (data if data.is_absolute() else root / data) / "house_style.json"


def load_style() -> dict:
    try:
        return json.loads(style_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_style(style: dict) -> None:
    path = style_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(style, ensure_ascii=False, indent=1), encoding="utf-8")


def _split_reply(text: str) -> tuple[str | None, str, str | None]:
    """(greeting, body, sign-off line) of one reply."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None, "", None
    greeting = None
    match = _GREETING.match(lines[0])
    if match:
        greeting = re.sub(r"\s+", " ", match.group(1)).strip()
        lines = lines[1:]
    signoff = None
    for index, line in enumerate(lines):
        if _SIGNATURE_CUT.match(line):
            signoff = re.sub(r"[,\s]+$", "", line.split("  ")[0]) + ","
            lines = lines[:index]
            break
    body = "\n".join(lines)
    cut = _END_OF_WRITING.search(body)
    if cut:
        if signoff is None and re.match(r"thanks|thanking|best|warm|yours", cut.group(0), re.I):
            signoff = cut.group(0).strip().capitalize().replace(" and ", " & ") + ","
        body = body[:cut.start()].rstrip()
    return greeting, body, signoff


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip() for p in parts if len(_WORD.findall(p.lower())) >= 4]


def _norm(sentence: str) -> str:
    return " ".join(_WORD.findall(sentence.lower()))


def _general_greeting(greeting: str) -> str:
    """'Dear Mr Rajesh' and 'Dear Sameer' both teach 'Dear <name>'."""
    lower = greeting.lower()
    if re.search(r"sir|madam|team|all|customer", lower):
        return greeting
    return greeting.split()[0] + " <name>"


def learn_from_threads(threads_path: Path, *, max_replies: int = 4000) -> dict:
    """Study first replies the team sent to customer enquiries."""
    greetings, signoffs, phrases = Counter(), Counter(), Counter()
    lengths, examples = [], []
    studied = 0
    with open(threads_path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if studied >= max_replies:
                break
            try:
                messages = json.loads(line)["messages"]
            except (ValueError, KeyError):
                continue
            messages.sort(key=lambda m: m.get("date") or "")
            if not messages or not is_customer_address(messages[0].get("from")):
                continue
            reply = next((m for m in messages[1:] if is_ours(m.get("from"))), None)
            if reply is None or (reply.get("subject") or "").lower().startswith(("fw", "fwd")):
                continue
            greeting, body, signoff = _split_reply(new_part(reply.get("body")))
            words = len(_WORD.findall(body.lower()))
            if not 12 <= words <= 400:
                continue
            studied += 1
            lengths.append(words)
            if greeting:
                greetings[_general_greeting(greeting)] += 1
            if signoff:
                signoffs[signoff] += 1
            seen = set()
            for sentence in _sentences(body):
                tokens = _WORD.findall(sentence.lower())
                for size in (4, 5):
                    for i in range(len(tokens) - size + 1):
                        gram = " ".join(tokens[i:i + size])
                        if gram not in seen:
                            seen.add(gram)
                            phrases[gram] += 1
            if len(examples) < 40 and 40 <= words <= 120 and "quot" in body.lower():
                examples.append(body)
    if not studied:
        return {}
    lengths.sort()
    common = [p for p, n in phrases.most_common(400)
              if n >= max(5, studied * 0.02) and not _BOILERPLATE.search(p)
              and not _LETTERHEAD.search(p)]
    common = _merge_phrases(common[:40])[:10]
    return {
        "replies_studied": studied,
        "median_words": lengths[len(lengths) // 2],
        "greetings": [g for g, _ in greetings.most_common(3)],
        "signoff": (signoffs.most_common(1)[0][0] + "\nBharati Fire Engineers") if signoffs else None,
        "common_phrases": common,
        "examples": examples[:3],
        "avoid": load_style().get("avoid", []),
        "learned_at": iso(now_utc()),
    }


def _merge_phrases(phrases: list[str]) -> list[str]:
    """Join overlapping fragments: 'thanks for the receipt of' + 'the receipt of your enquiry'."""
    merged = list(phrases)
    changed = True
    while changed:
        changed = False
        for a in merged:
            for b in merged:
                if a == b:
                    continue
                aw, bw = a.split(), b.split()
                for k in range(min(len(aw), len(bw)) - 1, 2, -1):
                    if aw[-k:] == bw[:k]:
                        joined = " ".join(aw + bw[k:])
                        merged = [p for p in merged if p not in (a, b)] + [joined]
                        changed = True
                        break
                if changed:
                    break
            if changed:
                break
    unique = list(dict.fromkeys(p for p in merged if not any(p != q and p in q for q in merged)))
    order = {p: i for i, p in enumerate(phrases)}
    return sorted(unique, key=lambda p: min((order[q] for q in order if q in p), default=0))


def compare(draft: str, sent: str) -> tuple[float, list[str], list[str]]:
    """How much of a draft survived, and which sentences were cut or added."""
    draft_sentences = {_norm(s): s for s in _sentences(draft)}
    sent_sentences = {_norm(s): s for s in _sentences(sent)}
    removed = [s for key, s in draft_sentences.items()
               if not difflib.get_close_matches(key, sent_sentences, n=1, cutoff=0.8)]
    added = [s for key, s in sent_sentences.items()
             if not difflib.get_close_matches(key, draft_sentences, n=1, cutoff=0.8)]
    similarity = difflib.SequenceMatcher(None, _norm(draft), _norm(sent)).ratio()
    return round(similarity, 3), removed, added


def collect_edits(gmail, store, desk: DeskStore, *, days: int = 30) -> int:
    """Compare each chosen draft with what was actually sent from its thread."""
    rows = store.con.execute(
        "SELECT b.message_id, b.thread_id, b.selected_at, o.body FROM draft_option_batches b"
        " JOIN draft_options o ON o.message_id=b.message_id AND o.option_index=b.selected_option"
        " WHERE b.selected_draft_id IS NOT NULL AND b.selected_at >= datetime('now', ?)",
        (f"-{int(days)} days",)).fetchall()
    learned = 0
    for message_id, thread_id, selected_at, draft_body in rows:
        if desk.has_edit(message_id):
            continue
        chosen = parse_iso(selected_at)
        thread = gmail.fetch_thread(thread_id, max_messages=50)
        sent = next((m for m in thread if is_ours(m.sender)
                     and (chosen is None or msg_time(m) >= chosen)), None)
        if sent is None:
            continue                        # not sent yet; look again next run
        similarity, removed, added = compare(draft_body, new_part(sent.body))
        desk.record_edit(message_id=message_id, thread_id=thread_id, similarity=similarity,
                         removed=removed, added=added)
        learned += 1
    return learned


def refresh_avoid_list(desk: DeskStore, *, min_count: int = 2) -> list[str]:
    """Sentences reviewers removed at least twice become phrases to avoid."""
    counts, sample = Counter(), {}
    for edit in desk.edits():
        for sentence in set(edit["removed"]):
            key = _norm(sentence)
            counts[key] += 1
            sample.setdefault(key, sentence)
    avoid = [sample[key] for key, n in counts.most_common(15) if n >= min_count]
    style = load_style()
    style["avoid"] = avoid
    save_style(style)
    return avoid


def edit_summary(desk: DeskStore) -> dict:
    edits = desk.edits()
    if not edits:
        return {"reviewed": 0}
    kept = sum(e["similarity"] for e in edits) / len(edits)
    return {"reviewed": len(edits), "average_kept_pct": round(kept * 100),
            "sent_unchanged": sum(e["similarity"] >= 0.97 for e in edits),
            "avoid": load_style().get("avoid", [])}


def style_block(style: dict | None = None) -> str:
    """Prompt section describing how the team really writes."""
    style = load_style() if style is None else style
    if not style.get("replies_studied") and not style.get("avoid"):
        return ""
    lines = [f"House style, learned from {style.get('replies_studied', 0)} replies our own staff "
             "sent. Write the way they write:"]
    if style.get("median_words"):
        lines.append(f"- Typical length: about {style['median_words']} words. Shorter is better "
                     "than longer.")
    if style.get("greetings"):
        lines.append(f"- They open with: {' / '.join(style['greetings'])}")
    if style.get("signoff"):
        lines.append(f"- They close with: {style['signoff'].splitlines()[0]}")
    if style.get("common_phrases"):
        lines.append("- Phrases they often use: " + "; ".join(
            f'"{p}"' for p in style["common_phrases"][:8]))
    if style.get("avoid"):
        lines.append("- Reviewers deleted these from earlier drafts; do not write them or "
                     "anything like them: " + "; ".join(f'"{s}"' for s in style["avoid"][:8]))
    return "\n".join(lines)
