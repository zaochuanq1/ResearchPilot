import asyncio
import collections
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import test_workbench as fixture
from researchpilot.activity import activity
from researchpilot.app import create_app
from researchpilot.model import ModelError
from researchpilot.performance import model_paper_id
from researchpilot.retrieval import Retriever
from researchpilot.schema import Analysis,Audit,Comparison,Plan,Report
from researchpilot.settings import Settings


class HappyModel:
    def __init__(self):
        self.calls=collections.Counter();self.active=collections.Counter();self.max_calls=0;self.max_papers=0
        self.fail_method=False;self.block_method=False;self.fail_review=False;self.targeted=False;self.block_final=False
        self.analysis_barrier_size=0;self.analysis_arrivals=0;self.analysis_barrier=None
    async def ask(self,role,instruction,payload,response_type):
        pid=model_paper_id.get();self.calls[(pid,role)]+=1
        if response_type is Plan:return Plan(questions=['Evidence?'],queries=['removal'],inclusion=['full'])
        if response_type is Analysis:
            assert pid==payload['paper']['id'],(pid,payload['paper']['id'])
            self.active[pid]+=1;self.max_calls=max(self.max_calls,sum(self.active.values()));self.max_papers=max(self.max_papers,len(self.active))
            try:
                if self.analysis_arrivals < self.analysis_barrier_size:
                    if self.analysis_barrier is None:self.analysis_barrier=asyncio.Event()
                    self.analysis_arrivals+=1
                    if self.analysis_arrivals==self.analysis_barrier_size:self.analysis_barrier.set()
                    await asyncio.wait_for(self.analysis_barrier.wait(),timeout=5)
                await asyncio.sleep(.07)
                if role=='Method & Data' and self.block_method:await asyncio.sleep(60)
                if role=='Method & Data' and self.fail_method:raise ModelError('injected method failure')
                e=payload['evidence'][0]['id']
                repair='prior_role_output' in payload
                if role=='Paper Analysis':return Analysis(background='original background',methods='method overview',claims=[{'text':'Known finding','evidence':[e]}],experiments=[],limitations=['original limit'])
                return Analysis(background='data background',methods='original details' if not repair else 'unrelated change',claims=[],experiments=[{'group':'G','metric':'removal','value':'50' if repair or not self.targeted else '90','unit':'%','evidence':[e]}],limitations=['original detail limit' if not repair else 'unrelated changed limit'])
            finally:
                self.active[pid]-=1
                if not self.active[pid]:del self.active[pid]
        if response_type is Report:
            e=payload['evidence'][0]['id']; title='repaired unrelated title' if self.targeted and 'prior_report' in payload and any(i['target']=='single_report.conclusions' for i in payload['feedback']) else 'stable title'
            return Report(title=title,scope='source scope',conclusions=[{'text':'result' if title=='stable title' else 'repaired result','evidence':[e]}],limitations=['scope limit'])
        if response_type is Comparison:return Comparison(rows=[])
        if response_type is Audit:
            if role=='Reviewer（单篇）':
                if self.fail_review:raise ModelError('injected Reviewer error')
                if self.targeted:
                    n=self.calls[(pid,role)]
                    if n==1:return Audit(approved=False,issues=[{'target':'method_data.experiments','reason':'Fix experiment value'}])
                    if n==2:return Audit(approved=False,issues=[{'target':'single_report.conclusions','reason':'Correct conclusion only'}])
            if role=='Reviewer（综合）' and self.block_final:return Audit(approved=False,issues=[{'target':'synthesis','reason':'Revise report wording'}])
            return Audit(approved=True,issues=[])
        raise AssertionError(response_type)


def start(client,n=1):
    ids=[client.post('/api/papers',files={'file':(f'paper-{i}.pdf',fixture.sample_pdf(f'Group {i}: pH 7 removal 50%'),'application/pdf')}).json()['id'] for i in range(n)]
    created=client.post('/api/studies',json={'question':'Compare removal conditions','paper_ids':ids})
    assert created.status_code==202,created.text
    return created.json()['id'],ids


def wait(client,sid):return fixture.WorkbenchTest().wait_study(client,sid)

