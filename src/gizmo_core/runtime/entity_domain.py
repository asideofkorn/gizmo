"""Entity handles: Core-minted identities for things mentioned in passing (DR-017 build step 1).

Generic by design: an entity has a label, an optional free-text kind hint, aliases and identity keys
("scheme:value", such as email: or phone:). Nothing here knows what a person, place or pet is; that
structure emerges later through promotion. Lookups return every plausible candidate with the reason it
matched and never pick one. Resolution is never required: the user or the client may not know who is
who, so creating a handle always succeeds and a likely match is kept as an open identity question
(possible_same_as) for later reconciliation, never merged silently and never refused.
"""
import hashlib
import json
import re

import file_import

LIMIT = 10
RANK = {"key": 0, "exact": 1, "partial": 2}


def _norm(text):
    return " ".join(re.findall(r"[a-z0-9]+", re.sub(r"'s\b", "", (text or "").casefold())))


def _tokens(text):
    return set(_norm(text).split())


def normalize_key(key):
    if not isinstance(key, str) or ":" not in key:
        raise ValueError("Identity keys look like scheme:value, for example email:name@example.com or phone:+15105550101.")
    scheme, _, value = key.partition(":")
    scheme, value = scheme.strip().casefold(), value.strip()
    if not scheme or not value:
        raise ValueError("Identity keys need a scheme and a value.")
    if scheme == "phone":
        value = re.sub(r"\D", "", value)[-10:]
    else:
        value = value.casefold()
    return f"{scheme}:{value}"


def _query_keys(query):
    text = (query or "").strip()
    keys = []
    if "@" in text and " " not in text:
        keys.append(f"email:{text}")
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 7 and len(digits) >= len(re.sub(r"\s", "", text)) - 4:
        keys.append(f"phone:{digits}")
    if re.fullmatch(r"[a-z][a-z0-9_-]*:\S+", text, re.I) and not keys:
        keys.append(text)
    return [normalize_key(k) for k in keys]


def _kind(row):
    return _norm(row.get("kind")) or None


def weak_across_kinds(reasons, kind, other_kind):
    """A name-overlap-only match between handles of stated, different kinds (a person and the course named
    after them) is not a likely duplicate. Shared keys and exact names still are."""
    return set(reasons) <= {"partial"} and bool(kind) and bool(other_kind) and kind != other_kind


def mint(operation_id):
    return "ent-" + hashlib.sha256(operation_id.encode()).hexdigest()[:16]


def canonical(state, entity_id):
    """The handle an ID now stands for: itself, or the handle it was merged into. None if unknown."""
    rows = state.get("entities") or {}
    seen = set()
    while entity_id in rows and rows[entity_id].get("merged_into") and entity_id not in seen:
        seen.add(entity_id)
        entity_id = rows[entity_id]["merged_into"]
    return entity_id if entity_id in rows else None


def active(state):
    """Current handles. A merge is applied at read time: the surviving handle shows every member's names,
    keys, sources and evidence, so withdrawing one member's source takes its details with it."""
    rows = state.get("entities") or {}
    if not any(row.get("merged_into") or row.get("distinct_from") or row.get("retired") or row.get("removed_names")
               or row.get("removed_keys") or row.get("possible_same_as") for row in rows.values()):
        return dict(rows)
    members = {}
    for entity_id, row in rows.items():
        if row.get("merged_into"):
            root = canonical(state, entity_id)
            if root:
                members.setdefault(root, []).append(entity_id)
    distinct = {frozenset((canonical(state, k), canonical(state, d)))
                for k, row in rows.items() for d in row.get("distinct_from", [])}
    known = {}
    for root, row in rows.items():
        if row.get("merged_into") or row.get("retired"):
            continue
        group = [row, *(rows[m] for m in sorted(members.get(root, [])))]
        merged = dict(row)
        if len(group) > 1:
            names, aliases = {_norm(n) for n in [row["label"], *row.get("aliases", [])]}, list(row.get("aliases", []))
            for member in group[1:]:
                for name in [member["label"], *member.get("aliases", [])]:
                    if _norm(name) not in names:
                        names.add(_norm(name))
                        aliases.append(name)
            evidence = [item for member in group for item in member.get("evidence") or []]
            merged.update(aliases=aliases, keys=sorted({k for member in group for k in member.get("keys", [])}),
                          sources=list(dict.fromkeys(s for member in group for s in member.get("sources", []))),
                          merged_from=sorted(members[root]))
            merged.pop("evidence", None)
            if evidence:
                merged["evidence"] = evidence
        if row.get("removed_names") or row.get("removed_keys"):
            # Names and keys the user corrected away stay hidden, including those a merged handle brought.
            hidden, dropped = set(row.get("removed_names", [])), set(row.get("removed_keys", []))
            merged["aliases"] = [a for a in merged.get("aliases", []) if _norm(a) not in hidden]
            merged["keys"] = [k for k in merged.get("keys", []) if k not in dropped]
        possible, seen = [], set()
        for member in group:
            for item in member.get("possible_same_as", []):
                target = canonical(state, item["entity_id"])
                if (target in (None, root) or target in seen or rows[target].get("retired")
                        or frozenset((root, target)) in distinct
                        or weak_across_kinds(item.get("reasons", []), _kind(row), _kind(rows[target]))):
                    continue
                seen.add(target)
                possible.append({**item, "entity_id": target, "label": rows[target]["label"]})
        merged["possible_same_as"] = possible
        merged["distinct_from"] = sorted({canonical(state, d) for member in group for d in member.get("distinct_from", [])}
                                         - {None, root})
        known[root] = merged
    return known


