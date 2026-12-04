"""Synthetic adapter checks; no private archive data is included."""
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parents[1] / 'services/gizmo-core'
if not RUNTIME.is_dir():
    import gizmo_core
    RUNTIME=Path(gizmo_core.RUNTIME).resolve(strict=True)
spec = importlib.util.spec_from_file_location('knowledge_source_adapter', HERE / 'source_adapter.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class SourceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ws = self.root / 'workspace'; self.ws.mkdir()
        (self.ws / '.gizmo-workspace').touch()
        for args in [('init','-q'),('add','.'),('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','seed')]:
            subprocess.run(['git','-C',str(self.ws),*args],check=True,capture_output=True)
        self.body = 'Fictional source header.\nA synthetic account reported a delayed event.\nA workaround was reported, with no verified fix.\n'
        self.entry = {'source_id':'sample-a','revision':sha(self.body.encode()),
            'text':self.body,'url':'https://support.example.invalid/issue/1',
            'archive_sha256':'a'*64,'archive_date':'2026-01-01','archive_month':'2026-01',
            'line_start':4,'line_end':7,'issue_id':'fixture-1','title':'Fictional issue','truncated':True,
            'metadata':{'operator':'Untrusted operator name'}}
        self.bundle = self.root/'prefix.json'
        self.bundle.write_text(json.dumps({'schema_version':1,'entries':[self.entry]}))
        self.expected = sha(self.bundle.read_bytes())
        self.binding = {'source_id':'sample-a','revision':self.entry['revision'],'locator':'line 2'}

    def engine(self, **kwargs):
        return module.make_evolution(self.ws,runtime=RUNTIME,bundle=self.bundle,
            expected_sha256=self.expected,**kwargs)

    def test_source_binding_is_bounded_and_author_remains_unknown(self):
        archive = module.FrozenArchive(self.bundle,self.expected)
        evidence = archive.bindings([self.binding],include_content=True)[0]
        self.assertEqual(evidence['content'],'A synthetic account reported a delayed event.')
        self.assertIsNone(evidence['author'])
        self.assertFalse(evidence['live_source_fetched'])
        self.assertNotIn('content',archive.bindings([self.binding])[0])
        for change in ({'source_id':'future-sample'},{'revision':'b'*64},{'locator':'lines 2-9'},{'locator':'line 0'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                archive.bindings([{**self.binding,**change}])

    def test_future_sources_are_absent_from_search_and_fetch(self):
        archive = module.FrozenArchive(self.bundle,self.expected)
        self.assertEqual([r['source_id'] for r in archive.search_sources()['results']],['sample-a'])
        with self.assertRaises(ValueError):archive.fetch_source('future-sample')
        self.assertNotIn('source_file',json.dumps(archive.search_sources()))

    def test_fetch_upper_bound_stops_at_eof_without_weakening_citations(self):
        archive = module.FrozenArchive(self.bundle,self.expected)
        page = archive.fetch_source('sample-a',end_line=65)
        self.assertEqual(page['binding']['locator'],'lines 1-3')
        self.assertIsNone(page['next_line'])
        self.assertEqual(page['content'],self.body.rstrip('\n'))
        with self.assertRaises(ValueError):
            archive.bindings([{**self.binding,'locator':'lines 1-65'}])
        for start,end in ((0,None),(4,None),(2,1),(True,None),(1,False)):
            with self.subTest(start=start,end=end), self.assertRaises(ValueError):
                archive.fetch_source('sample-a',start,end)

    def test_explicit_fetch_range_paginates_at_line_and_character_limits(self):
        for line in ('A short fictional line.', 'x'*150):
            body='\n'.join([line]*250)
            entry={**self.entry,'text':body,'revision':sha(body.encode())}
            self.bundle.write_text(json.dumps({'schema_version':1,'entries':[entry]}))
            archive=module.FrozenArchive(self.bundle,sha(self.bundle.read_bytes()))
            page=archive.fetch_source('sample-a',end_line=10000)
            self.assertLessEqual(len(page['content'].splitlines()),200)
            self.assertLessEqual(len(page['content']),20000)
            self.assertIsNotNone(page['next_line'])
            pages=archive.fetch_all('sample-a')
            self.assertEqual('\n'.join(p['content'] for p in pages),body)

    def test_tamper_and_symlink_are_rejected_without_publishing(self):
        engine = self.engine(writable=True)
        revision = engine.discover_evolution()['revision']
        self.bundle.write_text(self.bundle.read_text()+' ')
        with self.assertRaises(ValueError):engine.discover_evolution(include_details=False)
        with self.assertRaises(ValueError):engine.capture_claim('x','support','Fixture Account','reported_issue','delay',[self.binding],revision)
        self.assertEqual(engine.store._git('rev-parse','--verify','--quiet',engine.store.ref,check=False).returncode,1)
        link = self.root/'link.json';link.symlink_to(self.bundle)
        with self.assertRaises(ValueError):module.FrozenArchive(link,sha(self.bundle.read_bytes()))

    def test_claims_and_worker_evidence_do_not_duplicate_raw_bodies_in_state(self):
        engine = self.engine(writable=True)
        result=engine.capture_claim('claim','support','Fixture Account','reported_issue','delay',[self.binding],engine.discover_evolution()['revision'])
        self.assertTrue(result['result']['claim_id'])
        _,state=engine.store.read()
        self.assertNotIn(self.body,json.dumps(state))
        self.assertEqual(state['claims'][result['result']['claim_id']]['versions'][-1]['original_authors'],[])
        worker=self.engine(writable=True,worker_id='fixture-worker')
        job=worker.list_evolution_work()['eligible'][0]
        work_id=job['work_id']
        attempt=worker.claim_evolution_work('lease',work_id)['result']['attempt']
        context=worker.get_evolution_work(work_id,attempt)
        self.assertIn('A synthetic account reported a delayed event.',json.dumps(context))
        self.assertNotIn(self.body,json.dumps(engine.store.read()[1]))

    def test_snapshot_change_before_git_publication_prevents_publication(self):
        engine=self.engine(writable=True)
        revision=engine.discover_evolution()['revision']
        original=engine.store._git
        def changing(*args,**kwargs):
            result=original(*args,**kwargs)
            if 'commit-tree' in args:self.bundle.write_text(self.bundle.read_text()+' ')
            return result
        with patch.object(engine.store,'_git',side_effect=changing), self.assertRaises(ValueError):
            engine.capture_claim('race','support','Fixture Account','reported_issue','delay',[self.binding],revision)
        self.assertNotEqual(original('rev-parse','--verify','--quiet',engine.store.ref,check=False).returncode,0)

    def test_server_profiles_do_not_expose_review_or_general_capture(self):
        for profile in ('reader','writer'):
            server=module.build_server(runtime=RUNTIME,workspace=self.ws,bundle=self.bundle,
                expected_sha256=self.expected,profile=profile)
            names={t.name for t in asyncio.run(server.list_tools())}
            self.assertEqual(names,{'discover_evolution','query_domain'} | ({'capture_claim','nominate_domain'} if profile=='writer' else set()))
        source=module.build_server(runtime=RUNTIME,workspace=None,bundle=self.bundle,
                expected_sha256=self.expected,profile='source')
        self.assertEqual({t.name for t in asyncio.run(source.list_tools())}, {'source_info','search_sources','fetch_source'})

    def test_configured_query_representation_is_read_only_and_not_agent_overridable(self):
        engine=self.engine(writable=True)
        engine.capture_claim('format-fixture','support','Fixture Account','reported_issue','delay',[self.binding],engine.discover_evolution()['revision'])
        before=engine.store.read();responses=[]
        async def query(mode):
            params=StdioServerParameters(command=sys.executable,args=[str(HERE/'source_adapter.py'),
                '--runtime',str(RUNTIME),'--workspace',str(self.ws),'--bundle',str(self.bundle),
                '--expected-sha256',self.expected,'--profile','reader','--query-evidence-format',mode])
            async with stdio_client(params) as streams,ClientSession(*streams) as client:
                await client.initialize()
                tool=next(t for t in (await client.list_tools()).tools if t.name=='query_domain')
                self.assertNotIn('evidence_format',tool.inputSchema['properties'])
                result=await client.call_tool('query_domain',{'domain':'support'})
                self.assertFalse(result.isError,result.content);return result.structuredContent
        for mode in ('full','compact_v1','full'):responses.append(asyncio.run(query(mode)))
        self.assertEqual(responses[0],responses[2]);self.assertNotIn('evidence_format',responses[0])
        compact=responses[1];self.assertEqual(compact['evidence_format'],'compact_v1')
        metadata=compact.pop('evidence_metadata');compact.pop('evidence_format');compact.pop('evidence_note')
        for row in compact['matches']+compact['provisional']:
            row['evidence']=[{**metadata[e['_metadata_ref']],**{k:v for k,v in e.items() if k!='_metadata_ref'}} for e in row['evidence']]
        self.assertEqual(compact,responses[0]);self.assertEqual(engine.store.read(),before)

    def test_wiki_is_bounded_read_only_and_pinned(self):
        wiki=self.root/'memory.md';wiki.write_text('Derived observation with a source reference.')
        memory=module.FrozenMemory(wiki,sha(wiki.read_bytes()))
        self.assertEqual(memory.read_memory()['text'],wiki.read_text())
        wiki.write_text('Changed memory.')
        with self.assertRaises(ValueError):memory.read_memory()
        wiki.write_text('x'*20001)
        with self.assertRaises(ValueError):module.FrozenMemory(wiki,sha(wiki.read_bytes()))
        wiki.write_text('Bounded derived memory.')
        server=module.build_server(runtime=RUNTIME,workspace=None,bundle=self.bundle,
            expected_sha256=self.expected,profile='source',wiki=wiki,wiki_sha256=sha(wiki.read_bytes()))
        self.assertEqual({t.name for t in asyncio.run(server.list_tools())},
                         {'source_info','search_sources','fetch_source','read_memory'})

    def test_actual_stdio_fetch_capture_and_read_preserve_external_binding(self):
        async def exercise():
            parameters=StdioServerParameters(command=sys.executable,args=[str(HERE/'source_adapter.py'),
                '--runtime',str(RUNTIME),'--workspace',str(self.ws),'--bundle',str(self.bundle),
                '--expected-sha256',self.expected,'--profile','writer','--with-sources'])
            async with stdio_client(parameters) as streams, ClientSession(*streams) as client:
                await client.initialize()
                fetched=await client.call_tool('fetch_source',{'source_id':'sample-a','start_line':2,'end_line':2})
                self.assertFalse(fetched.isError)
                self.assertEqual(fetched.structuredContent['binding']['locator'],'lines 2-2')
                discovery=await client.call_tool('discover_evolution',{})
                self.assertNotIn('enqueue_evolution_work',discovery.structuredContent['capabilities'])
                saved=await client.call_tool('capture_claim',{'operation_id':'stdio-claim','domain':'support',
                    'subject':'Fixture Account','predicate':'reported_issue','value':'delay',
                    'sources':[fetched.structuredContent['binding']],
                    'expected_revision':discovery.structuredContent['revision']})
                self.assertFalse(saved.isError,saved.content)
                read=await client.call_tool('query_domain',{'domain':'support'})
                self.assertEqual(read.structuredContent['provisional'][0]['sources'],[fetched.structuredContent['binding']])
                denied=await client.call_tool('review_domain_change',{})
                self.assertTrue(denied.isError)
        asyncio.run(exercise())


if __name__=='__main__':unittest.main()
