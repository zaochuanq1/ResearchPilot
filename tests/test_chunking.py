import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from fastapi.testclient import TestClient

from researchpilot.app import create_app
from researchpilot.chunking import ChunkPolicy, text_windows
from researchpilot.document_enrichment import _context_fragments, extract_assets
from researchpilot.documents import index_pdf
from researchpilot.retrieval import Retriever
from researchpilot.settings import Settings
from researchpilot.storage import Store


class ChunkingTest(unittest.TestCase):
    def test_boundaries_overlap_full_coverage_and_validation(self):
        policy = ChunkPolicy(150, 25)
        for text in ["a" * 511, "这是段落中的实验结果。" * 60, "A result. Another result.\n" * 35]:
            spans = list(text_windows(text, policy))
            self.assertEqual(spans[0][0], 0)
            self.assertEqual(spans[-1][1], len(text))
            self.assertTrue(all(0 < end-start <= policy.size for start,end in spans))
            for (_, end), (start, _) in zip(spans, spans[1:]):
                self.assertEqual(end-start, 25)
            self.assertEqual(text[:spans[0][1]] + "".join(text[s+25:e] for s,e in spans[1:]), text)
        self.assertEqual(list(text_windows("x"*103, ChunkPolicy(50,0))),[(0,50),(50,100),(100,103)])
        with self.assertRaises(ValueError): ChunkPolicy(100,100)
        with self.assertRaises(ValueError): ChunkPolicy(49,0)
        with self.assertRaises(ValueError): ChunkPolicy(100,-1)

    def test_layout_never_crosses_columns_gap_or_table_and_caps_long_block(self):
        with pymupdf.open() as doc:
            page=doc.new_page(width=600,height=800)
            blocks=[(pymupdf.Rect(20,20,280,40),'Methods'),
                    (pymupdf.Rect(20,43,280,80),'L'*250),
                    (pymupdf.Rect(20,82,280,100),'M'*180),
                    (pymupdf.Rect(320,20,580,40),'R'*250),
                    (pymupdf.Rect(20,110,280,140),'TABLE'),
                    (pymupdf.Rect(20,200,280,220),'GAP'),
                    (pymupdf.Rect(20,230,280,250),'Results'),
                    (pymupdf.Rect(20,252,280,270),'RESULT')]
            result=_context_fragments('paper','a'*64,1,page,blocks,[pymupdf.Rect(20,110,280,140)],ChunkPolicy(100,15))
            self.assertTrue(all(len(f.text)<=100 for f in result))
            self.assertFalse(any('TABLE' in f.text or ('R'*10 in f.text and 'L'*10 in f.text) for f in result))
            self.assertTrue(all(f.bbox[2]<=280 or f.bbox[0]>=320 for f in result))
            self.assertTrue(any(f.text=='GAP' for f in result))
            self.assertTrue(any(f.section=='Results' for f in result))
            left=[f for f in result if f.metadata['context_group']==1]
            self.assertGreater(len(left),1)
            for a,b in zip(left,left[1:]): self.assertEqual(a.text[-15:],b.text[:15])

    def test_pdf_cache_policy_change_preserves_originals_and_retrieval(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder))
            with pymupdf.open() as doc:
                for _ in range(2):
                    page=doc.new_page(width=600,height=800)
                    page.insert_textbox(pymupdf.Rect(30,30,550,300), 'Methods\n'+('This is an experimental result. '*30),fontsize=10)
                content=doc.tobytes()
            with patch.dict(os.environ,{'RESEARCHPILOT_CHUNK_SIZE':'220','RESEARCHPILOT_CHUNK_OVERLAP':'40'}):
                paper=index_pdf(store,content,'fixture.pdf')
                initial=extract_assets(store,paper.id)
                rows=store.fragments([paper.id]); baseline={f.id:f.text for f,_,_ in rows}
                active=Retriever.corpus(rows)
                self.assertTrue(active)
                self.assertTrue(all(len(f.text)<=220 for f,_,_ in active))
                self.assertTrue(all(f.metadata.get('context_window') for f,_,_ in active))
                self.assertEqual(extract_assets(store,paper.id),initial)
            # The previous approved study used a v3 asset snapshot.
            initial = {**initial, 'parser_version':'pymupdf-assets-v3'}
            store.save_enrichment(paper.id,initial)
            with patch.dict(os.environ,{'RESEARCHPILOT_CHUNK_SIZE':'160','RESEARCHPILOT_CHUNK_OVERLAP':'20'}):
                changed=extract_assets(store,paper.id)
                rows=store.fragments([paper.id]); new=Retriever.corpus(rows)
                self.assertNotEqual(initial['chunk_policy'],changed['chunk_policy'])
                self.assertEqual(initial['parser_version'],changed['parser_version'])
                self.assertEqual(initial['tables'],changed['tables'])
                self.assertEqual(initial['figures'],changed['figures'])
                self.assertTrue(all(store.fragment(k).text==v for k,v in baseline.items()))
                self.assertTrue(all(len(f.text)<=160 and f.metadata['chunk_overlap']==20 for f,_,_ in new))
                self.assertFalse(set(f.id for f,_,_ in active)&set(f.id for f,_,_ in new))
                self.assertEqual(len(rows),len(store.fragments([paper.id])))
                hits=Retriever.lexical('experimental result',[f for f,_,_ in new])
                self.assertEqual(len(hits),len(new))
                self.assertEqual(TestClient(create_app(Settings(Path(folder)))).get('/api/health').json()['pdf_text_chunking']['size'],160)