def group(state, entity_id):
    """Every ID that now stands for this handle."""
    root = canonical(state, entity_id)
    return {k for k in (state.get("entities") or {}) if canonical(state, k) == root} if root else set()


def candidates(state, names=(), keys=(), exclude=(), pool=None, known=None):
    """Every plausible match with its reasons. pool limits the comparison to these IDs (an index lookup)."""
    wanted_keys = {normalize_key(k) for k in keys}
    query_names = [n for n in names if _norm(n)]
    found = []
    known = active(state) if known is None else known
    rows = known.items() if pool is None else ((i, known[i]) for i in pool if i in known)
    for entity_id, row in rows:
        if entity_id in exclude:
            continue
        reasons = set()
        if wanted_keys & set(row.get("keys", [])):
            reasons.add("key")
        for name in query_names:
            q_norm, q_tokens = _norm(name), _tokens(name)
            for other in [row["label"], *row.get("aliases", [])]:
                o_norm, o_tokens = _norm(other), _tokens(other)
                if q_norm == o_norm:
                    reasons.add("exact")
                elif q_tokens and o_tokens and (q_tokens <= o_tokens or o_tokens <= q_tokens):
                    reasons.add("partial")
        if reasons:
            best = min(RANK[r] for r in reasons)
            found.append((best, row["label"], {"entity_id": entity_id, "label": row["label"], "kind": row.get("kind"),
                                               "aliases": row.get("aliases", []), "keys": row.get("keys", []),
                                               "reasons": sorted(reasons, key=RANK.get),
                                               "possible_same_as": row.get("possible_same_as", []),
                                               **({"merged_from": row["merged_from"]} if row.get("merged_from") else {})}))
    return [row for _, _, row in sorted(found, key=lambda item: (item[0], item[1]))][:LIMIT]


def resolve(state, query, kind=None):
    found = candidates(state, names=[query], keys=_query_keys(query))
    if kind:
        found.sort(key=lambda row: row.get("kind") != kind)
    status = "none" if not found else "one" if len(found) == 1 else "several"
    result = {"status": status, "candidates": found}
    if status == "several":
        result["clarify"] = "Several entities match. Ask the user which one, or use identity keys to tell them apart."
    return result


def create(state, operation_id, label, kind, aliases, keys, sources, distinct_from, revision):
    if not isinstance(label, str) or not label.strip():
        raise ValueError("An entity needs a label.")
    aliases = [a for a in (aliases or []) if isinstance(a, str) and a.strip()]
    keys = sorted({normalize_key(k) for k in (keys or [])})
    distinct_from = list(distinct_from or [])
    known = active(state)
    for other in distinct_from:
        if other not in known:
            raise ValueError(f"Unknown entity in distinct_from: {other}")
    clash = candidates(state, names=[label, *aliases], keys=keys, exclude=set(distinct_from))
    kind_norm = _norm(kind) or None
    possible = [{"entity_id": c["entity_id"], "label": c["label"], "reasons": c["reasons"]} for c in clash
                if not weak_across_kinds(c["reasons"], kind_norm, _norm(c.get("kind")) or None)]
    entity_id = mint(operation_id)
    row = {"entity_id": entity_id, "label": label.strip(), "kind": (kind or "").strip() or None, "aliases": aliases,
           "keys": keys, "sources": sources, "distinct_from": distinct_from, "possible_same_as": possible,
           "created_revision": revision}
    state.setdefault("entities", {})[entity_id] = row
    return row


