"""Identity questions work out each handle's view once per call, and answer exactly as the plain definition does:
one walk of every record for each handle of each pair (kept here as the reference). All data is fictional."""
import copy
import hashlib
import json
import random
import unittest
from unittest import mock

import entity_domain
import file_import
from entity_domain import RANK, REPEATS, active, assess, canonical, open_pairs, settle


# The reference: one pass over the records per handle, per pair.
def plain_facts(state, ids):
    return [{"source_id": row["source_id"], "subject": row.get("subject"), "text": row.get("text"), "domain": row.get("domain")}
            for row in entity_domain._readable(state).values()
            if not row.get("superseded_by") and ids & set(row.get("entities") or [])]


def plain_evidence(state, row):
    shown = []
    for item in row.get("evidence") or []:
        source = (state.get("inputs") or {}).get(item["source_id"])
        if source is None:
            continue
        try:
            body = file_import.body_of(state.read_bytes(source["path"]))
        except (AttributeError, KeyError, OSError, ValueError):
            continue
        shown.append({"source_id": item["source_id"], "text": file_import.excerpt(body, item["lines"])})
    return shown


def plain_view(state, entity_id, revision, known):
    row = known[entity_id]
    ids = {entity_id, *row.get("merged_from", [])}
    related = {}
    for event in entity_domain._readable(state).values():
        if event.get("superseded_by"):
            continue
        for relation in event.get("relations") or []:
            start, end = canonical(state, relation.get("from")), canonical(state, relation.get("to"))
            if start == entity_id and end in known and end != entity_id:
                other, direction = end, "outgoing"
            elif end == entity_id and start in known and start != entity_id:
                other, direction = start, "incoming"
            else:
                continue
            related.setdefault((other, relation["type"], direction), event["source_id"])
    return {"source_id": entity_id, "entity_id": entity_id, "domain": "entities", "kind": "entity",
            "entity_kind": row.get("kind"), "label": row["label"], "aliases": row.get("aliases", []),
            "keys": row.get("keys", []), "revision": revision, "facts": plain_facts(state, ids),
            **({"evidence": plain_evidence(state, row)} if row.get("evidence") else {}),
            **({"merged_from": row["merged_from"], "merge_approvals": entity_domain._merge_approvals(state, ids)}
               if row.get("merged_from") else {}),
            "related": [{"entity_id": other, "label": known[other]["label"], "type": kind, "direction": direction,
                         "evidence": evidence, "facts": plain_facts(state, {other, *known[other].get("merged_from", [])})}
                        for (other, kind, direction), evidence in related.items()]}


def plain_judge_view(state, known, entity_id):
    full = plain_view(state, entity_id, None, known)
    return {"label": full["label"], "kind": full["entity_kind"], "aliases": full["aliases"], "keys": full["keys"],
            "facts": [{"subject": f["subject"], "text": f["text"]} for f in full["facts"]],
            "related": [{"label": r["label"], "type": r["type"], "direction": r["direction"]} for r in full["related"]],
            "evidence": [e["text"] for e in full.get("evidence", [])]}


