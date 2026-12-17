"""Tokenisation shared by indexing, querying and reranking."""
from __future__ import annotations

import re

STOPWORDS = set(
    """
a an the and or but if then else of to in on at by for with from into onto over under about as is are was were be been being
do does did done doing have has had having it its this that these those there here which who whom whose what when where why how
our we us you your yours they them their i me my he she his her not no nor so than too very can could should would may might
must shall will just also any all each both either neither some such own same other only per via up down out off again further
once more most much many few s t list listed state stated say says said tell give show find please document documents
""".split()
)

TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-'][A-Za-z0-9]+)*")


def tokens(text: str) -> list[str]:
    out = []
    for tok in TOKEN_RE.findall(text.lower()):
        for part in tok.replace("'", "").split("-"):
            if part:
                out.append(part)
    return out


def stem(word: str) -> str:
    """Light suffix stripping, close enough to FTS5's porter for coverage scoring."""
    w = word.lower()
    for suf in ("ational", "ization", "fulness", "ousness", "iveness", "ments", "ment", "ings", "ing", "edly", "ed", "ies", "es", "s", "ly"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            w = w[: -len(suf)]
            if suf == "ies":
                w += "y"
            break
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


def content_terms(text: str) -> list[str]:
    seen = []
    for t in tokens(text):
        if t in STOPWORDS or (len(t) < 2 and not t.isdigit()):
            continue
        s = stem(t)
        if s not in seen:
            seen.append(s)
    return seen


def raw_content_tokens(text: str) -> list[str]:
    seen = []
    for t in tokens(text):
        if t in STOPWORDS or (len(t) < 2 and not t.isdigit()):
            continue
        if t not in seen:
            seen.append(t)
    return seen


def fts_query(terms: list[str]) -> str:
    """OR-query of quoted terms (quoting neutralises FTS syntax in user input)."""
    safe = [t.replace('"', "") for t in terms if t.replace('"', "")]
    return " OR ".join(f'"{t}"' for t in safe)


def normalise_question(q: str) -> str:
    return " ".join(tokens(q))