class Index:
    """Name-word and key lookup so a batch of new handles isn't compared with every handle."""

    def __init__(self, known):
        self.known, self.words, self.keys = known, {}, {}
        for entity_id, row in known.items():
            self.add(entity_id, row)

    def add(self, entity_id, row):
        self.known[entity_id] = row
        for name in [row["label"], *row.get("aliases", [])]:
            for word in _tokens(name):
                self.words.setdefault(word, set()).add(entity_id)
        for key in row.get("keys", []):
            self.keys.setdefault(key, set()).add(entity_id)

    def pool(self, names, keys):
        found = set()
        for name in names:
            words = _tokens(name)
            if words:
                # A partial match shares every word of the shorter name, so any one word finds it.
                found |= set().union(*(self.words.get(w, set()) for w in words))
        for key in keys:
            found |= self.keys.get(key, set())
        return found


def create_many(state, operation_id, cards, source_id, revision):
    """Handles for every card in one file. Likely matches, in the workspace or the same file, are flagged."""
    index = Index(dict(active(state)))
    created, flagged = [], 0
    for number, card in enumerate(cards, start=1):
        keys = sorted({normalize_key(k) for k in card["keys"]})
        names = [card["label"], *card["aliases"]]
        clash = candidates(state, names=names, keys=keys, pool=index.pool(names, keys), known=index.known)
        possible = [{"entity_id": c["entity_id"], "label": c["label"], "reasons": c["reasons"]} for c in clash
                    if not weak_across_kinds(c["reasons"], _norm(card["kind"]) or None, _norm(c.get("kind")) or None)]
        entity_id = mint(f"{operation_id}#{number}")
        row = {"entity_id": entity_id, "label": card["label"], "kind": card["kind"], "aliases": card["aliases"],
               "keys": keys, "sources": [source_id], "derived_from": source_id, "distinct_from": [],
               "possible_same_as": possible, "evidence": [{"source_id": source_id, "lines": card["lines"]}],
               "created_revision": revision}
        state.setdefault("entities", {})[entity_id] = row
        index.add(entity_id, row)
        created.append(row)
        flagged += bool(possible)
    return created, flagged


def derived(state, source_id):
    return sorted(k for k, v in (state.get("entities") or {}).items() if v.get("derived_from") == source_id)


def remove(state, ids):
    """Delete handles (those extracted from a withdrawn file) and everything decided about them. A handle
    merged into a removed one survives on its own, or joins what the removed one had been merged into.
    Returns the keys of the identity judgements and decisions removed with them."""
    rows = state.get("entities") or {}
    ids = set(ids)

    def heir_target(entity_id):
        seen = set()
        while entity_id in ids and entity_id not in seen:
            seen.add(entity_id)
            entity_id = rows[entity_id].get("merged_into")
        return entity_id

    for gone in sorted(ids):
        heirs = sorted(k for k, v in rows.items() if v.get("merged_into") == gone and k not in ids)
        if not heirs:
            continue
        target = heir_target(gone)
        if target is None:
            target = heirs.pop(0)
            rows[target].pop("merged_into", None)
            rows[target].pop("merged_by", None)
        for heir in heirs:
            rows[heir]["merged_into"] = target
    for gone in ids:
        rows.pop(gone, None)
    for row in rows.values():
        if any(p["entity_id"] in ids for p in row.get("possible_same_as", [])):
            row["possible_same_as"] = [p for p in row["possible_same_as"] if p["entity_id"] not in ids]
        if any(d in ids for d in row.get("distinct_from", [])):
            row["distinct_from"] = [d for d in row["distinct_from"] if d not in ids]
    removed = []
    for table in ("identity_judgements", "identity_decisions"):
        for key, item in list((state.get(table) or {}).items()):
            if ids & set(item["pair"]):
                del state[table][key]
                removed.append(key)
    return sorted(removed)



