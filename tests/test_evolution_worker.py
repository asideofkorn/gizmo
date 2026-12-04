"""Bounded evolution worker recovery and isolated native-adapter regressions."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import evolution_worker as worker


def context(kind="domain-draft"):
    return {"work_id": "job-1", "type": kind, "spec": {"type": kind, "version": 1,
            "instructions": "Propose a contract from pinned evidence.",
            "output_schema": {"type": "object"}}, "inputs": {"domain": "sample"},
            "checkpoint": None, "expires_at": time.time() + 300}


class FakeEvolution:
    def __init__(self, kinds=("domain-draft",)):
        self.jobs = {f"job-{i}": {"type": kind, "status": "ready", "attempt": 0}
                     for i, kind in enumerate(kinds, 1)}
        self.submitted, self.checkpoints, self.blocked = [], [], []
        self.reject = False

    def list_evolution_work(self):
        return {"eligible": [{"work_id": key, "type": row["type"]}
                             for key, row in self.jobs.items() if row["status"] == "ready"]}

    def claim_evolution_work(self, operation_id, work_id):
        row = self.jobs[work_id]
        row.update(status="claimed", attempt=row["attempt"] + 1)
        return {"result": {"work_id": work_id, "attempt": row["attempt"], "status": "claimed"}}

    def get_evolution_work(self, work_id, attempt):
        return {**context(self.jobs[work_id]["type"]), "work_id": work_id}

    def checkpoint_evolution_work(self, operation_id, work_id, attempt, progress):
        self.checkpoints.append(progress)
        return {"result": {"status": "claimed"}}

    def submit_evolution_result(self, operation_id, work_id, attempt, result):
        if self.reject:
            raise ValueError("stale attempt or evidence")
        self.jobs[work_id]["status"] = "awaiting_review"
        self.submitted.append(result)
        if self.jobs[work_id]["type"] == "domain-draft":
            self.jobs["evaluate-1"] = {"type": "domain-evaluate", "status": "ready", "attempt": 0}
        return {"result": {"status": "awaiting_review"}}

    def block_evolution_work(self, operation_id, work_id, attempt, reason):
        if self.reject:
            raise ValueError("claim expired")
        self.jobs[work_id]["status"] = "blocked"
        self.blocked.append(reason)
        return {"result": {"status": "blocked"}}


class WorkerTests(unittest.TestCase):
    def test_processes_newly_eligible_work_without_promotion(self):
        evo = FakeEvolution()
        seen = []
        def handle(ctx, *, timeout):
            seen.append(ctx["type"])
            return {"candidate_id": "candidate-1"} if ctx["type"] == "domain-evaluate" else {
                "contract": {"predicates": {}}, "rationale": "A declared gap"}
        report = worker.run(evo, handler=handle, max_jobs=3, total_seconds=30)
        self.assertEqual(seen, ["domain-draft", "domain-evaluate"])
        self.assertEqual(report["submitted"], 2)
        self.assertEqual(report["stop_reason"], "idle")
        self.assertEqual(len(evo.checkpoints), 2)
        self.assertTrue(all("evidence" not in note for note in evo.checkpoints))

    def test_failure_blocks_truthfully_and_does_not_retry_or_switch(self):
        evo = FakeEvolution()
        def unavailable(ctx, *, timeout):
            raise worker.AgentError("capacity")
        report = worker.run(evo, handler=unavailable, max_jobs=5)
        self.assertEqual(report["blocked"], 1)
        self.assertEqual(report["jobs"][0]["error"], "capacity")
        self.assertEqual(evo.submitted, [])
        self.assertEqual(evo.jobs["job-1"]["attempt"], 1)

    def test_rejected_submission_never_reports_success(self):
        evo = FakeEvolution(); evo.reject = True
        report = worker.run(evo, handler=lambda ctx, **kw: {}, max_jobs=1)
        self.assertEqual(report["submitted"], 0)
        self.assertEqual(report["jobs"][0]["status"], "rejected")

    def test_budget_prevents_claim_or_call(self):
        evo = FakeEvolution()
        ticks = iter([0, 31])
        report = worker.run(evo, handler=lambda *_a, **_k: self.fail("called"),
                            total_seconds=30, clock=lambda: next(ticks))
        self.assertEqual(report["stop_reason"], "time_budget")
        self.assertEqual(evo.jobs["job-1"]["attempt"], 0)

    def test_native_client_must_be_explicit_and_limits_validated(self):
        with self.assertRaises(ValueError):
            worker.run(FakeEvolution())
        for kwargs in ({"max_jobs": 0}, {"timeout": 0}, {"total_seconds": -1}):
            with self.assertRaises(ValueError):
                worker.run(FakeEvolution(), handler=lambda *_a, **_k: {}, **kwargs)

    def test_unknown_type_blocks_without_reasoning(self):
        evo = FakeEvolution(("run-arbitrary-code",))
        report = worker.run(evo, handler=lambda *_a, **_k: self.fail("called"))
        self.assertEqual(report["blocked"], 1)
        self.assertEqual(report["jobs"][0]["error"], "unsupported_spec")

    def test_future_or_wrong_kind_spec_versions_block_without_reasoning(self):
        for kind,version in (("domain-draft",4),("domain-draft",True),("claim-extract",2)):
            evo=FakeEvolution((kind,))
            ctx=context(kind);ctx['spec']['version']=version
            with patch.object(evo,'get_evolution_work',return_value=ctx):
                report=worker.run(evo,handler=lambda *_a,**_k:self.fail('called'))
            self.assertEqual(report['blocked'],1)
            self.assertEqual(report['jobs'][0]['error'],'unsupported_spec')


class AdapterTests(unittest.TestCase):
    def test_delayed_stdin_read_receives_large_unicode_payload_exactly_once(self):
        import hashlib
        payload=('snowman ☃ café 漢字 \n'*15000)
        encoded=payload.encode('utf-8');self.assertGreater(len(encoded),300000)
        program=('import sys,time,hashlib,json; time.sleep(.35); data=sys.stdin.buffer.read(); '
                 'print(json.dumps({"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}))')
        result=worker._execute([sys.executable,'-c',program],input=payload,cwd=Path.cwd(),env=os.environ.copy(),timeout=3)
        self.assertEqual(result.returncode,0)
        self.assertEqual(json.loads(result.stdout),{'bytes':len(encoded),'sha256':hashlib.sha256(encoded).hexdigest()})

    def test_input_spools_close_on_success_early_exit_and_timeout(self):
        original=worker.tempfile.TemporaryFile
        for program,timeout,expected in (('import sys; print(len(sys.stdin.buffer.read()))',3,0),
                                         ('import sys; sys.exit(7)',3,7),('import time; time.sleep(3)',.1,None)):
            spools=[]
            def tracked(*args,**kwargs):
                handle=original(*args,**kwargs);spools.append(handle);return handle
            with self.subTest(expected=expected),patch.object(worker.tempfile,'TemporaryFile',side_effect=tracked):
                if expected is None:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        worker._execute([sys.executable,'-c',program],input='x'*300000,cwd=Path.cwd(),env=os.environ.copy(),timeout=timeout)
                else:
                    result=worker._execute([sys.executable,'-c',program],input='x'*300000,cwd=Path.cwd(),env=os.environ.copy(),timeout=timeout)
                    self.assertEqual(result.returncode,expected)
                    if expected==0:self.assertEqual(result.stdout.strip(),'300000')
            self.assertEqual(len(spools),3);self.assertTrue(all(handle.closed for handle in spools))

    def test_oversized_input_is_rejected_before_starting_a_process(self):
        with patch.object(worker,'MAX_CONTEXT_BYTES',10),patch.object(worker.subprocess,'Popen',side_effect=AssertionError('Unexpected process')):
            with self.assertRaises(worker.AgentError) as error:
                worker._execute(['unused'],input='é'*6,cwd=Path.cwd(),env=os.environ.copy(),timeout=1)
        self.assertEqual(error.exception.code,'context_limit')

    def test_process_output_is_bounded_before_reading_into_memory(self):
        with patch.object(worker, "MAX_TRACE_BYTES", 1024):
            with self.assertRaises(worker.AgentError) as error:
                worker._execute([sys.executable, "-c", "print('x' * 2048)"], input="",
                                cwd=Path.cwd(), env=os.environ.copy(), timeout=3)
        self.assertEqual(error.exception.code, "output_limit")
        self.assertTrue(error.exception.diagnostics["trace_truncated"])
        self.assertLessEqual(error.exception.diagnostics["trace_bytes_inspected"],1024)

    def test_timeout_diagnostics_are_content_free_and_preserve_failure_timing(self):
        secret='PRIVATE_SENTINEL'
        programs=[('import time; time.sleep(3)',0,None),
                  ('import time; print(\'{"type":"item.started","item":{"id":"PRIVATE_SENTINEL"}}\',flush=True); time.sleep(3)',1,None),
                  ('import time; print(\'{"type":"error","message":"rate limit PRIVATE_SENTINEL"}\',flush=True); print("broken PRIVATE_SENTINEL",flush=True); time.sleep(3)',1,'capacity')]
        for program,count,category in programs:
            with self.subTest(count=count,category=category),self.assertRaises(subprocess.TimeoutExpired) as error:
                worker._execute([sys.executable,'-c',program],input='',cwd=Path.cwd(),env=os.environ.copy(),timeout=.3)
            diagnostics=error.exception.diagnostics
            self.assertEqual(diagnostics['parsed_events'],count)
            self.assertEqual(diagnostics['provider_error_category'],category)
            self.assertNotIn(secret,json.dumps(diagnostics))
            self.assertGreaterEqual(diagnostics['elapsed_seconds'],.29)
            self.assertEqual(diagnostics['stop_reason'],'timeout')
            agent=worker.NativeAgent('codex')
            with patch.object(worker,'_execute',side_effect=error.exception),self.assertRaises(worker.AgentError) as blocked:
                agent(context(),timeout=.3)
            self.assertEqual(blocked.exception.code,'timeout')
            self.assertEqual(agent.last_call['diagnostics'],diagnostics)
            self.assertIn('elapsed_seconds',agent.last_call)
            self.assertEqual(agent.last_call['failure_category'],'timeout')

    def test_diagnostic_failure_cannot_mask_original_timeout(self):
        with patch.object(worker,'_failure_diagnostics',side_effect=RecursionError('PRIVATE_SENTINEL')):
            with self.assertRaises(subprocess.TimeoutExpired) as error:
                worker._execute([sys.executable,'-c','import time; time.sleep(3)'],input='',cwd=Path.cwd(),env=os.environ.copy(),timeout=.1)
        self.assertEqual(error.exception.diagnostics,{'schema_version':1,'stop_reason':'timeout','summary_unavailable':True})

    def test_timeout_stops_descendants_and_never_accepts_partial_answer(self):
        with TemporaryDirectory() as directory:
            marker=Path(directory)/'descendant-finished'
            child='import time; from pathlib import Path; time.sleep(.7); Path('+repr(str(marker))+').write_text("unexpected")'
            parent='import subprocess,sys,time; subprocess.Popen([sys.executable,"-c",'+repr(child)+']); print(\'{"type":"item.completed"}\',flush=True); time.sleep(3)'
            with self.assertRaises(subprocess.TimeoutExpired):
                worker._execute([sys.executable,'-c',parent],input='',cwd=Path(directory),env=os.environ.copy(),timeout=.3)
            time.sleep(.6)
            self.assertFalse(marker.exists())

    def test_diagnostic_event_names_are_whitelisted_and_size_bounded(self):
        import tempfile
        with tempfile.TemporaryFile() as out,tempfile.TemporaryFile() as err:
            out.write(b'{"type":"PRIVATE_SENTINEL"}\n{"type":[]}\n')
            err.write(b'PRIVATE_SENTINEL')
            now=time.monotonic()
            result=worker._failure_diagnostics(out,err,started=now,last_growth=now,timeout=1,reason='timeout')
        self.assertEqual(result['event_kinds'],{'other':2})
        self.assertNotIn('PRIVATE_SENTINEL',json.dumps(result))

    def invoke(self, client, result, *, stderr="", code=0, events=None):
        seen = {}
        def process(args, **kwargs):
            seen.update(args=args, **kwargs)
            if client == "codex":
                Path(args[args.index("-o") + 1]).write_text(result)
                stdout = "\n".join(json.dumps(e) for e in (events or [{"type": "turn.completed", "usage": {}}]))
            else:
                stdout = "\n".join(json.dumps(e) for e in (events or [
                    {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "model": "observed-model"},
                    {"type": "result", "subtype": "success", "is_error": False, "result": result}]))
            return subprocess.CompletedProcess(args, code, stdout, stderr)
        with patch.object(worker, "_execute", side_effect=process):
            value = worker.NativeAgent(client)(context(), timeout=10)
        return value, seen

    def test_codex_no_tools_model_override_or_source_in_argv(self):
        value, seen = self.invoke("codex", '{"contract":{},"rationale":"test"}')
        self.assertEqual(value["rationale"], "test")
        args = seen["args"]
        self.assertIn("--ignore-user-config", args)
        self.assertIn("--ignore-rules", args)
        self.assertIn("--ephemeral", args)
        self.assertIn("shell_tool", args)
        self.assertIn('mcp_servers={}', args)
        self.assertNotIn("--model", args)
        self.assertNotIn("Propose a contract", " ".join(args))
        self.assertEqual(seen["timeout"], 10)

    def test_claude_no_mcp_or_tools_and_original_context_in_stdin(self):
        value, seen = self.invoke("claude", '{"candidate_id":"candidate-1"}')
        self.assertEqual(value["candidate_id"], "candidate-1")
        args = seen["args"]
        self.assertIn("--strict-mcp-config", args)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", args)
        self.assertNotIn("--model", args)
        self.assertIn('"inputs"', seen["input"])

    def test_bad_json_and_nonobject_are_rejected(self):
        for text in ("```json\n{}\n```", "[]", '{"x":NaN}', '{"x":1,"x":2}'):
            with self.subTest(text=text), self.assertRaises(worker.AgentError) as error:
                self.invoke("codex", text)
            self.assertEqual(error.exception.code, "invalid_output")

    def test_capacity_is_identified_without_leaking_provider_output(self):
        with self.assertRaises(worker.AgentError) as error:
            self.invoke("codex", "{}", code=1, stderr="model at capacity; PRIVATE SOURCE TEXT")
        self.assertEqual(error.exception.code, "capacity")
        self.assertNotIn("PRIVATE", str(error.exception))

    def test_timeout_becomes_retryable_blocker(self):
        with patch.object(worker, "_execute", side_effect=subprocess.TimeoutExpired(["codex"], 3)):
            with self.assertRaises(worker.AgentError) as error:
                worker.NativeAgent("codex")(context(), timeout=3)
        self.assertEqual(error.exception.code, "timeout")

    def test_tool_activity_invalidates_even_valid_final_json(self):
        for client, events in (
            ("codex", [{"type": "item.completed", "item": {"type": "command_execution"}}]),
            ("claude", [{"type": "system", "subtype": "init", "tools": ["Bash"], "mcp_servers": []},
                        {"type": "result", "result": "{}", "is_error": False}])):
            with self.subTest(client=client), self.assertRaises(worker.AgentError) as error:
                self.invoke(client, "{}", events=events)
            self.assertEqual(error.exception.code, "unexpected_tool_access")

    def test_incomplete_codex_trace_and_unsuccessful_claude_result_rejected(self):
        for client, events in (
            ("codex", [{"type": "thread.started", "thread_id": "thread-1"}]),
            ("codex", [{"type": "item.started", "item": {"id": "message-1", "type": "agent_message"}},
                       {"type": "turn.completed"}]),
            ("claude", [{"type": "system", "subtype": "init", "tools": [], "mcp_servers": []},
                        {"type": "result", "subtype": "error_max_turns", "is_error": False, "result": "{}"}])):
            with self.subTest(client=client), self.assertRaises(worker.AgentError):
                self.invoke(client, "{}", events=events)

    def test_evaluation_requests_server_checks_without_native_call(self):
        ctx = context("domain-evaluate")
        ctx["inputs"]["candidate_id"] = "candidate-1"
        with patch.object(worker, "_execute", side_effect=AssertionError("Native process started")):
            value = worker.NativeAgent("codex")(ctx, timeout=10)
        self.assertEqual(value, {"candidate_id": "candidate-1"})

    def test_api_environment_keys_not_forwarded(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "not-real", "OPENAI_API_KEY": "not-real"}):
            _, seen = self.invoke("codex", "{}")
        self.assertNotIn("ANTHROPIC_API_KEY", seen["env"])
        self.assertNotIn("OPENAI_API_KEY", seen["env"])


class EngineIntegrationTests(unittest.TestCase):
    def setUp(self):
        from core import Core
        from evolution import Evolution
        temp = TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".gizmo-workspace").touch()
        for args in (("init", "-q"), ("add", "."),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        core = Core(self.root, writable=True)
        saved = core.capture_input(operation_id="source", title="Fictional roles", input_type="observation",
            content="Aster holds an advisory role at Example Studio starting 2026-01-01.", author="Fixture author",
            captured="2026-12-03", coverage="full", tags=["fixture"], expected_revision=core.discover()["revision"])
        self.source = {"source_id":saved["result"]["source_id"], "revision":saved["revision"], "locator":"line 1"}
        self.owner = Evolution(self.root, writable=True, can_execute=True)
        self.runner = Evolution(self.root, writable=True, worker_id="fixture-worker")
        self.contract = {"predicates": {"assignment": {"value_type":"object", "cardinality":"many",
            "temporal":True, "fields":{"organization":"string", "role":"string"}, "required":["organization"]}}}
        self.owner.bootstrap_domain("boot", "roles", {"predicates":{"employer":{
            "value_type":"string", "cardinality":"one", "temporal":False}}}, "fixture review", self.rev())

    def rev(self):
        return self.owner.discover_evolution()["revision"]

    def test_real_queue_native_draft_and_deterministic_evaluation(self):
        self.contract['predicates']['assignment']['fields'].update(
            assigned_owner={'type':'string','nullable':True},
            labels={'type':'array','items':'string','max_items':4})
        self.owner.capture_claim("claim", "roles", "Aster", "assignment",
            {"organization":"Example Studio", "role":"advisor", "assigned_owner":None, "labels":["advisory"]},
            [self.source], self.rev(), effective_from="2026-01-01")
        seen = []
        def execute(args, **kwargs):
            assignment = json.loads(kwargs["input"])["assignment"]
            seen.append(assignment)
            self.assertEqual(assignment['spec']['version'],3)
            self.assertEqual(assignment["inputs"]["source_evidence"][0]["content"],
                             "Aster holds an advisory role at Example Studio starting 2026-01-01.")
            Path(args[args.index("-o") + 1]).write_text(json.dumps({"contract":self.contract,
                "rationale":"Structured dated roles preserve the supplied claim."}))
            return subprocess.CompletedProcess(args, 0, json.dumps({"type":"turn.completed"}), "")
        with patch.object(worker, "_execute", side_effect=execute):
            report = worker.run(self.runner, client="codex", max_jobs=3)
        self.assertEqual(report["submitted"], 2)
        self.assertEqual(len(seen), 1)  # evaluation is computed by the engine
        candidate = self.owner.discover_evolution()["candidates"][-1]
        self.assertEqual(candidate["status"], "awaiting_review")
        self.assertEqual(self.owner.query_domain("roles", predicate="assignment")["matches"], [])
        self.owner.review_domain_change("promote", candidate["candidate_id"], True,
                                        "fixture operator reviewed proposal", self.rev())
        self.assertEqual(len(self.owner.query_domain("roles", predicate="assignment")["matches"]), 1)
        value=self.owner.query_domain('roles',predicate='assignment')['matches'][0]['value']
        self.assertIsNone(value['assigned_owner']);self.assertEqual(value['labels'],['advisory'])

    def test_real_queue_rejects_result_outside_declared_schema(self):
        self.owner.capture_claim("claim", "roles", "Aster", "assignment", {"organization":"Example Studio"},
                                 [self.source], self.rev())
        report = worker.run(self.runner, handler=lambda *_a, **_k: {
            "contract":self.contract, "rationale":"example", "approved":True}, max_jobs=1)
        self.assertEqual(report["submitted"], 0)
        self.assertEqual(report["rejected"], 1)
        self.assertEqual(len(self.runner.list_evolution_work()["blocked"]), 1)

    def test_extraction_assignment_keeps_source_body_out_of_worker_state(self):
        self.owner.enqueue_evolution_work("enqueue", "claim-extract", "roles", [self.source], self.rev())
        def extract(ctx, **kwargs):
            self.assertEqual(ctx["type"], "claim-extract")
            return {"claims":[{"subject":"Aster", "predicate":"assignment", "value":{
                "organization":"Example Studio", "role":"advisor"}, "sources":[self.source],
                "effective_from":"2026-01-01"}]}
        report = worker.run(self.runner, handler=extract, max_jobs=1)
        self.assertEqual(report["submitted"], 1)
        self.assertEqual(self.runner.list_evolution_work()["eligible"][0]["type"], "domain-draft")
        _, state = self.runner.store.read()
        self.assertNotIn("Aster holds an advisory role", json.dumps(state))


if __name__ == "__main__":
    unittest.main()
