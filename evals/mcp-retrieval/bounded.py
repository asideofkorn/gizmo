"""Additional candidate-only recovery checks; not silently added to paired calls."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time
import gizmo_core
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run(root, out):
    manifest=json.loads((root.parent/(root.name+'.manifest.json')).read_text())
    large=manifest['sources']['large']; recipe=manifest['sources']['recipe']
    cases=[
        ('large_span','get_input_passage',dict(source_id=large['source_id'],revision=large['revision'],start_line=201,end_line=202),
         ['Row 200','Row 201','current availability unverified','lines 201-202'],['Row 199','Row 202']),
        ('recipe_fallback','get_context',dict(domain='recipes',query='Apricot Moon Pudding'),
         [recipe['source_id'],'saved_input_fallback','not_established','excerpt'],['"requirements"']),
        ('missing_semantics','query_domain',dict(domain='study',query='unsupported referral'),
         ['no_match_in_scope','not_assessed'],['"claim_id"']),
        ('cohort','query_domain',dict(domain='study',subject='Cedar Design 2032'),
         ['2032-02-08','saved schedule only','Fictional faculty'],['2033-02-09']),
    ]
    rows=[]
    params=StdioServerParameters(command=sys.executable,args=[str(gizmo_core.RUNTIME/'gateway.py'),'--workspace',str(root),'serve'],env={**os.environ,'GIZMO_CALL_LOG':'off'})
    async with stdio_client(params) as streams,ClientSession(*streams) as client:
        await client.initialize()
        for name,tool,args,present,absent in cases:
            for _ in range(5):
                start=time.perf_counter(); result=await client.call_tool(tool,args)
                raw=json.dumps(result.structuredContent,ensure_ascii=False)
                failures=([f'missing:{x}' for x in present if x not in raw]+
                          [f'forbidden:{x}' for x in absent if x in raw]+(['tool_error'] if result.isError else []))
                rows.append({'case':name,'client_ms':(time.perf_counter()-start)*1000,'failures':failures,
                             'tool_result_bytes':len(result.model_dump_json(by_alias=True,exclude_none=True).encode())})
    report={'method':'Candidate-only actual MCP evidence recovery; five repeats per case; independent synthetic expectations',
            'n':len(rows),'passed':sum(not r['failures'] for r in rows),'rows':rows}
    out.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps({k:v for k,v in report.items() if k!='rows'}))
    if report['passed']!=report['n']:raise SystemExit(1)

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--workspace',type=Path,required=True);p.add_argument('--out',type=Path,required=True);a=p.parse_args();asyncio.run(run(a.workspace,a.out))