def _refuse_retired(state, entity_id):
    retired = ((state.get("entities") or {}).get(entity_id) or {}).get("retired")
    if retired:
        raise ValueError(f"Entity {entity_id} was retired ({retired['reason']}). Use resolve_entity to find the "
                         "right handle, or restore it with correct_entity(status=\"active\").")


def _names(state, root):
    """Every name a handle answers to now (label first), with its merged handles' names."""
    known = active(state)
    row = known.get(root) or {**state["entities"][root], "aliases": state["entities"][root].get("aliases", [])}
    return [row["label"], *row.get("aliases", [])], list(row.get("keys", []))


def _texts(values, field):
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError(f"{field} is a list of nonempty strings.")
    return [v.strip() for v in values]


def correct(state, key, entity_id, reason, revision, label=None, kind=None, add_aliases=None, remove_aliases=None,
            add_keys=None, remove_keys=None, status=None):
    """Correct a handle the user says is wrong: rename it, change its kind, add or remove names and keys, or
    retire it (status="retired") so it no longer appears; status="active" restores it. Works on the handle
    an ID now stands for, so a merged handle's names can be removed too. Facts linked to it are kept and
    listed, so the caller can correct them. The handle's ID never changes."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("Give the reason for the correction, in the user's terms.")
    if status not in (None, "active", "retired"):
        raise ValueError('status is "active" or "retired".')
    root = canonical(state, entity_id)
    if root is None:
        raise ValueError(f"Unknown entity {entity_id}. Use resolve_entity to find it.")
    rows = state["entities"]
    row = rows[root]
    if row.get("retired") and status != "active":
        _refuse_retired(state, root)
    add_aliases, remove_aliases = _texts(add_aliases, "add_aliases"), _texts(remove_aliases, "remove_aliases")
    add_keys = [normalize_key(k) for k in _texts(add_keys, "add_keys")]
    remove_keys = [normalize_key(k) for k in _texts(remove_keys, "remove_keys")]
    changes = {}
    if status == "active" and row.get("retired"):
        row.pop("retired")
        changes["status"] = "active"
    names, keys = _names(state, root)
    if label is not None:
        if not isinstance(label, str) or not label.strip():
            raise ValueError("A new label must be nonempty.")
        if label.strip() != row["label"]:
            changes["label"] = {"from": row["label"], "to": label.strip()}
            row["label"] = label.strip()
            row["aliases"] = [a for a in row.get("aliases", []) if _norm(a) != _norm(label)]
            if _norm(label) in row.get("removed_names", []):
                row["removed_names"] = [n for n in row["removed_names"] if n != _norm(label)]
    if kind is not None:
        new_kind = kind.strip() or None if isinstance(kind, str) else None
        if new_kind != row.get("kind"):
            changes["kind"] = {"from": row.get("kind"), "to": new_kind}
            row["kind"] = new_kind
    for name in remove_aliases:
        if _norm(name) == _norm(row["label"]):
            raise ValueError(f"{name!r} is the label. Give a new label to replace it.")
        if _norm(name) not in {_norm(n) for n in names}:
            raise ValueError(f"{name!r} is not a name of this handle. Its names are: {', '.join(names)}.")
        row["aliases"] = [a for a in row.get("aliases", []) if _norm(a) != _norm(name)]
        if _norm(name) not in row.setdefault("removed_names", []):
            row["removed_names"].append(_norm(name))
        changes.setdefault("removed_aliases", []).append(name)
    current = {_norm(n) for n in [row["label"], *row.get("aliases", [])]}
    for name in add_aliases:
        if _norm(name) in {_norm(n) for n in remove_aliases}:
            raise ValueError(f"{name!r} is both added and removed.")
        if _norm(name) in row.get("removed_names", []):
            row["removed_names"] = [n for n in row["removed_names"] if n != _norm(name)]
        elif _norm(name) in current or _norm(name) in {_norm(n) for n in names}:
            continue
        row.setdefault("aliases", []).append(name)
        current.add(_norm(name))
        changes.setdefault("added_aliases", []).append(name)
    for k in remove_keys:
        if k not in keys:
            raise ValueError(f"{k} is not a key of this handle.")
        row["keys"] = [x for x in row.get("keys", []) if x != k]
        if k not in row.setdefault("removed_keys", []):
            row["removed_keys"].append(k)
        changes.setdefault("removed_keys", []).append(k)
    for k in add_keys:
        if k in remove_keys:
            raise ValueError(f"{k} is both added and removed.")
        if k in row.get("removed_keys", []):
            row["removed_keys"] = [x for x in row["removed_keys"] if x != k]
        elif k in keys:
            continue
        row["keys"] = sorted({*row.get("keys", []), k})
        changes.setdefault("added_keys", []).append(k)
    for field in ("removed_names", "removed_keys"):
        if field in row and not row[field]:
            del row[field]
    if status == "retired":
        row["retired"] = {"reason": reason.strip(), "by": key, "revision": revision}
        changes["status"] = "retired"
    if not changes:
        raise ValueError("Nothing to change: give a new label, kind, names or keys, or a status.")
    row.setdefault("corrections", []).append({"by": key, "reason": reason.strip(), "changes": changes,
                                              "revision": revision})
    ids = group(state, root)
    linked = sorted(e["source_id"] for e in _readable(state).values()
                    if not e.get("superseded_by") and (ids & set(e.get("entities") or [])
                    or any(ids & {r.get("from"), r.get("to")} for r in e.get("relations") or [])))
    names, keys = _names(state, root) if not row.get("retired") else ([row["label"]], [])
    return {"entity_id": root, "status": "retired" if row.get("retired") else "active", "label": row["label"],
            "kind": row.get("kind"), "aliases": names[1:], "keys": keys, "changes": changes,
            "linked_records": linked}

# Identity reconciliation (DR-017 build step 3). Open questions are the possible_same_as flags still
# unsettled. A judge's "different" settles a pair once repeated judgements agree; its "same" only
# becomes a proposal, because a merge is consequential and the user confirms it.
REPEATS = 2
DECISIONS = ("same", "different", "unsure")


def open_pairs(known):
    """Unsettled flags, in both directions: {(a, b): reasons} with a < b."""
    pairs = {}
    for entity_id, row in known.items():
        for item in row.get("possible_same_as", []):
            if item["entity_id"] in known and item["entity_id"] != entity_id:
                pairs.setdefault(tuple(sorted((entity_id, item["entity_id"]))), set()).update(item.get("reasons", []))
    return pairs


def judge_view(state, known, entity_id, records=None):
    """What a judge sees: the handle's names, keys, facts, links and file evidence, without IDs."""
    full = view(state, entity_id, None, known=known, records=records)
    return {"label": full["label"], "kind": full["entity_kind"], "aliases": full["aliases"], "keys": full["keys"],
            "facts": [{"subject": f["subject"], "text": f["text"]} for f in full["facts"]],
            "related": [{"label": r["label"], "type": r["type"], "direction": r["direction"]} for r in full["related"]],
            "evidence": [e["text"] for e in full.get("evidence", [])]}


