"""Fictional leased identity judgments and cross-store crash recovery."""
import copy
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core import Core
from evolution import Evolution
import evolution_identity
import evolution_worker
from store import Conflict


class IdentityEvolutionTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name); (self.root / ".gizmo-workspace").touch()
        for args in (("init","-q"),("add","."),("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","seed")):
            subprocess.run(["git","-C",str(self.root),*args],check=True,capture_output=True)
        self.core = Core(self.root,writable=True)
        saved = self.core.capture_input(operation_id="input",title="Fictional identities",input_type="observation",
            content="Two fictional contact cards use the same name. Their records require reconciliation.",
            author="Fixture source",captured="2026-12-03",coverage="full",tags=["fixture"],expected_revision=self.core.discover()["revision"])
        self.source = saved["result"]["source_id"]
        self.ids = []
        for index in range(2):
            row = self.core.capture_entity(f"entity-{index}","Casey Example",[self.source],self.core.discover()["revision"],
                                            kind="person",keys=[f"email:casey{index}@example.invalid"])
            self.ids.append(row["result"]["entity_id"])
        self.tick = [100.0]
        self.owner = Evolution(self.root,writable=True,can_execute=True,clock=lambda:self.tick[0])
        self.worker = Evolution(self.root,writable=True,worker_id="worker-a",clock=lambda:self.tick[0])

    def enqueue(self,judge="codex"):
        out = self.owner.enqueue_identity_reconciliation("enqueue",self.owner.discover_evolution()["revision"],judge=judge)
        return out["result"]["work_ids"][0]

    def accept(self,work_id,decision="same"):
        attempt = self.worker.claim_evolution_work("claim",work_id)["result"]["attempt"]
        ctx = self.worker.get_evolution_work(work_id,attempt)
        rows = [{"pair":ctx["inputs"]["pair"],"fingerprint":ctx["inputs"]["fingerprint"],
                 "decision":decision,"confidence":0.8,"evidence":"Fictional test judgment."}
                for _ in range(ctx["inputs"]["needed"])]
        return self.worker.submit_evolution_result("submit",work_id,attempt,{"judgements":rows})

    def test_same_outbox_applies_as_proposal_never_merges(self):
        work_id = self.enqueue(); self.accept(work_id)
        before = self.core.identity_questions(status="all")["questions"][0]
        self.assertEqual(before["status"],"open")
        effect = self.worker.apply_identity_results("apply",work_id)["result"]["effect"]
        self.assertEqual(effect["result"]["recorded"],2)
        self.assertEqual(self.core.identity_questions(status="proposed")["total"],1)
        self.assertEqual(len(self.core.resolve_entity("Casey Example")["candidates"]),2)

    def test_different_preserves_existing_distinct_policy(self):
        work_id = self.enqueue(); self.accept(work_id,"different")
        effect = self.worker.apply_identity_results("apply",work_id)["result"]["effect"]
        self.assertEqual(len(effect["result"]["settled_different"]),1)
        self.assertEqual(self.core.identity_questions(status="all")["total"],0)
        self.assertEqual(len(self.core.resolve_entity("Casey Example")["candidates"]),2)

    def test_lost_ack_after_core_effect_recovers_original_receipt_once(self):
        work_id = self.enqueue(); self.accept(work_id)
        with patch.object(self.worker,"_write",side_effect=Conflict("lost completion acknowledgment")):
            with self.assertRaises(Conflict):self.worker.apply_identity_results("apply",work_id)
        _, state = self.core.store.read(); self.assertEqual(len(state["identity_judgements"]),2)
        other = Evolution(self.root,writable=True,worker_id="worker-b",clock=lambda:self.tick[0])
        completed = other.apply_identity_results("recover",work_id)
        again = other.apply_identity_results("recover",work_id)
        self.assertEqual(completed,again)
        _, state = self.core.store.read(); self.assertEqual(len(state["identity_judgements"]),2)
        self.assertEqual(other.list_evolution_work()["awaiting_apply"],[])

    def test_expired_unaccepted_lease_cannot_mutate_core(self):
        work_id = self.enqueue()
        attempt = self.worker.claim_evolution_work("claim",work_id)["result"]["attempt"]
        ctx = self.worker.get_evolution_work(work_id,attempt)
        row = {"pair":ctx["inputs"]["pair"],"fingerprint":ctx["inputs"]["fingerprint"],
               "decision":"different","confidence":0.9,"evidence":"late test"}
        self.tick[0] += 301
        with self.assertRaises(ValueError):
            self.worker.submit_evolution_result("late",work_id,attempt,{"judgements":[row,row]})
        with self.assertRaises(ValueError):self.worker.apply_identity_results("apply",work_id)
        _, state = self.core.store.read(); self.assertEqual(state.get("identity_judgements",{}),{})

    def test_changed_core_evidence_skips_accepted_outbox(self):
        work_id = self.enqueue(); self.accept(work_id,"different")
        self.core.capture_observation("new-fact","people","Casey Example","New fictional distinguishing fact.",
            [self.source],self.core.discover()["revision"],entities=[self.ids[0]])
        effect = self.worker.apply_identity_results("apply",work_id)["result"]["effect"]
        self.assertEqual(effect["disposition"],"stale")
        result = effect["result"]
        self.assertEqual(result["recorded"],0)
        self.assertEqual(len(result["skipped"]),2)
        self.assertEqual(self.core.identity_questions(status="all")["total"],1)

    def test_runner_drains_accepted_outbox_without_reasoning_or_lease(self):
        work_id = self.enqueue(); self.accept(work_id)
        self.tick[0] += 301
        result = evolution_worker.run(self.worker,handler=lambda *_a,**_k:self.fail("reasoning rerun"),max_jobs=2)
        self.assertEqual(result["applied"],1)
        self.assertEqual(result["submitted"],0)
        self.assertEqual(result["stop_reason"],"idle")

    def test_binding_tamper_rejected_and_context_bodies_not_persisted(self):
        work_id = self.enqueue()
        attempt = self.worker.claim_evolution_work("claim",work_id)["result"]["attempt"]
        ctx = self.worker.get_evolution_work(work_id,attempt)
        self.assertIn("pair_evidence",ctx["inputs"])
        row = {"pair":["unknown","other"],"fingerprint":ctx["inputs"]["fingerprint"],
               "decision":"same","confidence":0.9,"evidence":"unknown pair"}
        with self.assertRaises(ValueError):
            self.worker.submit_evolution_result("tamper",work_id,attempt,{"judgements":[row,row]})
        _, state = self.worker.store.read()
        self.assertNotIn("pair_evidence",state["jobs"][work_id]["inputs"])
        self.assertNotIn("identity_outbox",state["jobs"][work_id])

    def test_native_identity_uses_independent_invocations_and_no_model_override(self):
        work_id = self.enqueue()
        attempt = self.worker.claim_evolution_work("claim",work_id)["result"]["attempt"]
        ctx = self.worker.get_evolution_work(work_id,attempt)
        calls = []
        agent = evolution_worker.NativeAgent("codex")
        def single(context,*,timeout):
            calls.append(copy.deepcopy(context))
            agent.last_call = {"client":"codex","model":None}
            return {"decision":"unsure","confidence":0.2,"evidence":"Insufficient fictional evidence."}
        with patch.object(agent,"_reason",side_effect=single):
            result = agent(ctx,timeout=60)
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1])
        self.assertEqual(len(result["judgements"]),2)
        self.assertTrue(all(j["fingerprint"]==ctx["inputs"]["fingerprint"] for j in result["judgements"]))

    def test_worker_cannot_label_a_model_guess_as_deterministic_rules(self):
        work_id = self.enqueue("rules")
        with self.assertRaises(ValueError):self.accept(work_id,"same")

    def test_rules_assignment_runs_without_spawning_a_client(self):
        self.enqueue("rules")
        with patch.object(evolution_worker,"_execute",side_effect=AssertionError("Unexpected model invocation")):
            report = evolution_worker.run(self.worker,client="codex",max_jobs=3,wall_clock=lambda:self.tick[0])
        self.assertEqual(report["submitted"],1)
        self.assertEqual(report["applied"],1)
        self.assertEqual(self.core.identity_questions(status="unsure")["total"],1)


if __name__ == "__main__":unittest.main()
