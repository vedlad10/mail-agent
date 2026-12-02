"""Load the (inquiry, reply) corpus and find similar past threads.

Uses a simple TF/keyword-overlap scorer over inquiry subject+body. For ~10k
training pairs at this size, plain Python is fast enough (sub-second) and avoids
the dependency weight of FAISS/lancedb for what is ultimately a small index.

The agent uses retrieved pairs as in-context few-shot examples — the model sees
"here's how Bharati Fire replied to similar past inquiries" and is asked to draft
a similar reply. This is what teaches the agent the company's tone and the typical
shape of a quotation.
"""
from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/Users/arnav/Downloads/fire/agent/data"))

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set(
    """the and for with from your you our are this that have has but not all any can will would
       inc ltd pvt limited please thank thanks regards hi hello dear sir madam ref reg subject body
       fwd re fyi info date number price kindly request sent per email message""".split()
)


def tokens(s: str) -> list[str]:
    return [t for t in _TOKEN.findall((s or "").lower()) if t not in _STOP and len(t) > 2]


@dataclass
class Pair:
    raw: dict

    @property
    def inquiry_text(self) -> str:
        i = self.raw.get("inquiry", {}) or {}
        return f"{i.get('subject','')}\n{i.get('body','')}"

    @property
    def reply_text(self) -> str:
        return (self.raw.get("reply", {}) or {}).get("body", "")

    @property
    def reply_subject(self) -> str:
        return (self.raw.get("reply", {}) or {}).get("subject", "")

    @property
    def inquiry_subject(self) -> str:
        return (self.raw.get("inquiry", {}) or {}).get("subject", "")

    @property
    def inquiry_from(self) -> str:
        return (self.raw.get("inquiry", {}) or {}).get("from", "")

    @property
    def inquiry_date(self) -> str:
        return (self.raw.get("inquiry", {}) or {}).get("date", "")


class Corpus:
    def __init__(self, pairs: list[Pair]):
        self.pairs = pairs
        self._toks = [tokens(p.inquiry_text) for p in pairs]
        # Document frequency for IDF.
        df: Counter[str] = Counter()
        for t in self._toks:
            for w in set(t):
                df[w] += 1
        self.N = len(self._toks)
        self.idf = {w: math.log(1 + self.N / (1 + c)) for w, c in df.items()}
        self.tf = [Counter(t) for t in self._toks]

    @classmethod
    def load(cls, path: Path | None = None) -> "Corpus":
        path = path or DATA / "inquiry_reply.jsonl"
        if not path.exists():
            return cls([])
        pairs: list[Pair] = []
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        pairs.append(Pair(json.loads(line)))
                    except Exception:
                        continue
        return cls(pairs)

    def search(self, query: str, top_k: int = 5) -> list[Pair]:
        q = tokens(query)
        if not q or not self.pairs:
            return []
        q_counts = Counter(q)
        scored: list[tuple[float, Pair]] = []
        for tf, pair in zip(self.tf, self.pairs):
            score = 0.0
            for w, qc in q_counts.items():
                if w in tf:
                    score += qc * tf[w] * self.idf.get(w, 0)
            if score > 0:
                scored.append((score, pair))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [p for _, p in scored[:top_k]]