class _Views:
    """Each handle's judge view, worked out once however many pairs the handle is in. For one call over a state
    whose records and merges don't change meanwhile; callers treat the views as read-only."""

    def __init__(self, state, known):
        self.state, self.known, self.records, self.views, self.encoded = state, known, _Records(state, known), {}, {}

    def view(self, entity_id):
        if entity_id not in self.views:
            self.views[entity_id] = judge_view(self.state, self.known, entity_id, self.records)
        return self.views[entity_id]

    def fingerprint(self, pair):
        for entity_id in pair:
            if entity_id not in self.encoded:
                self.encoded[entity_id] = json.dumps(self.view(entity_id), sort_keys=True)
        # The same text as json.dumps([view, view], sort_keys=True), so stored fingerprints still match.
        body = f"[{self.encoded[pair[0]]}, {self.encoded[pair[1]]}]"
        return hashlib.sha256(body.encode()).hexdigest()[:16]


def _judgements_by_pair(state):
    found = {}
    for item in (state.get("identity_judgements") or {}).values():
        found.setdefault(tuple(item["pair"]), []).append(item)
    return found


def _current(judgements, fp):
    """The judgements made on the handles as they are now."""
    return [j for j in judgements if j["fingerprint"] == fp]


def assess(known, pair, judgements):
    """None until judged enough; then same (a proposal), different (settles) or unsure (asks the user)."""
    decisions = [j["decision"] for j in judgements]
    if not decisions:
        return None
    if len(set(decisions)) > 1 or decisions[0] == "unsure":
        return "unsure"
    shared = set(known[pair[0]].get("keys", [])) & set(known[pair[1]].get("keys", []))
    if len(decisions) >= REPEATS or (decisions[0] == "same" and shared):
        return decisions[0]
    return None


