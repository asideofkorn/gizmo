"""Local pull-based work coordination on the Core Git/files adapter."""
import copy
from hashlib import sha256
import json
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict
from store import Conflict
from work_store import WorkStore


class Extraction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str
    revision: str
    excerpt: str


SPEC = {
    "type": "synthetic-call-extraction", "version": 1,
    "instructions": "Extract one customer statement verbatim from the bound synthetic call.",
    "acceptance": "Reference the bound source and revision and quote a nonempty customer statement.",
    "output_schema": Extraction.model_json_schema(), "disposition": "awaiting_review",
}
LEASE_SECONDS = 300


class Unavailable(ValueError):
    """Another worker owns the offered work, or it has already advanced."""


def required(*values):
    if any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("A nonempty identifier or text value is required.")


class Coordinator:
    def __init__(self, root: Path, worker: str, *, clock=time.time):
        required(worker)
        from backend import open_store
        self.store = open_store(root, "work", role="proposer")
        self.worker = worker
        self.clock = clock
        if getattr(self.store, "is_postgres", False):
            self.store.clock = clock

    def enqueue(self, work_id, source_id, revision, text):
        """Operator-only trigger; each work ID binds immutable input and spec."""
        required(work_id, source_id, revision, text)
        source = {"source_id": source_id, "revision": revision, "text": text}
        def apply(state, base):
            jobs = state.setdefault("work_items", {})
            if work_id in jobs:
                raise ValueError("Work ID already assigned.")
            jobs[work_id] = {"spec": copy.deepcopy(SPEC), "source": source, "base_revision": base,
                             "status": "ready", "attempt": 0, "checkpoint": None}
            return {"work_id": work_id, "status": "ready"}
        return self.store.transact("work/enqueue/" + work_id, source, None, apply)

    def _eligible(self, job):
        return job["status"] == "ready" or (job["status"] == "claimed" and job["expires_at"] <= self.clock())

    def list_work(self) -> dict[str, Any]:
        """List eligible work IDs and types in this local workspace."""
        revision, state = self.store.read()
        return {"revision": revision, "eligible": [
            {"work_id": key, "type": job["spec"]["type"]} for key, job in state.get("work_items", {}).items()
            if self._eligible(job)]}

    def _mutate(self, method, op, work_id, args, fn):
        required(op, work_id)
        def apply(state, base):
            job = state.get("work_items", {}).get(work_id)
            if job is None:
                raise ValueError("Unknown work ID.")
            fn(job)
            return {k: job[k] for k in ("status", "attempt")} | {"work_id": work_id}
        key = sha256(json.dumps([self.worker, op]).encode()).hexdigest()
        return self.store.transact("work/request/" + key,
                                   {"method": method, "work_id": work_id, **args}, None, apply)

    def _owned(self, job, attempt):
        if (job["status"] != "claimed" or job["worker"] != self.worker or job["attempt"] != attempt
                or self.clock() >= job["expires_at"]):
            raise ValueError("Claim lost, expired or belongs to another worker.")

    def claim_work(self, operation_id: str, work_id: str) -> dict[str, Any]:
        """Claim eligible work. The returned attempt fences all later updates."""
        def claim(job):
            if not self._eligible(job):
                raise Unavailable("Work is unavailable.")
            job.update(status="claimed", worker=self.worker, attempt=job["attempt"] + 1,
                       expires_at=self.clock() + LEASE_SECONDS)
        return self._mutate("claim", operation_id, work_id, {}, claim)

    def get_work_context(self, work_id: str, attempt: int) -> dict[str, Any]:
        """Load the claimed work's pinned contract, evidence and most recent checkpoint."""
        _, state = self.store.read()
        job = state.get("work_items", {}).get(work_id)
        if job is None:
            raise ValueError("Unknown work ID.")
        self._owned(job, attempt)
        return {key: job[key] for key in ("spec", "source", "base_revision", "checkpoint", "expires_at")}

    def checkpoint_work(self, operation_id: str, work_id: str, attempt: int, progress: str) -> dict[str, Any]:
        """Persist a resume note and renew the current lease."""
        required(progress)
        def checkpoint(job):
            self._owned(job, attempt)
            job.update(checkpoint=progress, expires_at=self.clock() + LEASE_SECONDS)
        return self._mutate("checkpoint", operation_id, work_id, {"attempt": attempt, "progress": progress}, checkpoint)

    def submit_result(self, operation_id: str, work_id: str, attempt: int, result: Extraction) -> dict[str, Any]:
        """Validate a sourced extraction and route it to review."""
        output = result.model_dump()
        def submit(job):
            self._owned(job, attempt)
            source = job["source"]
            if job["spec"]["type"] != "synthetic-call-extraction" or job["spec"]["version"] != 1:
                raise ValueError("Unsupported pinned work specification.")
            statements = [line.removeprefix("Customer:").strip() for line in source["text"].splitlines()
                          if line.startswith("Customer:")]
            if (source["source_id"] != result.source_id or source["revision"] != result.revision
                    or not result.excerpt.strip() or result.excerpt not in statements):
                raise ValueError("Result must cite a complete customer statement from the pinned source.")
            job.update(status="awaiting_review", result=output)
        return self._mutate("submit", operation_id, work_id, {"attempt": attempt, "result": output}, submit)

    def report_blocker(self, operation_id: str, work_id: str, attempt: int, reason: str,
                       recovery_condition: str) -> dict[str, Any]:
        """Persist why a job cannot proceed and what would unblock it."""
        required(reason, recovery_condition)
        def block(job):
            self._owned(job, attempt)
            job.update(status="blocked", reason=reason, recovery_condition=recovery_condition)
        return self._mutate("block", operation_id, work_id, {"attempt": attempt, "reason": reason,
                            "recovery_condition": recovery_condition}, block)


def run_once(worker):
    """Process at most one synthetic job; suitable for a local unattended invocation."""
    jobs = worker.list_work()["eligible"]
    if not jobs:
        return None
    work_id = jobs[0]["work_id"]
    try:
        attempt = worker.claim_work(str(uuid4()), work_id)["result"]["attempt"]
    except Unavailable:
        return None
    except Conflict:
        # A competing claim may have won the ref CAS. Propagate unexpected
        # publication failures when this offer remains available to run.
        _, state = worker.store.read()
        if worker._eligible(state["work_items"][work_id]):
            raise
        return None
    source = worker.get_work_context(work_id, attempt)["source"]
    for line in source["text"].splitlines():
        if line.startswith("Customer:") and line[9:].strip():
            result = Extraction(source_id=source["source_id"], revision=source["revision"], excerpt=line[9:].strip())
            return worker.submit_result(str(uuid4()), work_id, attempt, result)
    return worker.report_blocker(str(uuid4()), work_id, attempt, "Missing customer statement", "Supply a revised source")
