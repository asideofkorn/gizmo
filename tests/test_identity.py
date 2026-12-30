"""Core 0.8.0: identity reconciliation (DR-017 build step 3). All names are fictional."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from core import Core
from test_evolution import owner_word
import entity_domain
import gateway
import reconcile

CARDS = """BEGIN:VCARD
VERSION:3.0
FN:Maya Patel
EMAIL:maya@example.invalid
BDAY:1990-04-12
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN:Jordan Fixture
EMAIL:jordan.a@example.invalid
BDAY:1988-09-02
END:VCARD
BEGIN:VCARD
VERSION:3.0
FN:Jordan Fixture
EMAIL:jordan.b@example.invalid
BDAY:2001-01-30
END:VCARD
"""


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout.decode()


class Base(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".gizmo-workspace").touch()
        git(self.root, "init", "-q")
        git(self.root, "add", ".")
        git(self.root, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "seed")
        self.core = Core(self.root, writable=True)
        self.note = self.core.capture_input(
            operation_id="op-note", title="Dinner", input_type="observation", content="Maya's daughter Lily is 5.",
            coverage="full", author="User", captured="2026-12-01", tags=["friends"],
            expected_revision=self.rev())["result"]["source_id"]
        self.maya = self.entity("op-maya", "Maya", kind="person")
        self.lily = self.entity("op-lily", "Lily", kind="person")
        self.core.capture_observation(
            operation_id="op-obs", domain="people", subject="Lily", text="Lily is Maya's daughter; she is 5.",
            sources=[self.note], entities=[self.maya, self.lily],
            relations=[{"from": self.lily, "type": "daughter of", "to": self.maya}], expected_revision=self.rev())
        approval = owner_word(self.core)
        self.yes = {**approval, "approval_sources": [s["source_id"] for s in approval["approval_sources"]]}
        self.file = self.core.capture_file(operation_id="op-file", content=CARDS, filename="contacts.vcf",
                                           expected_revision=self.rev())["result"]["source_id"]
        self.patel = self.one("maya@example.invalid")
        alexes = self.core.resolve_entity("Jordan Fixture")["candidates"]
        self.alex1, self.alex2 = sorted(a["entity_id"] for a in alexes)

    def rev(self):
        return self.core.discover()["revision"]

    def entity(self, op, label, **extra):
        return self.core.capture_entity(operation_id=op, label=label, sources=[self.note],
                                        expected_revision=self.rev(), **extra)["result"]["entity_id"]

    def one(self, query):
        found = self.core.resolve_entity(query)["candidates"]
        if "@" in query:
            found = [c for c in found if "key" in c["reasons"]]
        self.assertEqual(len(found), 1, found)
        return found[0]["entity_id"]

    def confirm(self, op, entity_id, other_id, answer):
        return self.core.confirm_identity(operation_id=op, expected_revision=self.rev(), basis="the user said so",
                                          **self.yes,
                                          answers=[{"entity_id": entity_id, "other_id": other_id, "answer": answer}])

    def pair(self, a, b):
        return sorted((a, b))


class QuestionTests(Base):
    def test_open_questions_are_listed_both_ways_and_marked_in_reads(self):
        found = self.core.identity_questions(status="open")
        pairs = [self.pair(q["entity_id"], q["other_id"]) for q in found["questions"]]
        self.assertIn(self.pair(self.maya, self.patel), pairs)
        self.assertIn(self.pair(self.alex1, self.alex2), pairs)
        maya_q = next(q for q in found["questions"] if self.maya in (q["entity_id"], q["other_id"]))
        self.assertNotIn("entity_id", maya_q["a"])  # the judge's view carries no IDs
        self.assertEqual(self.core.identity_questions(entity_id=self.maya, status="all")["total"], 1)
        result = self.core.get_context("Maya")
        views = {m["entity_id"]: m for m in result["matches"] if m.get("kind") == "entity"}
        self.assertEqual(views[self.maya]["open_identity"][0]["entity_id"], self.patel)
        self.assertEqual(views[self.patel]["open_identity"][0]["entity_id"], self.maya)
        self.assertIn("confirm_identity", result["identity_note"])
        self.assertNotIn("identity_note", self.core.get_context("Lily"))


class ConfirmTests(Base):
    def test_same_merges_with_both_ids_still_working(self):
        out = self.confirm("op-c1", self.maya, self.patel, "same")["result"]["answers"][0]
        self.assertEqual((out["entity_id"], out["status"]), (self.maya, "merged"))
        found = self.core.resolve_entity("Maya")
        self.assertEqual([c["entity_id"] for c in found["candidates"]], [self.maya])
        self.assertEqual(found["candidates"][0]["merged_from"], [self.patel])
        self.assertEqual(self.one("maya@example.invalid"), self.maya)
        view = self.core.get_context(self.patel, domain="entities")["matches"][0]
        self.assertEqual(view["entity_id"], self.maya)
        self.assertIn("Maya Patel", view["aliases"])
        self.assertIn("BDAY:1990-04-12", view["evidence"][0]["text"])
        self.assertEqual(view["related"][0]["label"], "Lily")
        self.assertNotIn("open_identity", view)
        # A client holding the old handle can still link facts to it.
        self.core.capture_observation(operation_id="op-obs2", domain="people", subject="Maya", text="Maya runs.",
                                      sources=[self.note], entities=[self.patel], expected_revision=self.rev())
        texts = [f["text"] for f in self.core.get_context(self.maya, domain="entities")["matches"][0]["facts"]]
        self.assertIn("Maya runs.", texts)
        lily = self.core.get_context(self.lily, domain="entities")["matches"][0]
        self.assertEqual(lily["related"][0]["entity_id"], self.maya)

    def test_different_closes_the_question(self):
        self.confirm("op-c2", self.alex1, self.alex2, "different")
        pairs = [self.pair(q["entity_id"], q["other_id"]) for q in self.core.identity_questions(status="all")["questions"]]
        self.assertNotIn(self.pair(self.alex1, self.alex2), pairs)
        self.assertEqual(len(self.core.resolve_entity("Jordan Fixture")["candidates"]), 2)

    def test_retry_has_one_effect_and_merged_cannot_be_split(self):
        first = self.confirm("op-c3", self.maya, self.patel, "same")
        self.assertEqual(self.confirm("op-c3", self.maya, self.patel, "same"), first)
        with self.assertRaisesRegex(ValueError, "already merged"):
            self.confirm("op-c4", self.maya, self.patel, "different")
        with self.assertRaisesRegex(ValueError, "Unknown entity"):
            self.confirm("op-c5", self.maya, "ent-0000000000000000", "same")

    def test_user_same_overrides_an_earlier_different(self):
        self.confirm("op-c6", self.alex1, self.alex2, "different")
        self.confirm("op-c7", self.alex1, self.alex2, "same")
        self.assertEqual(len(self.core.resolve_entity("Jordan Fixture")["candidates"]), 1)


class JudgementTests(Base):
    def judge(self, name, decisions, op="op-j"):
        pending = {tuple(p["pair"]): p for p in self.core.pending_identity(name)["pairs"]}
        judgements = [{"pair": list(pair), "fingerprint": pending[pair]["fingerprint"], "decision": d,
                       "confidence": 0.9, "evidence": "test"} for pair, d in decisions]
        return self.core.record_identity_judgements(operation_id=op, judge=name, judgements=judgements,
                                                    expected_revision=self.rev())["result"]

    def test_agreeing_different_settles_and_same_only_proposes(self):
        alex = tuple(self.pair(self.alex1, self.alex2))
        maya = tuple(self.pair(self.maya, self.patel))
        out = self.judge("sonnet", [(alex, "different"), (alex, "different"), (maya, "same"), (maya, "same")])
        self.assertEqual((out["settled_different"], out["proposed_same"]), ([list(alex)], [list(maya)]))
        proposed = self.core.identity_questions()["questions"]
        self.assertEqual([self.pair(q["entity_id"], q["other_id"]) for q in proposed], [list(maya)])
        self.assertEqual(proposed[0]["judgements"][0]["decision"], "same")
        self.assertEqual(len(self.core.resolve_entity("Maya")["candidates"]), 2)  # never merged by a judge
        self.assertEqual(self.core.pending_identity("sonnet")["pairs"], [])

    def test_one_judgement_is_not_enough_and_disagreement_is_unsure(self):
        alex = tuple(self.pair(self.alex1, self.alex2))
        out = self.judge("haiku", [(alex, "different")])
        self.assertEqual(out["settled_different"], [])
        needed = {tuple(p["pair"]): p["needed"] for p in self.core.pending_identity("haiku")["pairs"]}
        self.assertEqual(needed[alex], 1)
        out = self.judge("haiku", [(alex, "same")], op="op-j2")
        self.assertEqual(out["unsure"], [list(alex)])
        self.assertEqual(self.core.identity_questions(status="unsure")["total"], 1)

    def test_changed_handles_make_a_judgement_stale(self):
        maya = tuple(self.pair(self.maya, self.patel))
        pending = {tuple(p["pair"]): p for p in self.core.pending_identity("sonnet")["pairs"]}
        self.core.capture_observation(operation_id="op-new", domain="people", subject="Maya", text="Maya moved.",
                                      sources=[self.note], entities=[self.maya], expected_revision=self.rev())
        out = self.core.record_identity_judgements(
            operation_id="op-j3", judge="sonnet", expected_revision=self.rev(),
            judgements=[{"pair": list(maya), "fingerprint": pending[maya]["fingerprint"], "decision": "same"}])
        self.assertEqual(out["result"]["recorded"], 0)
        self.assertIn("stale", out["result"]["skipped"][0]["reason"])

    def test_worker_pass_with_rules_and_a_model(self):
        report = reconcile.run(self.core, "rules")
        # Maya and Maya Patel share no key, so rules leave every pair for a model.
        self.assertEqual(report["judgements"], 0)

        def fake(pair):
            births = {e for side in (pair["a"], pair["b"]) for text in side["evidence"] for e in text.splitlines()
                      if e.startswith("BDAY")}
            return {"decision": "different" if len(births) == 2 else "unsure", "confidence": 0.8, "evidence": "x"}
        report = reconcile.run(self.core, "sonnet", decide=fake)
        self.assertEqual(report["settled_different"], [self.pair(self.alex1, self.alex2)])
        self.assertEqual(report["unsure"], [self.pair(self.maya, self.patel)])
        self.assertEqual(reconcile.run(self.core, "sonnet", decide=fake)["pending"], 0)

    def test_shared_key_same_is_proposed_after_one_rules_judgement(self):
        twin = self.entity("op-twin", "M. Patel", keys=["email:MAYA@example.invalid"])
        report = reconcile.run(self.core, "rules")
        self.assertIn(self.pair(twin, self.patel), report["proposed_same"])


class WithdrawTests(Base):
    def test_withdrawing_the_file_unmerges_its_details_and_purges_decisions(self):
        self.confirm("op-c8", self.maya, self.patel, "same")
        alex = self.pair(self.alex1, self.alex2)
        fp = {tuple(p["pair"]): p["fingerprint"] for p in self.core.pending_identity("sonnet")["pairs"]}[tuple(alex)]
        self.core.record_identity_judgements(
            operation_id="op-j4", judge="sonnet", expected_revision=self.rev(),
            judgements=[{"pair": alex, "fingerprint": fp, "decision": "unsure", "evidence": "jordan.a@example.invalid"}])
        out = self.core.withdraw_input(operation_id="op-w", source_id=self.file, reason="user asked",
                                       expected_revision=self.rev())["result"]
        self.assertEqual(len(out["dependents"]["entities"]), 3)
        found = self.core.resolve_entity("Maya")
        self.assertEqual([c["entity_id"] for c in found["candidates"]], [self.maya])
        self.assertEqual(found["candidates"][0]["keys"], [])
        self.assertNotIn("merged_from", found["candidates"][0])
        self.assertEqual(self.core.identity_questions(status="all")["total"], 0)
        self.assertTrue(self.core.store.purge_withdrawn()["verified_absent"])
        history = git(self.root, "log", "-p", "refs/heads/gizmo-core-state")
        for text in ("maya@example.invalid", "jordan.a@example.invalid", "1990-04-12"):
            self.assertNotIn(text, history)

    def test_a_handle_merged_into_a_withdrawn_one_survives(self):
        self.confirm("op-c9", self.patel, self.maya, "same")  # the file's handle is the survivor
        self.core.withdraw_input(operation_id="op-w2", source_id=self.file, reason="user asked",
                                 expected_revision=self.rev())
        self.assertEqual(self.one("Maya"), self.maya)
        view = self.core.get_context(self.maya, domain="entities")["matches"][0]
        self.assertEqual(view["related"][0]["label"], "Lily")


class GatewayTests(unittest.TestCase):
    def test_tools(self):
        self.assertIn("identity_questions", gateway.READS)
        self.assertIn("only record what the user said", gateway.DESCRIPTIONS["confirm_identity"].casefold())
        for internal in ("pending_identity", "record_identity_judgements"):
            self.assertNotIn(internal, gateway.DESCRIPTIONS)

    def test_parse(self):
        self.assertEqual(reconcile.parse('ok {"decision": "same", "confidence": 3}')["confidence"], 1.0)
        self.assertIsNone(reconcile.parse('{"decision": "merge"}'))
        self.assertIsNone(reconcile.parse("no"))
        self.assertEqual(entity_domain.REPEATS, 2)


if __name__ == "__main__":
    unittest.main()
