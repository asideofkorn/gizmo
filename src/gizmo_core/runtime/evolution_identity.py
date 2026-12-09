"""Leased identity judgments with an immutable, replayable Core-effect outbox.

The fenced evolution submission accepts judgments before this adapter can apply
them. Applying a durable outbox is independent of the expired reasoning lease;
an unaccepted or stale attempt can never call the Core mutation through here.
Core's existing fingerprint check and merge policy remain authoritative.
"""
import copy
import hashlib
import json
import math

from core import Core
from store import Conflict


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def rule_judgment(pair):
    from reconcile import rules
    return rules(pair) or {"decision":"unsure", "confidence":0.0,
                           "evidence":"No shared identity key; rules cannot resolve this pair."}


def _core_reader(evolution):
    """Read through the worker's own source principal, never an implicit reader role."""
    core = Core(evolution.store.root)
    core.store = evolution.core_store
    return core


def enqueue(evolution, operation_id, expected_revision, judge="rules", repeats=2, limit=50):
    if evolution.worker_id:
        raise PermissionError("Workers cannot create their own identity assignments.")
    if judge not in ("rules", "codex", "claude"):
        raise ValueError("Choose rules, codex or claude; model identity remains unknown until observed.")
    if isinstance(repeats, bool) or not isinstance(repeats, int) or not 1 <= repeats <= 3:
        raise ValueError("Use 1–3 repeated judgments.")
    if judge != "rules" and repeats < 2:
        raise ValueError("Native identity reconciliation requires at least two independent attempts.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError("Use a pair limit between 1 and 50.")
    count = 1 if judge == "rules" else repeats
    payload = {"method":"enqueue_identity", "judge":judge, "repeats":count, "limit":limit}
    def apply(state, _):
        pending = _core_reader(evolution).pending_identity(judge, count)["pairs"]
        jobs = []
        for pair in pending[:limit]:
            bindings = {"judge":judge, "pair":pair["pair"], "fingerprint":pair["fingerprint"],
                        "needed":pair["needed"], "repeats":count}
            if judge == "rules":
                bindings["rule_result"] = rule_judgment(pair)
            jobs.append(evolution._job(state, "identity-reconcile", "identity", bindings, _digest(bindings)))
        return {"work_ids":jobs, "pending_pairs":len(pending), "enqueued_pairs":len(jobs)}
    return evolution._write(operation_id, payload, expected_revision, apply)


def context(evolution, job):
    """Retrieve current originals; never persist the full pair views in a job."""
    bindings = copy.deepcopy(job["inputs"])
    pending = _core_reader(evolution).pending_identity(bindings["judge"], bindings["repeats"])["pairs"]
    pair = next((p for p in pending if p["pair"] == bindings["pair"]
                 and p["fingerprint"] == bindings["fingerprint"] and p["needed"] == bindings["needed"]), None)
    bindings.update(pair_evidence=pair, source_status="available" if pair else "stale_or_resolved")
    result = {key:copy.deepcopy(job[key]) for key in ("work_id","type","spec","checkpoint","expires_at")} | {"inputs":bindings}
    if pair is None:
        # Checkpoints can contain previously inspected evidence. Source loss
        # therefore withholds those notes along with the current pair body.
        result['checkpoint'] = None
        result['inputs'].pop('rule_result', None)
    return result


def accept_result(state, job, result):
    """Called only inside the engine's fenced atomic submission transaction."""
    if set(result) != {"judgements"} or not isinstance(result["judgements"], list):
        raise ValueError("Identity result must contain only a judgments list.")
    bindings = job["inputs"]
    rows = result["judgements"]
    if len(rows) != bindings["needed"]:
        raise ValueError("Submit the exact number of independent judgments requested.")
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"pair","fingerprint","decision","confidence","evidence"}:
            raise ValueError("Identity judgment has unexpected fields.")
        if row["pair"] != bindings["pair"] or row["fingerprint"] != bindings["fingerprint"]:
            raise ValueError("Identity result must match the pinned pair and fingerprint.")
        if row["decision"] not in ("same","different","unsure"):
            raise ValueError("Identity decision must be same, different or unsure.")
        score = row["confidence"]
        if isinstance(score, bool) or not isinstance(score, (float,int)) or not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError("Identity confidence must be finite and between zero and one.")
        if not isinstance(row["evidence"], str) or not row["evidence"].strip() or len(row["evidence"]) > 500:
            raise ValueError("Provide bounded evidence or an explicit reason for uncertainty.")
        if bindings["judge"] == "rules" and {k:row[k] for k in ("decision","confidence","evidence")} != bindings.get("rule_result"):
            raise ValueError("A rules assignment accepts only its pinned deterministic rule result.")
    if "identity_outbox" in job:
        raise ValueError("An accepted identity outbox is immutable.")
    operation_id = "evolution-identity-" + _digest([job["work_id"], bindings["judge"], rows])[:32]
    job["identity_outbox"] = {"operation_id":operation_id, "judge":bindings["judge"],
                              "judgements":copy.deepcopy(rows), "digest":_digest(rows)}
    return {"outbox_operation_id":operation_id, "disposition":"accepted_pending_application"}