def questions(state, status="open", limit=20, entity_id=None):
    """Open identity questions with what each side holds. status: open (not judged yet), unsure, proposed
    (a judge says same; the user confirms) or all."""
    known = active(state)
    views, recorded = _Views(state, known), _judgements_by_pair(state)
    wanted = canonical(state, entity_id) if entity_id else None
    total, rows = 0, []
    for pair, reasons in sorted(open_pairs(known).items()):
        if entity_id and wanted not in pair:
            continue
        # A pair nobody judged is open whatever its handles hold, so its views are built only if it is listed.
        judged = _current(recorded[pair], views.fingerprint(pair)) if pair in recorded else []
        verdict = assess(known, pair, judged)
        state_name = {None: "open", "same": "proposed", "unsure": "unsure", "different": "open"}[verdict]
        if status not in ("all", state_name):
            continue
        total += 1
        if len(rows) >= limit:
            continue
        row = {"entity_id": pair[0], "other_id": pair[1], "status": state_name, "reasons": sorted(reasons, key=RANK.get),
               "a": views.view(pair[0]), "b": views.view(pair[1]), "fingerprint": views.fingerprint(pair)}
        if judged:
            row["judgements"] = [{k: j[k] for k in ("judge", "decision", "confidence", "evidence")} for j in judged]
        rows.append(row)
    return {"total": total, "questions": rows}


def pending(state, judge, repeats=REPEATS):
    """Pairs this judge still needs to look at, with what it should see."""
    known = active(state)
    views, recorded = _Views(state, known), _judgements_by_pair(state)
    out = []
    for pair in sorted(open_pairs(known)):
        fp = views.fingerprint(pair)
        judged = _current(recorded.get(pair, []), fp)
        mine = [j for j in judged if j["judge"] == judge]
        if assess(known, pair, judged) is None and len(mine) < repeats:
            out.append({"pair": list(pair), "fingerprint": fp, "needed": repeats - len(mine),
                        "a": views.view(pair[0]), "b": views.view(pair[1])})
    return out


def settle(state, key, entity_id, other_id, answer, by, basis, revision, approval=None):
    """Record an identity answer. same: other_id's handle joins entity_id's (both IDs keep working).
    different: each is marked distinct from the other, so the question closes. approval holds the user's
    recorded approval (see record_approval); without it the answer is a judge's own, which may not merge."""
    if answer not in ("same", "different"):
        raise ValueError('An identity answer is "same" or "different".')
    if answer == "same" and not approval:
        raise PermissionError("Only the user's explicit answer merges two handles.")
    a, b = canonical(state, entity_id), canonical(state, other_id)
    if a is None or b is None:
        raise ValueError(f"Unknown entity {entity_id if a is None else other_id}. Use resolve_entity to find it.")
    for handle in (a, b):
        _refuse_retired(state, handle)
    if a == b:
        if answer == "different":
            raise ValueError("These handles were already merged as one. Undoing a merge isn't supported yet.")
        return {"entity_id": a, "answer": "same", "status": "already one handle"}
    rows = state["entities"]
    ids_a, ids_b = group(state, a), group(state, b)
    if answer == "same":
        # The newest answer wins: a same overrides an earlier different, by a judge or the user.
        for ids, others in ((ids_a, ids_b), (ids_b, ids_a)):
            for member in ids:
                if set(rows[member].get("distinct_from", [])) & others:
                    rows[member]["distinct_from"] = [d for d in rows[member]["distinct_from"] if d not in others]
        rows[b]["merged_into"] = a
        rows[b]["merged_by"] = key
    else:
        for x, y in ((a, b), (b, a)):
            if y not in rows[x].setdefault("distinct_from", []):
                rows[x]["distinct_from"].append(y)
    state.setdefault("identity_decisions", {})[key] = {"pair": [a, b], "answer": answer, "by": by,
                                                       "basis": basis, "revision": revision,
                                                       **(approval or {"approval": "none"})}
    return {"entity_id": a, "other_id": b, "answer": answer, "status": "merged" if answer == "same" else "distinct"}


