import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.api_management import APIConnection, APIManagement
from researchpilot.model import ModelError, ResearchModel
from researchpilot.retrieval import Retriever
from researchpilot.schema import Fragment, Paper, StudyRequest
from researchpilot.settings import Settings
from researchpilot.storage import Store


class RerankerTest(unittest.TestCase):
    def test_protocol_indices_score_usage_and_errors(self):
        seen=[]; records=[]; client_class=httpx.AsyncClient
        secret='fake-test-rerank-key'
        model=ResearchModel(Settings(Path('.'),model_url='https://example.org/compatible-api/v1',model='qwen3-rerank',api_key=secret),recorder=records.append)
        query='电絮凝去除污染物'
        def reply(req):
            self.assertEqual(req.url.path,'/compatible-api/v1/reranks')
            self.assertEqual(req.headers['authorization'],'Bearer '+secret)
            body=json.loads(req.content); seen.append(body)
            self.assertEqual(body,{'model':'qwen3-rerank','query':query,'documents':['不相关','相关','背景'],'top_n':2,'return_documents':False})
            return httpx.Response(200,json={'results':[{'index':2,'relevance_score':.3},{'index':1,'relevance_score':.9}],'usage':{'total_tokens':55}})
        def use(handler):return patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:client_class(transport=httpx.MockTransport(handler),**kw))
        with use(reply):self.assertEqual(asyncio.run(model.rerank(query,['不相关','相关','背景'],2)),[(1,.9),(2,.3)])
        self.assertEqual(records[-1]['usage']['total_tokens'],55)
        self.assertTrue(records[-1]['ok'])
        for invalid in [ [{'index':0,'relevance_score':.9},{'index':0,'relevance_score':.8}], [{'index':9,'relevance_score':.9},{'index':1,'relevance_score':.8}], [{'index':0,'relevance_score':-1},{'index':1,'relevance_score':.8}], [{'index':0,'relevance_score':.8}], [{'index':True,'relevance_score':.8},{'index':1,'relevance_score':.7}] ]:
            with use(lambda _:httpx.Response(200,json={'results':invalid})):
                with self.assertRaises(ModelError):asyncio.run(model.rerank(query,['不相关','相关','背景'],2))
        with use(lambda _:httpx.Response(429,json={'message':secret})):
            with self.assertRaisesRegex(ModelError,'429') as err:asyncio.run(model.rerank(query,['不相关','相关','背景'],2))
            self.assertNotIn(secret,str(err.exception))
        self.assertNotIn(secret,json.dumps(records))
        self.assertNotIn(query,json.dumps(records,ensure_ascii=False))
        self.assertFalse(records[-1]['ok'])
        with self.assertRaises(ModelError):asyncio.run(model.rerank(query,['A'*100001],1))

    def test_api_configuration_and_retrieval_scope_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            settings=Settings(Path(directory)); store=Store(settings.data)
            store.set_index(Paper(id='p',title='fixture'),[Fragment(id=f'p:{i}',paper_id='p',text=f'query sample {i}',bbox=(0,0,1,1)) for i in range(35)])
            store.set_index(Paper(id='other',title='private'),[Fragment(id='other:1',paper_id='other',text='DO NOT SEND other paper',bbox=(0,0,1,1))])
            secret='fake-separate-key'; calls=[]; state={'fail':False}; client_class=httpx.AsyncClient
            def respond(req):
                body=json.loads(req.content); calls.append((req.url.path,body)); self.assertNotIn('DO NOT SEND',str(body))
                if req.url.path.endswith('/embeddings'):
                    return httpx.Response(200,json={'data':[{'index':i,'embedding':[1.0]+[0.0]*63} for i,_ in enumerate(body['input'])]})
                self.assertTrue(req.url.path.endswith('/reranks'))
                if state['fail']:return httpx.Response(503,json={'message':'private provider error'})
                n=body['top_n']; docs=body['documents']
                return httpx.Response(200,json={'results':[{'index':len(docs)-1-i,'relevance_score':1-i*.01} for i in range(n)],'usage':{'total_tokens':50}})
            def payload(purpose,model):return {'purpose':purpose,'model':model,'base_url':'https://example.org/compatible-api/v1'+('/reranks' if purpose=='reranker' else ''),'api_key':secret,'dimensions':64 if purpose=='embedding' else None}
            with TestClient(create_app(settings)) as client:
                client.post('/api/connections/apis',json=payload('embedding','embed'))
                rr=client.post('/api/connections/apis',json=payload('reranker','qwen3-rerank'))
                self.assertEqual(rr.status_code,201,rr.text); cfg=rr.json(); cid=cfg['id']; self.assertNotIn(secret,rr.text)
                self.assertFalse(client.get('/api/health').json()['reranker_configured'])
                with patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:client_class(transport=httpx.MockTransport(respond),**kw)):
                    self.assertEqual(client.post(f'/api/connections/apis/{cid}/test').status_code,200)
                    health=client.get('/api/health').json(); self.assertTrue(health['reranker_configured'])
                    self.assertEqual(health['reranker']['revision'],cfg['revision'])
                    query={'query':'query','paper_ids':['p'],'limit':4}
                    n=len(calls); keyword=client.post('/api/retrieval/search',json={**query,'mode':'keyword'}).json(); self.assertEqual(len(calls),n)
                    baseline=client.post('/api/retrieval/search',json={**query,'mode':'hybrid'}).json(); self.assertEqual(baseline['diagnostics']['mode'],'hybrid')
                    self.assertTrue(all(not path.endswith('/reranks') for path,_ in calls[n:]))
                    ranked=client.post('/api/retrieval/search',json={**query,'mode':'hybrid_rerank'}).json()
                    diag=ranked['diagnostics']; self.assertEqual(diag['mode'],'hybrid_rerank'); self.assertEqual(len(diag['rerank_candidate_ids']),30)
                    self.assertEqual(diag['result_ids'],list(reversed(diag['rerank_candidate_ids'][-4:])))
                    self.assertNotEqual(diag['result_ids'],baseline['diagnostics']['result_ids'])
                    self.assertEqual(diag['result_ids'],[f['id'] for f in ranked['evidence']]); self.assertEqual(len(diag['rerank_scores']),4)
                    self.assertEqual(len(calls[-1][1]['documents']),30)
                    # Old/unconsented studies retain hybrid even if a new reranker exists.
                    manager=APIManagement(store,settings); legacy=StudyRequest(question='query',paper_ids=['p'])
                    n=len(calls); r=Retriever(store,settings,manager,reranker_revision=legacy.reranker_revision)
                    asyncio.run(r.find('query',['p'],4)); self.assertEqual(r.mode,'hybrid'); self.assertEqual([p for p,_ in calls[n:] if p.endswith('/reranks')],[])
                    authorized=Retriever(store,settings,manager,reranker_revision=cfg['revision'])
                    asyncio.run(authorized.find('query',['p'],4)); self.assertEqual(authorized.mode,'hybrid_rerank')
                    state['fail']=True
                    fallback=client.post('/api/retrieval/search',json={**query,'mode':'hybrid_rerank'}).json()
                    self.assertEqual(fallback['diagnostics']['mode'],'hybrid_rerank_fallback')
                    self.assertEqual(fallback['diagnostics']['result_ids'],baseline['diagnostics']['result_ids'])
                    self.assertNotIn('private provider error',str(fallback))
                    state['fail']=False
                    client.patch(f'/api/connections/apis/{cid}',json={'enabled':False})
                    n=len(calls); asyncio.run(authorized.find('query',['p'],4)); self.assertEqual(authorized.mode,'hybrid_rerank_fallback'); self.assertTrue(all(not p.endswith('/reranks') for p,_ in calls[n:]))
                    self.assertFalse(client.get('/api/health').json()['reranker_configured'])
                    usages=client.get(f'/api/connections/apis/{cid}/calls').json();self.assertTrue(any(x['ok'] and x['usage'].get('total_tokens')==50 for x in usages));self.assertTrue(any(not x['ok'] for x in usages))
                    self.assertNotIn(secret,json.dumps(usages))
                self.assertEqual(store.fragment('p:0').text,'query sample 0')
