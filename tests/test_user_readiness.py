import json,tempfile,time,unittest
from pathlib import Path
from unittest.mock import AsyncMock,patch
from uuid import uuid4
from fastapi.testclient import TestClient
from researchpilot.app import create_app
from researchpilot.schema import StudyRequest,Plan
from researchpilot.settings import Settings
from researchpilot.storage import Store
from researchpilot.research_access import ResearchAccess
from researchpilot.activity import activity
from test_workbench import TestModel,sample_pdf


class UserReadinessTests(unittest.TestCase):
    def test_real_call_lifecycle_has_matching_ids_without_prompt_content(self):
        import asyncio,httpx
        from researchpilot.model import ResearchModel
        starts=[];ends=[]
        async def run():
            client=httpx.AsyncClient
            transport=httpx.MockTransport(lambda request:httpx.Response(200,json={'choices':[{'message':{'content':'ok'},'finish_reason':'stop'}]}))
            with patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:client(transport=transport,**kw)):
                model=ResearchModel(Settings(Path('.'),model_url='https://example.test',model='test'),recorder=ends.append,started_recorder=starts.append)
                return await model.complete([{'role':'user','content':'private prompt'}],'Planner')
        self.assertEqual(asyncio.run(run()),'ok')
        self.assertEqual(starts[0]['call_id'],ends[0]['call_id'])
        self.assertNotIn('private prompt',str(starts)+str(ends))

    def test_browser_metadata_uses_returned_fields_and_preserves_missing_values(self):
        import asyncio
        from types import SimpleNamespace
        from researchpilot.sources import ToolRouter
        gateway=SimpleNamespace(enabled_server=lambda purpose:{'config':{'args':['--extension'],'browser_mode':'extension'}})
        router=ToolRouter(Settings(Path('.')),gateway)
        result={'status':200,'papers':[{'title':'A scholarly article','url':'https://kns.cnki.net/detail/test','authors':['Author A'],'year':'2024-01-02','doi':'10.1234/test','abstract':'source abstract'},{'title':'Another scholarly article','url':'https://kns.cnki.net/detail/other'}]}
        with patch.object(router,'browser_code',new=AsyncMock(return_value=result)):
            papers=asyncio.run(router.browser_mcp_search('cnki','query',3))
        self.assertEqual(papers[0].authors,['Author A']);self.assertEqual(papers[0].year,2024)
        self.assertEqual(papers[1].authors,[]);self.assertIsNone(papers[1].year)

    def test_source_grant_is_one_use_expires_and_binds_configuration(self):
        gate=ResearchAccess(ttl=10)
        with patch('researchpilot.research_access.time.monotonic',return_value=100):
            first=gate.issue(['cnki'],1,{'cnki':'a'})['access_grant']
        with patch('researchpilot.research_access.time.monotonic',return_value=105):
            with self.assertRaises(ValueError):gate.consume(first,['cnki'],2,{'cnki':'a'})
            with self.assertRaises(ValueError):gate.consume(first,['cnki'],1,{'cnki':'b'})
            gate.consume(first,['cnki'],1,{'cnki':'a'})
            with self.assertRaises(ValueError):gate.consume(first,['cnki'],1,{'cnki':'a'})
        with patch('researchpilot.research_access.time.monotonic',return_value=100):second=gate.issue([],1,{})['access_grant']
        with patch('researchpilot.research_access.time.monotonic',return_value=111):
            with self.assertRaises(ValueError):gate.consume(second,[],1,{})

    def test_new_study_requires_new_confirmation_not_cached_source_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            settings=Settings(Path(folder),model_url='https://example.com/v1',model='test',api_key='test-only-key')
            with patch('researchpilot.sources.ToolRouter.source_states',return_value={'openalex':{'ready':True}}),patch('researchpilot.model.ResearchModel.ask',new=AsyncMock(return_value=Plan(questions=['Q'],queries=['query'],inclusion=['full text']))),TestClient(create_app(settings)) as c:
                request={'question':'A new research question','providers':['openalex'],'external_consent':True,'connection_version':0}
                self.assertEqual(c.post('/api/studies',json=request).status_code,409)
                self.assertEqual(c.post('/api/research-access',json={'providers':['openalex'],'confirmed':False,'connection_version':0}).status_code,409)
                grant=c.post('/api/research-access',json={'providers':['openalex'],'confirmed':True,'connection_version':0}).json()['access_grant']
                response=c.post('/api/studies',json={**request,'access_grant':grant})
                self.assertEqual(response.status_code,202)
                self.assertEqual(c.post('/api/studies',json={**request,'access_grant':grant}).status_code,409)
                self.assertEqual(len(Store(settings.data).studies()),1)
                self.assertEqual(response.json()['request']['access_grant'],'')

    def test_browser_login_is_rechecked_before_access_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch('researchpilot.app.source_modes',return_value={'cnki':'browser'}),patch('researchpilot.sources.ToolRouter.source_states',return_value={'cnki':{'ready':True}}),patch('researchpilot.sources.ToolRouter.initialize',new=AsyncMock(return_value={'ready':False})),TestClient(create_app(Settings(Path(folder)),model=TestModel())) as c:
                self.assertEqual(c.post('/api/research-access',json={'providers':['cnki'],'confirmed':True,'connection_version':0}).status_code,409)

    def test_plan_edit_preserves_history_and_cannot_change_approved_study(self):
        with tempfile.TemporaryDirectory() as folder:
            s=Store(Path(folder));sid=s.create_study(StudyRequest(question='Research question'))
            original={'questions':['original'],'queries':['old'],'inclusion':['full text']}
            s.update_study(sid,status='waiting_plan',plan=original)
            with TestClient(create_app(Settings(Path(folder)),model=TestModel())) as c:
                new={**original,'queries':['new'],'exclusion':['reviews'],'scope':'experimental work'}
                self.assertEqual(c.patch(f'/api/studies/{sid}/plan',json=new).status_code,200)
                self.assertEqual(s.study(sid)['result']['plan_history'][0]['plan'],original)
                self.assertEqual(s.study(sid)['status'],'waiting_plan')
                self.assertEqual(c.patch(f'/api/studies/{sid}/plan',json={**new,'queries':[]}).status_code,422)
                s.update_study(sid,status='approved');before=s.study(sid)['result']
                self.assertEqual(c.patch(f'/api/studies/{sid}/plan',json=new).status_code,409)
                self.assertEqual(before,s.study(sid)['result'])

    def test_draft_save_retry_is_idempotent_and_full_export_does_not_modify_report(self):
        with tempfile.TemporaryDirectory() as folder:
            s=Store(Path(folder));sid=s.create_study(StudyRequest(question='Research question'))
            r={'title':'Approved report','scope':'Scope','conclusions':[{'text':'Supported result','evidence':['source:1']}],'limitations':['Limitation']}
            s.update_study(sid,status='approved',report=r)
            with TestClient(create_app(Settings(Path(folder)),model=TestModel())) as c:
                request={'content':'A user draft','request_id':str(uuid4())}
                a=c.post(f'/api/studies/{sid}/report-versions',json=request)
                b=c.post(f'/api/studies/{sid}/report-versions',json=request)
                self.assertEqual(a.json()['id'],b.json()['id'])
                self.assertEqual(len(c.get(f'/api/studies/{sid}/report-versions').json()),1)
                self.assertEqual(c.post(f'/api/studies/{sid}/report-versions',json={**request,'content':'Different content'}).status_code,409)
                export=c.get(f'/api/studies/{sid}/export');self.assertEqual(export.status_code,200)
                self.assertIn('Supported result',export.text);self.assertIn('attachment',export.headers['content-disposition'])
                self.assertEqual(s.study(sid)['result']['report'],r)

    def test_saved_activity_does_not_claim_current_agent_is_running(self):
        study={'status':'approved','result':{'active_stage':'report','paper_analyses':[]}}
        event={'step':'model_call','created':'2026-12-28T08:00:03+00:00','message':json.dumps({'role':'Reviewer','ok':True,'elapsed_ms':3000,'usage':{'total_tokens':10}})}
        output=activity(study,[event])
        self.assertEqual(output['calls'][0]['started_at'],'2026-12-28T08:00:00+00:00')
        self.assertEqual(output['calls'][0]['state'],'成功')

    def test_inspection_is_read_only_and_runtime_stop_requires_matching_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            from researchpilot.documents import index_pdf
            s=Store(Path(folder));p=index_pdf(s,sample_pdf('A real test fixture'),'test.pdf')
            before=[f.model_dump() for f,_,_ in s.fragments([p.id])]
            with TestClient(create_app(Settings(Path(folder)),model=TestModel())) as c:
                self.assertEqual(c.get(f'/api/papers/{p.id}/inspection').json()['file']['pages'],1)
                self.assertEqual(before,[f.model_dump() for f,_,_ in s.fragments([p.id])])
                self.assertEqual(c.post('/api/runtime/stop',json={'instance_id':'wrong'}).status_code,409)
                self.assertEqual(c.get('/api/system/status').json()['database'],'正常')
