"""Looking up handles works out open identity questions only for the handles it returns, and answers exactly as the
plain definition does: every handle's questions first, then the match (kept here as the reference). Fictional data."""
import copy
import json
import random
import unittest
from unittest import mock

import entity_domain
from entity_domain import LIMIT, RANK, _kind, _norm, _tokens, canonical, normalize_key, open_pairs, weak_across_kinds


# The reference: every current handle in full, whatever is asked.
def plain_active(state):
    rows = state["entities"]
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
            merged.update(aliases=aliases, keys=sorted({k for member in group for k in member.get("keys", [])}),
                          sources=list(dict.fromkeys(s for member in group for s in member.get("sources", []))),
                          merged_from=sorted(members[root]))
        hidden, dropped = set(row.get("removed_names", [])), set(row.get("removed_keys", []))
        if hidden or dropped:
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


def plain_candidates(state, names=(), keys=(), exclude=(), pool=None):
    wanted = {normalize_key(k) for k in keys}
    known, found = plain_active(state), []
    for entity_id in (known if pool is None else [i for i in pool if i in known]):
        row, reasons = known[entity_id], set()
        if entity_id in exclude:
            continue
        if wanted & set(row.get("keys", [])):
            reasons.add("key")
        for name in names:
            for other in [row["label"], *row.get("aliases", [])]:
                asked, held = _tokens(name), _tokens(other)
                if not asked:
                    continue
                if _norm(name) == _norm(other):
                    reasons.add("exact")
                elif held and (asked <= held or held <= asked):
                    reasons.add("partial")
        if reasons:
            found.append((min(RANK[r] for r in reasons), row["label"], {
                "entity_id": entity_id, "label": row["label"], "kind": row.get("kind"), "aliases": row.get("aliases", []),
                "keys": row.get("keys", []), "reasons": sorted(reasons, key=RANK.get),
                "possible_same_as": row.get("possible_same_as", []),
                **({"merged_from": row["merged_from"]} if row.get("merged_from") else {})}))
    return [row for _, _, row in sorted(found, key=lambda item: item[:2])][:LIMIT]


def plain_open_identity(state, entity_id):
    known = plain_active(state)
    others = [a if b == entity_id else b for a, b in open_pairs(known) if entity_id in (a, b)]
    return [{"entity_id": o, "label": known[o]["label"]} for o in sorted(others)] or None


WORDS = ("Ana", "Bo", "Cy", "Dee", "Eli", "Gus's", "Hal")


def generated(seed):
    rnd = random.Random(seed)
    ids = [f"ent-{number:02}" for number in range(rnd.randint(1, 25))]
    rnd.shuffle(ids)
    others = [*ids, "ent-missing"]

    def name():
        return " ".join(rnd.choices(WORDS, k=rnd.randint(1, 2))) if rnd.random() > .03 else "??"
    rows = {}
    for entity_id in ids:
        row = {"entity_id": entity_id, "label": name(), "kind": rnd.choice([None, "person", "Person", "place"]),
               "aliases": [name() for _ in range(rnd.randint(0, 2))], "sources": [rnd.choice(WORDS)],
               "keys": [f"email:{rnd.randint(0, 5)}@example.invalid"] if rnd.random() < .5 else [],
               "possible_same_as": [{"entity_id": rnd.choice(others), "label": "x",
                                     "reasons": rnd.sample(["key", "exact", "partial"], rnd.randint(1, 2))}
                                    for _ in range(rnd.randint(0, 3))]}
        if rnd.random() < .2:
            row["distinct_from"] = [rnd.choice(others)]
        if rnd.random() < .25:
            row["merged_into"] = rnd.choice(others)  # chains, rings and unknown handles too
        if rnd.random() < .1:
            row["retired"] = {"reason": "fixture"}
        if rnd.random() < .2:
            row["removed_names"], row["removed_keys"] = [_norm(name())], ["email:1@example.invalid"]
        rows[entity_id] = row
    return {"entities": rows, "events": {}}, ids, rnd