def record_judgements(state, operation_id, judge, judgements, revision):
    """Store a worker's judgements. One that no longer matches the handles (they changed since the worker
    read them) is skipped as stale. Agreeing "different" judgements settle the pair at once."""
    if not isinstance(judge, str) or not judge.strip():
        raise ValueError("Name the judge, for example rules or claude-sonnet.")
    known = active(state)
    pairs, views = open_pairs(known), _Views(state, known)
    table = state.setdefault("identity_judgements", {})
    out = {"recorded": 0, "skipped": [], "settled_different": [], "proposed_same": [], "unsure": []}
    for number, item in enumerate(judgements, start=1):
        pair = tuple(sorted(canonical(state, i) or i for i in item.get("pair", [])))
        if len(pair) != 2 or pair not in pairs:
            out["skipped"].append({"pair": list(pair), "reason": "not an open identity question"})
            continue
        if item.get("decision") not in DECISIONS:
            raise ValueError('A judgement decision is "same", "different" or "unsure".')
        fp = views.fingerprint(pair)
        if item.get("fingerprint") != fp:
            out["skipped"].append({"pair": list(pair), "reason": "stale: the handles changed since they were judged"})
            continue
        table[f"{operation_id}#{number}"] = {
            "pair": list(pair), "fingerprint": fp, "judge": judge, "decision": item["decision"],
            "confidence": float(item.get("confidence") or 0.0), "evidence": str(item.get("evidence") or "")[:500],
            "revision": revision}
        out["recorded"] += 1
    recorded = _judgements_by_pair(state)
    for pair in sorted({tuple(j["pair"]) for k, j in table.items() if k.startswith(operation_id + "#")}):
        verdict = assess(known, pair, _current(recorded[pair], views.fingerprint(pair)))
        if verdict == "different":
            settle(state, f"{operation_id}/{pair[0]}/{pair[1]}", pair[0], pair[1], "different", f"judge:{judge}",
                   "repeated judgements agreed", revision)
            out["settled_different"].append(list(pair))
        elif verdict in ("same", "unsure"):
            out["proposed_same" if verdict == "same" else "unsure"].append(list(pair))
    return out


def _evidence(state, row, bodies):
    """bodies holds each file's text (None if unreadable) for the views of one call: a file has many handles."""
    shown = []
    for item in row.get("evidence") or []:
        if item["source_id"] not in bodies:
            source = (state.get("inputs") or {}).get(item["source_id"])
            try:
                body = None if source is None else file_import.body_of(state.read_bytes(source["path"]))
            except (AttributeError, KeyError, OSError, ValueError):
                body = None
            bodies[item["source_id"]] = body
        body = bodies[item["source_id"]]
        if body is None:
            continue
        shown.append({"source_id": item["source_id"], "text": file_import.excerpt(body, item["lines"])})
    return shown


def _refuse_unknown(state, known, value, where=""):
    _refuse_retired(state, canonical(state, value))
    if isinstance(value, str) and not value.startswith("ent-"):
        # A name or a word such as a role was given where a handle belongs.
        named = [c["entity_id"] for c in candidates(state, names=[value], known=known) if "exact" in c["reasons"]]
        if named:
            raise ValueError(f"{value!r} is a name, not an entity handle. Pass the handle instead: "
                             f"{', '.join(named)}{' (use resolve_entity to pick one)' if len(named) > 1 else ''}.")
        raise ValueError(f"{value!r} is not an entity handle{where}. Entities and relations take handle IDs "
                         "(ent-…): find one with resolve_entity, or create one with capture_entity first.")
    raise ValueError(f"Unknown entity {value}{where}. Use resolve_entity or capture_entity first.")


def validate_links(state, entities, relations):
    known = active(state)
    for entity_id in entities or []:
        if canonical(state, entity_id) not in known:
            _refuse_unknown(state, known, entity_id)
    for relation in relations or []:
        if (not isinstance(relation, dict) or not all(isinstance(relation.get(f), str) and relation[f].strip()
                                                      for f in ("from", "type", "to"))):
            raise ValueError("Each relation needs from, type and to, for example "
                             '{"from": "<entity ID>", "type": "daughter of", "to": "<entity ID>"}.')
        for end in (relation["from"], relation["to"]):
            if canonical(state, end) not in known:
                _refuse_unknown(state, known, end, " in relation")


