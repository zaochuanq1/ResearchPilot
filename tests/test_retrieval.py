import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from researchpilot.model import ResearchModel, ModelError
from researchpilot.retrieval import Retriever
from researchpilot.schema import Paper, Fragment
from researchpilot.settings import Settings
from researchpilot.storage import Store


class RetrievalTest(unittest.TestCase):
    def test_embedding_response_order_validation_and_private_errors(self):
        records=[]
        model=ResearchModel(Settings(Path('.'),model_url='https://example.com/v1',model='embedding',api_key='private'),recorder=records.append)
        real_client=httpx.AsyncClient
        def respond(req):
            return httpx.Response(200,json={'data':[{'index':1,'embedding':[0.,1.]},{'index':0,'embedding':[1.,0.]}], 'usage':{'prompt_tokens':4,'total_tokens':4}})
        with patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(respond),**kw)):
            self.assertEqual(asyncio.run(model.embed(['a','b'])),[[1.,0.],[0.,1.]])
        self.assertEqual(records[0]['usage']['total_tokens'],4)
        def invalid(req):
            return httpx.Response(200,json={'data':[{'index':0,'embedding':[1.,0.]},{'index':0,'embedding':[0.,1.]}]})
        with patch('researchpilot.model.httpx.AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(invalid),**kw)):
            with self.assertRaises(ModelError): asyncio.run(model.embed(['a','b']))
        self.assertNotIn('private',json.dumps(records))

    def test_vector_cache_hybrid_scope_and_bm25_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory))
            store.set_index(Paper(id='p',title='real scope fixture'),[
                Fragment(id='p:1',paper_id='p',text='random forest AUC score',bbox=(0,0,1,1)),
                Fragment(id='p:2',paper_id='p',text='testing dataset division generalization',bbox=(0,0,1,1))])
            calls=[]
            class Embedder:
                async def embed(self,texts,dimensions=None):
                    calls.append(len(texts)); return [[1.,0.] if 'random' in t else [0.,1.] for t in texts]
            r=Retriever(store,Settings(Path(directory)))
            r.embedder=Embedder()
            async def run():
                self.assertEqual((await r.find('random forest',['p'],1,'keyword'))[0].id,'p:1')
                self.assertEqual(calls,[])
                await r.find('generalization',['p'],2,'hybrid')
                self.assertEqual(r.mode,'hybrid')
                await r.find('random forest',['p'],2,'hybrid')
                self.assertEqual(calls,[2,1,1])
                async def failed(texts,dimensions=None): raise ModelError('network failed')
                r.embedder.embed=failed
                self.assertEqual((await r.find('random forest',['p'],1,'hybrid'))[0].id,'p:1')
                self.assertEqual(r.mode,'keyword_fallback')
                self.assertTrue(r.diagnostics['error'])
                self.assertTrue(all(f.paper_id=='p' for f in await r.find('forest',['p'],10,'keyword')))
            asyncio.run(run())
