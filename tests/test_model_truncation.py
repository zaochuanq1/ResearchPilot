import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import httpx
from researchpilot.model import ResearchModel, ModelTruncated, ModelError
from researchpilot.schema import Audit
from researchpilot.settings import Settings


class ModelBudgetTest(unittest.TestCase):
    def test_reviewer_truncation_is_retried_and_never_accepted(self):
        client_class = httpx.AsyncClient
        budgets, records = [], []
        def fake(request):
            body = json.loads(request.content)
            budgets.append(body["max_tokens"])
            if len(budgets) == 1:
                return httpx.Response(200, json={"choices":[{"finish_reason":"length", "message":{"content":"", "reasoning_content":"not public"}}]})
            return httpx.Response(200, json={"choices":[{"finish_reason":"stop", "message":{"content":"{\"approved\":true,\"issues\":[]}"}}]})
        with tempfile.TemporaryDirectory() as folder, patch("researchpilot.model.httpx.AsyncClient", side_effect=lambda **kw: client_class(transport=httpx.MockTransport(fake), **kw)):
            model = ResearchModel(Settings(Path(folder),model_url="https://example.test",model="fixture"), recorder=records.append)
            result = asyncio.run(model.ask("Reviewer（单篇）", "示例", {}, Audit))
            self.assertTrue(result.approved)
        self.assertEqual(budgets,[8192,12000])
        self.assertFalse(records[0]["ok"])
        self.assertEqual(records[0]["error_kind"],"output_truncated")
        self.assertTrue(records[1]["ok"])
        self.assertNotIn("not public", str(records))

    def test_deepseek_flash_research_agent_has_50000_cap_without_retry_at_limit(self):
        real_client=httpx.AsyncClient
        budgets=[]; timeouts=[]; records=[]
        def fake(request):
            body=json.loads(request.content); budgets.append(body['max_tokens'])
            return httpx.Response(200,json={'choices':[{'finish_reason':'length','message':{'content':'partial'}}]})
        def client(**kw):
            timeouts.append(kw['timeout'])
            return real_client(transport=httpx.MockTransport(fake),**kw)
        with tempfile.TemporaryDirectory() as folder, patch('researchpilot.model.httpx.AsyncClient',side_effect=client):
            model=ResearchModel(Settings(Path(folder),model_url='https://api.deepseek.com',model='deepseek-flash'),recorder=records.append)
            with self.assertRaises(ModelTruncated): asyncio.run(model.ask('Method & Data','fixture',{},Audit))
            for role in ('Planner','Search','Paper Analysis','Method & Data','Reviewer（单篇）','Reviewer（综合）','Comparison','Synthesis','Synthesis（单篇）'):
                self.assertEqual(model._json_budget(role),(50000,50000))
            self.assertEqual(model._json_budget('连接测试'),(6144,12000))
            other=ResearchModel(Settings(Path(folder),model_url='https://example.test',model='deepseek-flash'))
            self.assertEqual(other._json_budget('Method & Data'),(6144,12000))
        self.assertEqual(budgets,[50000]); self.assertEqual(timeouts,[600]); self.assertEqual(records[0]['error_kind'],'output_truncated')

    def test_deepseek_balance_error_is_explicit_and_not_retried(self):
        real_client=httpx.AsyncClient; calls=[]; records=[]
        def fake(request):
            calls.append(1)
            return httpx.Response(402,json={'error':{'message':'private response'}})
        with tempfile.TemporaryDirectory() as folder, patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(fake),**kw)):
            model=ResearchModel(Settings(Path(folder),model_url='https://api.deepseek.com',model='deepseek-flash'),recorder=records.append)
            with self.assertRaisesRegex(ModelError,'余额不足'): asyncio.run(model.ask('Method & Data','fixture',{},Audit))
        self.assertEqual(len(calls),1);self.assertEqual(records[0]['error_kind'],'insufficient_balance');self.assertNotIn('private response',str(records))

    def test_invalid_json_is_bounded_and_records_failure_without_content(self):
        real_client=httpx.AsyncClient
        records=[]; calls=[]
        def fake(request):
            calls.append(1)
            return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{bad private response'}}]})
        with tempfile.TemporaryDirectory() as folder, patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(fake),**kw)):
            model=ResearchModel(Settings(Path(folder),model_url='https://example.test',model='fixture'),recorder=records.append)
            with self.assertRaises(ModelError): asyncio.run(model.ask('Reviewer','fixture',{},Audit))
        self.assertEqual(len(calls),2)
        self.assertEqual(len([r for r in records if r.get('event')=='schema_validation']),2)
        self.assertNotIn('private response',str(records))