def plain_fingerprint(state, known, pair):
    body = json.dumps([plain_judge_view(state, known, pair[0]), plain_judge_view(state, known, pair[1])], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def plain_judgements(state, pair, fp):
    return [j for j in (state.get("identity_judgements") or {}).values()
            if tuple(j["pair"]) == pair and j["fingerprint"] == fp]


def plain_questions(state, status, limit, entity_id=None):
    known = active(state)
    rows = []
    for pair, reasons in sorted(open_pairs(known).items()):
        if entity_id and canonical(state, entity_id) not in pair:
            continue
        fp = plain_fingerprint(state, known, pair)
        judged = plain_judgements(state, pair, fp)
        verdict = assess(known, pair, judged)
        state_name = {None: "open", "same": "proposed", "unsure": "unsure", "different": "open"}[verdict]
        if status not in ("all", state_name):
            continue
        row = {"entity_id": pair[0], "other_id": pair[1], "status": state_name, "reasons": sorted(reasons, key=RANK.get),
               "a": plain_judge_view(state, known, pair[0]), "b": plain_judge_view(state, known, pair[1]), "fingerprint": fp}
        if judged:
            row["judgements"] = [{k: j[k] for k in ("judge", "decision", "confidence", "evidence")} for j in judged]
        rows.append(row)
    return {"total": len(rows), "questions": rows[:limit]}


def plain_pending(state, judge, repeats=REPEATS):
    known = active(state)
    out = []
    for pair in sorted(open_pairs(known)):
        fp = plain_fingerprint(state, known, pair)
        judged = plain_judgements(state, pair, fp)
        mine = [j for j in judged if j["judge"] == judge]
        if assess(known, pair, judged) is None and len(mine) < repeats:
            out.append({"pair": list(pair), "fingerprint": fp, "needed": repeats - len(mine),
                        "a": plain_judge_view(state, known, pair[0]), "b": plain_judge_view(state, known, pair[1])})
    return out


def plain_record(state, operation_id, judge, judgements, revision):
    known = active(state)
    pairs = open_pairs(known)
    table = state.setdefault("identity_judgements", {})
    out = {"recorded": 0, "skipped": [], "settled_different": [], "proposed_same": [], "unsure": []}
    for number, item in enumerate(judgements, start=1):
        pair = tuple(sorted(canonical(state, i) or i for i in item.get("pair", [])))
        if len(pair) != 2 or pair not in pairs:
            out["skipped"].append({"pair": list(pair), "reason": "not an open identity question"})
            continue
        fp = plain_fingerprint(state, known, pair)
        if item.get("fingerprint") != fp:
            out["skipped"].append({"pair": list(pair), "reason": "stale: the handles changed since they were judged"})
            continue
        table[f"{operation_id}#{number}"] = {
            "pair": list(pair), "fingerprint": fp, "judge": judge, "decision": item["decision"],
            "confidence": float(item.get("confidence") or 0.0), "evidence": str(item.get("evidence") or "")[:500],
            "revision": revision}
        out["recorded"] += 1
    for pair in sorted({tuple(j["pair"]) for k, j in table.items() if k.startswith(operation_id + "#")}):
        verdict = assess(known, pair, plain_judgements(state, pair, plain_fingerprint(state, known, pair)))
        if verdict == "different":
            settle(state, f"{operation_id}/{pair[0]}/{pair[1]}", pair[0], pair[1], "different", f"judge:{judge}",
                   "repeated judgements agreed", revision)
            out["settled_different"].append(list(pair))
        elif verdict in ("same", "unsure"):
            out["proposed_same" if verdict == "same" else "unsure"].append(list(pair))
    return out


class Workspace(dict):
    """A loaded state with files, as the stores hand it to the domain code."""
    files = {}

    def read_bytes(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


WORDS = ("Maya", "Jordan", "Lily", "Robin", "Harbor", "Clinic")


def generated(seed):
    rnd = random.Random(seed)
    state = Workspace(entities={}, events={}, inputs={}, withdrawn_inputs={}, withdrawn_records={},
                      identity_judgements={}, identity_decisions={})
    state.files = {}
    for number in range(3):
        source = f"input-{number}"
        state["inputs"][source] = {"source_id": source, "path": f"inputs/{source}.md"}
        lines = "\n".join(f"NOTE:{rnd.choice(WORDS)} {n}" for n in range(8))
        state.files[f"inputs/{source}.md"] = f"---\ntitle: x\n---\n{lines}".encode()
    if rnd.random() < .3:
        del state.files["inputs/input-1.md"]  # unreadable: its evidence is left out
    if rnd.random() < .3:
        state["withdrawn_inputs"]["input-2"] = state["inputs"].pop("input-2")
    ids = [f"ent-{number}" for number in range(rnd.randint(2, 9))]
    for entity_id in ids:
        others = [i for i in ids if i != entity_id]
        row = {"entity_id": entity_id, "label": rnd.choice(WORDS), "kind": rnd.choice([None, "person", "place"]),
               "aliases": rnd.sample(WORDS, rnd.randint(0, 2)), "keys": [f"email:{rnd.randint(0, 3)}@example.invalid"],
               "sources": ["input-0"], "distinct_from": rnd.sample(others, 1) if rnd.random() < .15 else [],
               "possible_same_as": [{"entity_id": o, "label": "x", "reasons": rnd.sample(["key", "exact", "partial"], 2)}
                                    for o in rnd.sample(others, rnd.randint(0, len(others)))]}
        if rnd.random() < .5:
            start = rnd.randint(1, 6)
            row["evidence"] = [{"source_id": f"input-{rnd.randint(0, 3)}", "lines": [start, start + 2]}
                               for _ in range(rnd.randint(1, 2))]
        if rnd.random() < .2:
            row["merged_into"] = rnd.choice(others)
        if rnd.random() < .1:
            row["retired"] = {"reason": "fixture"}
        if rnd.random() < .2:
            row["removed_names"] = [entity_domain._norm(rnd.choice(WORDS))]
            row["removed_keys"] = [f"email:{rnd.randint(0, 3)}@example.invalid"]
        state["entities"][entity_id] = row
    ends = [*ids, "ent-unknown", None]
    for number in range(rnd.randint(0, 12)):
        key = f"op-{number}"
        cites = rnd.sample(["input-0", "input-2", *state["events"]], 1)
        state["events"][key] = {"source_id": key, "subject": rnd.choice(WORDS), "text": f"Fact {number}", "domain": "people",
                                "kind": "observation", "sources": cites,
                                "entities": rnd.choices([*ids, "ent-unknown"], k=rnd.randint(0, 3)),
                                "relations": [{"from": rnd.choice(ends), "type": rnd.choice(["knows", "works at"]),
                                               "to": rnd.choice(ends)} for _ in range(rnd.randint(0, 3))]}
        if rnd.random() < .15:
            state["events"][key]["superseded_by"] = "op-0"
    for number, name in enumerate(rnd.sample(ids, 2)):
        state["identity_decisions"][f"d{number}"] = {"pair": [name, ids[0]], "answer": rnd.choice(["same", "different"]),
                                                     "by": "user", "basis": None, "revision": "r0"}
    known = active(state)
    for number, pair in enumerate(sorted(open_pairs(known))):
        for repeat in range(rnd.randint(0, 3)):
            state["identity_judgements"][f"j{number}-{repeat}"] = {
                "pair": list(pair), "judge": rnd.choice(["rules", "sonnet"]), "confidence": .5, "evidence": "fixture",
                "fingerprint": plain_fingerprint(state, known, pair) if rnd.random() < .8 else "stale",
                "decision": rnd.choice(["same", "same", "different", "unsure"]), "revision": "r0"}
    return state, ids, rnd


class IdentityWorkTests(unittest.TestCase):
    maxDiff = None

    def same(self, left, right):
        # Text, not equality: the order of keys and rows is part of the answer.
        self.assertEqual(json.dumps(left), json.dumps(right))

    def test_answers_and_saved_judgements_match_the_plain_definition(self):
        seen = {"proposed": 0, "unsure": 0, "open": 0, "settled": 0, "related": 0, "evidence": 0}
        for seed in range(400):
            state, ids, rnd = generated(seed)
            before = json.dumps(state)
            with self.subTest(seed=seed):
                known = active(state)
                for entity_id in known:
                    expected = plain_view(state, entity_id, "r1", known)
                    self.same(entity_domain.view(state, entity_id, "r1"), expected)
                    seen["related"] += bool(expected["related"])
                    seen["evidence"] += bool(expected.get("evidence"))
                for word in WORDS:
                    hits = [m["entity_id"] for m in entity_domain.search(state, "r1", word)]
                    self.same([{k: v for k, v in m.items() if k != "open_identity"}
                               for m in entity_domain.search(state, "r1", word)],
                              [plain_view(state, entity_id, "r1", known) for entity_id in hits])
                for status in ("proposed", "unsure", "open", "all"):
                    for limit in (1, 3, 100):
                        expected = plain_questions(state, status, limit)
                        self.same(entity_domain.questions(state, status, limit), expected)
                    seen[status] = seen.get(status, 0) + expected["total"]
                for entity_id in (*ids, "ent-unknown"):
                    self.same(entity_domain.questions(state, "all", 20, entity_id), plain_questions(state, "all", 20, entity_id))
                for judge, repeats in (("sonnet", 1), ("sonnet", 2), ("rules", 3)):
                    self.same(entity_domain.pending(state, judge, repeats), plain_pending(state, judge, repeats))
                self.assertEqual(json.dumps(state), before)  # reading changes nothing
                rows = [{"pair": p["pair"], "fingerprint": p["fingerprint"], "confidence": .7, "evidence": "fixture",
                         "decision": rnd.choice(["same", "different", "different", "unsure"])}
                        for p in plain_pending(state, "sonnet", 3) for _ in range(2)]
                rows += [{"pair": ["ent-0", "ent-unknown"], "decision": "same"}, *({**r, "fingerprint": "stale"} for r in rows[:1])]
                other = copy.deepcopy(state)
                found = entity_domain.record_judgements(state, "op-new", "sonnet", rows, "r1")
                self.same(found, plain_record(other, "op-new", "sonnet", rows, "r1"))
                self.same(state, other)  # the stored rows too
                seen["settled"] += len(found["settled_different"])
        self.assertTrue(all(count > 50 for count in seen.values()), seen)

    def crowd(self, size):
        """size handles that may all be the same, one fact each, all from one file."""
        ids = [f"ent-{number:03}" for number in range(size)]
        state = Workspace(
            entities={i: {"entity_id": i, "label": "Jordan Fixture", "keys": [], "aliases": [],
                          "evidence": [{"source_id": "input-0", "lines": [1, 1]}],
                          "possible_same_as": [{"entity_id": o, "reasons": ["exact"]} for o in ids if o != i]} for i in ids},
            events={f"op-{i}": {"source_id": f"op-{i}", "text": i, "sources": ["input-0"], "entities": [i]} for i in ids},
            inputs={"input-0": {"source_id": "input-0", "path": "a.md"}})
        state.files = {"a.md": b"NOTE:fixture"}
        return state

    def work(self, state, call):
        """(handle views built, passes over the records, file reads) of one call."""
        with (mock.patch.object(entity_domain, "view", wraps=entity_domain.view) as views,
              mock.patch.object(entity_domain, "_readable", wraps=entity_domain._readable) as passes,
              mock.patch.object(state, "read_bytes", wraps=state.read_bytes) as reads):
            call()
        return views.call_count, passes.call_count, reads.call_count

    def test_work_grows_with_handles_not_pairs(self):
        state = self.crowd(30)  # 435 pairs
        self.assertEqual(entity_domain.questions(state, "all")["total"], 435)
        self.assertEqual(self.work(state, lambda: entity_domain.pending(state, "sonnet")), (30, 1, 1))
        self.assertEqual(self.work(state, lambda: entity_domain.questions(state, "all", 1000)), (30, 1, 1))
        # Nobody judged these, so none is proposed and no view is needed to say so.
        self.assertEqual(self.work(state, lambda: entity_domain.questions(state, "proposed")), (0, 1, 0))
        self.assertEqual(self.work(state, lambda: entity_domain.questions(state, "open", 1)), (2, 1, 1))
        rows = [{"pair": p["pair"], "fingerprint": p["fingerprint"], "decision": "unsure"}
                for p in entity_domain.pending(state, "sonnet")]
        self.assertEqual(self.work(state, lambda: entity_domain.record_judgements(state, "op-j", "sonnet", rows, "r1")), (30, 1, 1))


if __name__ == "__main__":
    unittest.main()
