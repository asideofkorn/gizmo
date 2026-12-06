import copy
import importlib.util
from pathlib import Path
import unittest

path=Path(__file__).resolve().parents[1]/'evals/mcp-retrieval/report.py'
spec=importlib.util.spec_from_file_location('retrieval_report',path)
report=importlib.util.module_from_spec(spec);spec.loader.exec_module(report)


class RetrievalReportTests(unittest.TestCase):
    def fixture(self):
        return {'fixture_sha256':'same','cases':{'question':{'rows':[{'failures':[]}],
            'metrics':[{'counts':{'git_calls':100,'state_loads':20}}],
            'summary':{m:{'n':5,'median_ms':100,'median_result_bytes':1000}
                       for m in ('process_cold','warm','concurrent')}}}}

    def test_injected_slowdown_and_bad_retrieval_fail_independently(self):
        before=self.fixture();after=copy.deepcopy(before)
        self.assertTrue(report.compare(before,after)['passed'])
        after['cases']['question']['summary']['warm']['median_ms']=500
        self.assertIn('question/warm: latency regression',report.compare(before,after)['regressions'])
        after=copy.deepcopy(before)
        after['cases']['question']['rows'][0]['failures']=['missing decisive exception']
        after['cases']['question']['summary']['warm']['median_result_bytes']=10
        self.assertFalse(report.compare(before,after)['passed'])

    def test_stale_or_different_fixture_is_not_a_comparison(self):
        before=self.fixture();after=copy.deepcopy(before);after['fixture_sha256']='stale'
        with self.assertRaises(ValueError):report.compare(before,after)

    def test_successful_envelope_with_right_quote_but_wrong_citation_fails(self):
        import types
        path=Path(__file__).resolve().parents[1]/'evals/mcp-retrieval/benchmark.py'
        spec=importlib.util.spec_from_file_location('retrieval_benchmark',path)
        benchmark=importlib.util.module_from_spec(spec);spec.loader.exec_module(benchmark)
        case={'required_claims':[{'claim_id':'expected','value':'Supported value',
                                 'citation':{'source_id':'right-source','revision':'r1','locator':'line 2'}}]}
        result=types.SimpleNamespace(isError=False,structuredContent={'matches':[{
            'claim_id':'expected','value':'Supported value','evidence':[{
                'source_id':'wrong-source','revision':'r1','locator':'line 2'}]}]})
        self.assertIn('wrong_or_missing_citation_binding',benchmark.grade(case,result))

    def test_incomplete_replay_and_different_overhead_build_rejected(self):
        before=self.fixture();after=copy.deepcopy(before);after['complete']=False
        with self.assertRaises(ValueError):report.compare(before,after)
        on={**before,'complete':True,'code_digest':'one','metrics_enabled':True}
        off={**before,'complete':True,'code_digest':'two','metrics_enabled':False}
        with self.assertRaises(ValueError):report.overhead(on,off)