def pending(evolution):
    _, state = evolution.store.read()
    return [job["work_id"] for job in state.get("jobs", {}).values()
            if job["type"] == "identity-reconcile" and job["status"] == "awaiting_apply"]


def apply_results(evolution, operation_id, work_id):
    if not evolution.writable or not evolution.worker_id:
        raise PermissionError("Applying an accepted identity result requires a configured worker.")
    _, state = evolution.store.read()
    job = state.get("jobs", {}).get(work_id)
    if not job or job["type"] != "identity-reconcile" or job["status"] not in ("awaiting_apply", "complete"):
        raise ValueError("Only an accepted identity outbox can be applied.")
    outbox = copy.deepcopy(job.get("identity_outbox"))
    if not outbox or outbox["digest"] != _digest(outbox["judgements"]):
        raise ValueError("Accepted identity result is missing or corrupted.")
    postgres = getattr(evolution.store, 'is_postgres', False)
    core = None if postgres else Core(evolution.store.root, writable=True)
    # Replaying this exact operation recovers its original receipt after a lost
    # acknowledgment, even if the effect itself changed current fingerprints.
    for _ in range(3):
        try:
            if postgres:
                # The adapter constructs the one permitted Core effect and
                # checks this exact accepted outbox under the publication lock.
                receipt = evolution.store.apply_identity_outbox(work_id, outbox)
            else:
                receipt = core.record_identity_judgements(outbox["operation_id"], outbox["judge"], outbox["judgements"],
                                                          core.discover()["revision"])
            break
        except Conflict:
            continue
    else:
        raise Conflict("Core kept changing; retry the accepted identity outbox later.")
    recorded = receipt["result"].get("recorded", 0)
    skipped = receipt["result"].get("skipped", [])
    disposition = "stale" if not recorded and skipped else "partial" if skipped else "applied"
    effect = {"operation_id":receipt["operation_id"], "revision":receipt["revision"],
              "disposition":disposition, "result":receipt["result"]}
    def complete(current, _):
        current_job = current.get("jobs", {}).get(work_id)
        if (not current_job or current_job.get("identity_outbox") != outbox
                or current_job["status"] not in ("awaiting_apply", "complete")):
            raise Conflict("Accepted identity outbox changed; inspect its history.")
        if current_job["status"] == "complete":
            return {"work_id":work_id,"status":"complete","effect":current_job["identity_effect"]}
        current_job.update(status="complete", identity_effect=effect)
        current_job["history"].append({"attempt":current_job["attempt"],"worker":evolution.worker_id,
                                       "status":"applied","core_operation_id":effect["operation_id"]})
        return {"work_id":work_id,"status":"complete","effect":effect}
    return evolution._write(operation_id, {"method":"apply_identity","work_id":work_id,"outbox_digest":outbox["digest"]},
                            None, complete, worker=True)
