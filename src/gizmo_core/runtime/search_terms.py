"""Search tokenization shared by retrieval and the PostgreSQL input term index.

The index stores exactly the terms retrieval computes, so an indexed candidate
set equals the set of inputs a full scan would score above zero.
"""
import hashlib
import json
import re

STOPWORDS = frozenset({
    "a", "an", "and", "are", "can", "did", "do", "does", "each", "for", "from", "has", "have", "how", "i", "in", "is",
    "it", "me", "of", "on", "the", "their", "this", "to", "we", "what", "when", "where", "which", "who", "will", "with"
})


def terms(value: str) -> set[str]:
    return set(re.findall(r"\w+", value.casefold())) - STOPWORDS


def heading(row) -> str:
    return " ".join([row["title"], row["author"], *row["tags"]])


def input_terms(row, body: str) -> tuple[set[str], set[str]]:
    """(heading terms, body terms): every term an input can match on, split by scoring weight."""
    return terms(heading(row)), terms(body)


def input_fingerprint(row) -> str:
    """Identifies the fields input_terms depends on; a mismatch means the index entry is stale."""
    basis = [row.get("title"), row.get("author"), row.get("tags"), row.get("content_sha256")]
    return hashlib.sha256(json.dumps(basis, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def coverage_digest(fingerprints) -> str:
    """Digest over (source_id, fingerprint) pairs in code-point order, matching the SQL aggregate."""
    joined = ",".join(f"{source_id}:{fingerprints[source_id]}" for source_id in sorted(fingerprints))
    return hashlib.md5(joined.encode()).hexdigest()