def _readable(state):
    """Core records an entity view may show: never one a withdrawal reached (withdrawn_support.reader_view), on
    whichever path it is built, read or write, so a judge's fingerprint is the same on both."""
    import withdrawn_support
    return withdrawn_support.reader_view(state).get("events") or {}


class _Records:
    """The current readable records by the handles they name, from one pass, for the views of one call."""

    def __init__(self, state, known):
        self.rows = [row for row in _readable(state).values() if not row.get("superseded_by")]
        self.named, self.linked, self.bodies = {}, {}, {}
        for number, row in enumerate(self.rows):
            for entity_id in set(row.get("entities") or []):
                self.named.setdefault(entity_id, []).append(number)
            for relation in row.get("relations") or []:
                start, end = canonical(state, relation.get("from")), canonical(state, relation.get("to"))
                if start in known and end in known and start != end:
                    self.linked.setdefault(start, []).append((end, relation, "outgoing", row))
                    self.linked.setdefault(end, []).append((start, relation, "incoming", row))

    def facts(self, ids):
        numbers = sorted({number for entity_id in ids for number in self.named.get(entity_id, ())})
        return [{"source_id": row["source_id"], "subject": row.get("subject"), "text": row.get("text"),
                 "domain": row.get("domain")} for row in (self.rows[number] for number in numbers)]


def _merge_approvals(state, ids):
    """On whose say-so the handles in this one were joined."""
    import record_approval
    return [{"pair": row["pair"], **record_approval.shown(row, record_approval.identity_level(row), state)}
            for _, row in sorted((state.get("identity_decisions") or {}).items())
            if row["answer"] == "same" and set(row["pair"]) <= ids]


def view(state, entity_id, revision, known=None, records=None):
    known = active(state) if known is None else known
    records = _Records(state, known) if records is None else records
    row = known[entity_id]
    ids = {entity_id, *row.get("merged_from", [])}
    related = {}
    for other, relation, direction, event in records.linked.get(entity_id, ()):
        related.setdefault((other, relation["type"], direction), event["source_id"])
    result = {"source_id": entity_id, "entity_id": entity_id, "domain": "entities", "kind": "entity",
              "entity_kind": row.get("kind"), "label": row["label"], "aliases": row.get("aliases", []),
              "keys": row.get("keys", []), "revision": revision, "facts": records.facts(ids),
              **({"evidence": _evidence(state, row, records.bodies)} if row.get("evidence") else {}),
              **({"merged_from": row["merged_from"], "merge_approvals": _merge_approvals(state, ids)}
                 if row.get("merged_from") else {}),
              "related": [{"entity_id": other, "label": known[other]["label"], "type": kind, "direction": direction,
                           "evidence": evidence, "facts": records.facts({other, *known[other].get("merged_from", [])})}
                          for (other, kind, direction), evidence in related.items()]}
    return result


def _with_questions(state, known, views):
    """Mark views whose handle has an open identity question, so the client can ask if it matters."""
    pairs = open_pairs(known) if views else {}
    for item in views:
        others = [p[1] if p[0] == item["entity_id"] else p[0] for p in pairs if item["entity_id"] in p]
        if others:
            item["open_identity"] = [{"entity_id": o, "label": known[o]["label"]} for o in sorted(others)]
    return views


def search(state, revision, query):
    """Entity views for entities the query names (any label or alias word, a key, or an exact ID)."""
    known = active(state)
    text = (query or "").strip()
    if canonical(state, text) in known:
        return _with_questions(state, known, [view(state, canonical(state, text), revision, known)])
    words = _tokens(text)
    keys = set(_query_keys(text))
    hits = []
    for entity_id, row in known.items():
        names = set().union(*(_tokens(n) for n in [row["label"], *row.get("aliases", [])]))
        if (words & names) or (keys & set(row.get("keys", []))):
            hits.append((-len(words & names), row["label"], entity_id))
    records = _Records(state, known) if hits else None
    return _with_questions(state, known, [view(state, entity_id, revision, known, records)
                                          for _, _, entity_id in sorted(hits)[:5]])
