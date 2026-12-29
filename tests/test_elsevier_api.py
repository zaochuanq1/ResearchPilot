import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from researchpilot.sources import ToolRouter, SourceUnavailable
from researchpilot.schema import Paper, Source, StudyRequest
from researchpilot.settings import Settings
from researchpilot.storage import Store
from researchpilot.documents import PDFError


class ElsevierContractTest(unittest.TestCase):
    def test_search_metadata_fulltext_and_abstract_rejection(self):
        requests=[]
        body='<article><body><section><title>Methods</title><para>'+('Original experimental conditions and results. '*40)+'</para></section></body></article>'
        def handle(req):
            self.assertEqual(req.headers['X-ELS-APIKey'],'fixture-private')
            requests.append((req.method,req.url.path,dict(req.url.params)))
            if req.method=='PUT':
                payload=json.loads(req.content)
                self.assertEqual(payload['date'],'2018-2025')
                return httpx.Response(200,json={'results':[{'title':'Fixture experimental article','pii':'S1234567890123456','doi':'10.1016/j.fixture.1','authors':[{'name':'A'}],'publicationDate':'2023-01-01'}]})
            if req.url.params['view']=='META_ABS':
                return httpx.Response(200,json={'full-text-retrieval-response':{'coredata':{'dc:title':'Fixture experimental article','prism:doi':'10.1016/j.fixture.1','dc:description':'Abstract only','dc:creator':[{'$':'A'}],'prism:coverDate':'2023-01-01'}}})
            return httpx.Response(200,text=body,headers={'content-type':'text/xml'})
        real_client=httpx.AsyncClient
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory)); router=ToolRouter(Settings(Path(directory),elsevier_key='fixture-private'))
            with patch('researchpilot.sources.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(handle),**kw)):
                async def run():
                    found=await router.sciencedirect('fixture',StudyRequest(question='fixture',max_papers=2,year_from=2018,year_to=2025))
                    metadata=await router.elsevier_metadata(found[0].doi)
                    self.assertEqual(metadata.full_text,'unavailable')
                    self.assertEqual(metadata.authors,['A'])
                    saved=await router.elsevier_full_text(store,found[0])
                    self.assertEqual(saved.full_text_format,'xml')
                    self.assertEqual(saved.full_text,'available')
                    self.assertEqual((store.files/f'{saved.id}.xml').read_text(),body)
                asyncio.run(run())
            def abstract(req): return httpx.Response(200,text='<article><abstract>Only abstract</abstract></article>')
            with patch('researchpilot.sources.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(abstract),**kw)):
                with self.assertRaises(PDFError): asyncio.run(router.elsevier_full_text(store,Paper(id='a',title='a',doi='10.1016/j.a')))
            self.assertIsNone(store.paper('a'))

    def test_key_permissions_and_identifier_failures_do_not_claim_success(self):
        with tempfile.TemporaryDirectory() as directory:
            router=ToolRouter(Settings(Path(directory)))
            with self.assertRaises(SourceUnavailable): asyncio.run(router.elsevier_metadata('10.1016/j.test'))
            router=ToolRouter(Settings(Path(directory),elsevier_key='fixture-private'))
            with self.assertRaises(SourceUnavailable): asyncio.run(router.elsevier_metadata('bad doi'))
            real_client=httpx.AsyncClient
            with patch('researchpilot.sources.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(lambda req:httpx.Response(403,text='denied')),**kw)):
                with self.assertRaises(httpx.HTTPStatusError): asyncio.run(router.elsevier_metadata('10.1016/j.test'))