class EntityLookupWorkTests(unittest.TestCase):
    maxDiff = None

    def same(self, left, right):
        self.assertEqual(json.dumps(left), json.dumps(right))  # order is part of the answer

    def test_answers_match_the_plain_definition(self):
        merged = asked = flagged = 0
        for seed in range(400):
            state, ids, rnd = generated(seed)
            before, known = json.dumps(state), plain_active(state)
            with self.subTest(seed=seed):
                # With nothing merged, flagged or corrected, active() returns rows as stored, without an empty distinct_from.
                self.same({k: {"distinct_from": [], **row} for k, row in entity_domain.active(state).items()},
                          {k: {"distinct_from": [], **row} for k, row in known.items()})
                some = set(rnd.sample(ids, len(ids) // 2))
                self.same(entity_domain.active(state, only=some),
                          {k: row for k, row in entity_domain.active(state).items() if k in some})
                light = entity_domain.active(state, questions=False)
                for field in ("label", "kind", "aliases", "keys", "sources", "merged_from"):
                    self.same([(k, row.get(field)) for k, row in light.items()], [(k, row.get(field)) for k, row in known.items()])
                for query in (*WORDS, "Ana Bo", "??", "nobody", "1@example.invalid"):
                    keys = entity_domain._query_keys(query)
                    self.same(entity_domain.resolve(state, query)["candidates"], plain_candidates(state, [query], keys))
                    for more in ({"pool": some}, {"exclude": some}, {"pool": set(ids), "exclude": some}):
                        self.same(entity_domain.candidates(state, [query, "Bo"], keys, **more),
                                  plain_candidates(state, [query, "Bo"], keys, **more))
                    for found in entity_domain.search(state, "r1", query):
                        self.same(found.get("open_identity"), plain_open_identity(state, found["entity_id"]))
                        merged += "merged_from" in found
                        asked += "open_identity" in found
                for entity_id in ids:
                    row = known.get(entity_id) or {**state["entities"][entity_id]}
                    self.same(entity_domain._names(state, entity_id), ([row["label"], *row["aliases"]], row["keys"]))
                    if entity_id in known:
                        entity_domain.validate_links(state, [entity_id], None)
                    elif canonical(state, entity_id) not in known:
                        with self.assertRaises(ValueError):
                            entity_domain.validate_links(state, [entity_id], None)
                self.assertEqual(json.dumps(state), before)  # looking up changes nothing
                clash = plain_candidates(state, ["Ana Bo", "Cy"], ["email:1@example.invalid"])
                row = entity_domain.create(copy.deepcopy(state), "op", "Ana Bo", "person", ["Cy"], ["email:1@example.invalid"],
                                           ["s"], [], "r1")
                self.same(row["possible_same_as"], [{k: c[k] for k in ("entity_id", "label", "reasons")} for c in clash
                                                    if not weak_across_kinds(c["reasons"], "person", _norm(c["kind"]) or None)])
                flagged += len(row["possible_same_as"])
        self.assertTrue(min(merged, asked, flagged) > 100, (merged, asked, flagged))

    def test_only_returned_handles_have_their_questions_worked_out(self):
        ids = [f"ent-{number:03}" for number in range(300)]
        rows = {i: {"entity_id": i, "label": f"Handle {i[4:]}", "aliases": [], "keys": [], "sources": [],
                    "possible_same_as": [{"entity_id": o, "reasons": ["exact"]} for o in ids[:20] if o != i]} for i in ids}
        state = {"entities": rows, "events": {}}

        def flags_read(call):
            with mock.patch.object(entity_domain, "weak_across_kinds", wraps=weak_across_kinds) as judged:
                call()
            return judged.call_count
        self.assertGreater(flags_read(lambda: entity_domain.active(state)), 5900)
        self.assertLessEqual(flags_read(lambda: entity_domain.resolve(state, "Handle")), LIMIT * 20)
        self.assertLessEqual(flags_read(lambda: entity_domain.search(state, "r1", "ent-250")), 20)
        self.assertEqual(flags_read(lambda: entity_domain.validate_links(state, ids[:2], None)), 0)


if __name__ == "__main__":
    unittest.main()