def advance_till(client,sid,condition):
    until=time.monotonic()+12
    while time.monotonic()<until:
        study=client.get(f'/api/studies/{sid}').json()
        if condition(study):return study
        result=study['status']
        if result=='waiting_plan':client.post(f'/api/studies/{sid}/confirm-plan')
        elif result=='waiting_papers':client.post(f'/api/studies/{sid}/confirm-papers',json={'paper_ids':study['request']['paper_ids']})
        elif result=='waiting_parse':client.post(f'/api/studies/{sid}/confirm-parse',json={'paper_ids':study['request']['paper_ids']})
        elif result in ('error','review_failed','waiting_review','approved','cancelled'):raise AssertionError(study)
        time.sleep(.02)
    raise AssertionError('timeout')


class ParallelWorkflowTest(unittest.TestCase):
    def test_bounded_parallel_workers_merge_order_and_audit(self):
        with tempfile.TemporaryDirectory() as folder,patch.dict(os.environ,{'RESEARCHPILOT_PAPER_CONCURRENCY':'2','RESEARCHPILOT_TEXT_CONCURRENCY':'4'}):
            model=HappyModel();model.analysis_barrier_size=4
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                sid,ids=start(client,3);s=wait(client,sid)
                self.assertEqual(s['status'],'approved')
                self.assertEqual(model.max_papers,2);self.assertEqual(model.max_calls,4)
                self.assertEqual([r['paper_id'] for r in s['result']['paper_analyses']],ids)
                audits=[a for a in s['result']['audit_log'] if a['phase']=='paper'];self.assertEqual({a['paper_id'] for a in audits},set(ids));self.assertEqual(len(audits),3)
                self.assertTrue(all(len(s['result']['paper_checkpoints'][i]['role_outputs'])==2 for i in ids))
                self.assertEqual(client.get('/api/health').json()['execution_policy'],{'paper_concurrency':2,'text_concurrency':4})

    def test_failed_method_retry_only_missing_role_and_reuses_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            model=HappyModel();model.fail_method=True
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                sid,ids=start(client);pid=ids[0];s=wait(client,sid);self.assertEqual(s['status'],'waiting_review')
                cp=s['result']['paper_checkpoints'][pid];self.assertEqual(list(cp['role_outputs']),['Paper Analysis']);self.assertTrue(cp['execution_error']);self.assertTrue(cp['evidence_ids'])
                model.fail_method=False
                with patch.object(Retriever,'find',autospec=True,side_effect=Retriever.find) as lookup:
                    self.assertEqual(client.post(f'/api/studies/{sid}/retry-papers').status_code,202);done=wait(client,sid)
                    # Only final cross-scope retrieval (one call); no repeat per-paper questions.
                    self.assertEqual(lookup.call_count,1)
                self.assertEqual(done['status'],'approved');self.assertEqual(model.calls[(pid,'Paper Analysis')],1);self.assertEqual(model.calls[(pid,'Method & Data')],2)
                self.assertEqual(done['result']['paper_checkpoints'][pid]['evidence_signature'],cp['evidence_signature'])
                self.assertEqual(done['result']['paper_checkpoints'][pid]['role_outputs']['Paper Analysis'],cp['role_outputs']['Paper Analysis'])

    def test_cancel_with_completed_sibling_then_resume_after_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            settings=Settings(Path(folder));model=HappyModel();model.block_method=True
            with TestClient(create_app(settings,model=model)) as client:
                sid,ids=start(client);pid=ids[0]
                s=advance_till(client,sid,lambda st:'Paper Analysis' in st['result'].get('paper_checkpoints',{}).get(pid,{}).get('role_outputs',{}))
                self.assertEqual(s['status'],'running')
                self.assertEqual(client.post(f'/api/studies/{sid}/cancel').status_code,200)
                for _ in range(100):
                    st=client.get(f'/api/studies/{sid}').json()
                    if st['status']=='cancelled':break
                    time.sleep(.02)
                self.assertEqual(st['status'],'cancelled')
                self.assertIn('Paper Analysis',st['result']['paper_checkpoints'][pid]['role_outputs'])
            model.block_method=False
            with TestClient(create_app(settings,model=model)) as client:
                self.assertEqual(client.post(f'/api/studies/{sid}/resume').status_code,202)
                done=wait(client,sid); self.assertEqual(done['status'],'approved')
                self.assertEqual(model.calls[(pid,'Paper Analysis')],1);self.assertEqual(model.calls[(pid,'Method & Data')],2)

    def test_targeted_method_and_report_patch_preserves_other_fields(self):
        with tempfile.TemporaryDirectory() as folder:
            model=HappyModel();model.targeted=True
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                sid,ids=start(client);pid=ids[0];s=wait(client,sid);self.assertEqual(s['status'],'approved')
                self.assertEqual(model.calls[(pid,'Paper Analysis')],1)
                self.assertEqual(model.calls[(pid,'Method & Data')],2)
                self.assertEqual(model.calls[(pid,'Synthesis（单篇）')],3)
                self.assertEqual(model.calls[(pid,'Reviewer（单篇）')],3)
                r=s['result']['paper_analyses'][0];self.assertEqual(r['analysis']['experiments'][0]['value'],'50')
                self.assertIn('original details',r['analysis']['methods']);self.assertNotIn('unrelated change',r['analysis']['methods'])
                self.assertEqual(r['report']['title'],'stable title');self.assertEqual(r['report']['conclusions'][0]['text'],'repaired result')
                self.assertEqual([a['approved'] for a in s['result']['audit_log'] if a['phase']=='paper'],[False,False,True])

    def test_reviewer_execution_failure_retry_does_not_regenerate_report(self):
        with tempfile.TemporaryDirectory() as folder:
            model=HappyModel();model.fail_review=True
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                sid,ids=start(client);pid=ids[0];s=wait(client,sid);self.assertEqual(s['status'],'waiting_review')
                cp=s['result']['paper_checkpoints'][pid];self.assertEqual(cp['next'],'review_paper');self.assertEqual(cp['version'],0)
                model.fail_review=False
                self.assertEqual(client.post(f'/api/studies/{sid}/retry-papers').status_code,202);done=wait(client,sid);self.assertEqual(done['status'],'approved')
                self.assertEqual(model.calls[(pid,'Paper Analysis')],1);self.assertEqual(model.calls[(pid,'Method & Data')],1);self.assertEqual(model.calls[(pid,'Synthesis（单篇）')],1);self.assertEqual(model.calls[(pid,'Reviewer（单篇）')],2)
                self.assertEqual(cp['paper_report'],done['result']['paper_analyses'][0]['report'])

    def test_final_retry_uses_exact_saved_cross_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            model=HappyModel();model.block_final=True
            with TestClient(create_app(Settings(Path(folder)),model=model)) as client:
                sid,ids=start(client,2);s=wait(client,sid);self.assertEqual(s['status'],'review_failed')
                self.assertTrue(s['result']['cross_evidence_ids']);model.block_final=False
                with patch.object(Retriever,'find',autospec=True,side_effect=AssertionError('unexpected repeated retrieval')) as lookup:
                    self.assertEqual(client.post(f'/api/studies/{sid}/retry-report').status_code,202);done=wait(client,sid);self.assertEqual(done['status'],'approved');self.assertEqual(lookup.call_count,0)
                self.assertEqual(done['result']['cross_evidence_ids'],s['result']['cross_evidence_ids'])
                self.assertEqual(done['result']['paper_analyses'],s['result']['paper_analyses'])

    def test_activity_keeps_same_role_per_paper(self):
        study={'status':'running','result':{'papers':[{'id':'a','title':'A','full_text':'indexed'},{'id':'b','title':'B','full_text':'indexed'}],'included_paper_ids':['a','b']}}
        def event(step,when,pid,call,**kw):return {'step':step,'created':when,'message':json.dumps({'role':'Paper Analysis','paper_id':pid,'call_id':call,**kw})}
        events=[event('model_start','2026-12-28T10:00:00+00:00','a','1'),event('model_start','2026-12-28T10:00:01+00:00','b','2'),event('model_call','2026-12-28T10:00:04+00:00','b','2',ok=True,elapsed_ms=3000)]
        calls={c['paper_id']:c for c in activity(study,events)['calls']};self.assertEqual(len(calls),2);self.assertEqual(calls['a']['state'],'运行中');self.assertEqual(calls['b']['started_at'],'2026-12-28T10:00:01+00:00');self.assertEqual(calls['b']['state'],'成功')
