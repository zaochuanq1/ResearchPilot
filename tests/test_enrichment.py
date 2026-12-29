import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from researchpilot.documents import index_pdf
from researchpilot.document_enrichment import extract_assets, enrich_pdf
from researchpilot.document_enrichment import CAPTION, _group_panels, _near_caption
from researchpilot.storage import Store


class PDFEnrichmentTest(unittest.TestCase):
    def test_figure_references_are_not_captions_and_multi_panels_are_grouped(self):
        self.assertIsNone(CAPTION.match('图2给出了负荷数据变化曲线。'))
        self.assertTrue(CAPTION.match('图2 负荷数据变化曲线'))
        boxes=[(pymupdf.Rect(x,20,x+100,100),'embedded_image') for x in [0,105,210]]
        caption=(pymupdf.Rect(130,110,180,125),'图3 EMD结果','图3')
        grouped=_group_panels(boxes,[caption])
        self.assertEqual(len(grouped),1)
        self.assertEqual(_near_caption(grouped[0][0],[caption],'figure')[1],'图3')
        independent=[(pymupdf.Rect(0,0,100,80),'embedded_image'),(pymupdf.Rect(110,0,210,80),'embedded_image')]
        captions=[(pymupdf.Rect(10,90,80,100),'图1 A','图1'),(pymupdf.Rect(120,90,200,100),'图2 B','图2')]
        self.assertEqual(len(_group_panels(independent,captions)),2)

    def test_table_cells_units_figure_and_additive_evidence_survive_repeat(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory))
            with pymupdf.open() as doc:
                page = doc.new_page(width=500,height=600)
                page.insert_text((40,40),'Methods and Results')
                page.insert_text((40,90),'Table 1. Experimental conditions')
                for x in [40,180,320]: page.draw_line((x,105),(x,195))
                for y in [105,135,165,195]: page.draw_line((40,y),(320,y))
                for x,y,text in [(45,125,'Time (min)'),(185,125,'COD (mg/L)'),(45,155,'10'),(185,155,'25.5'),(45,185,'20'),(185,185,'12.0')]: page.insert_text((x,y),text)
                page.insert_image(pymupdf.Rect(50,260,250,360),stream=__import__('researchpilot.documents',fromlist=['connection_test_image']).connection_test_image())
                page.insert_text((50,378),'Fig. 1. Removal curve')
                pdf=doc.tobytes()
            paper=index_pdf(store,pdf,'experiment.pdf')
            originals={f.id:f.text for f,_,_ in store.fragments([paper.id])}
            result=extract_assets(store,paper.id)
            self.assertEqual(len(result['figures']),1)
            self.assertEqual(result['figures'][0]['label'],'Fig. 1')
            self.assertEqual(len(result['tables']),1)
            self.assertIn('mg/L',str(result['tables'][0]['header']))
            self.assertIn('25.5',str(result['tables'][0]['rows']))
            self.assertTrue(all(originals[k]==f.text for f,_,_ in store.fragments([paper.id]) if (k:=f.id) in originals))
            count=len(store.fragments([paper.id]))
            self.assertEqual(extract_assets(store,paper.id)['document_id'],result['document_id'])
            self.assertEqual(len(store.fragments([paper.id])),count)
            image=result['figures'][0]
            prior={**image,'evidence_id':'vision:fixture','model':'test','analysis':'Visible trend; values unverified.'}
            async def fake(*args): return prior
            class Manager:
                def connections(self): return [{'id':'v','purpose':'vision','enabled':True}]
            with patch('researchpilot.document_enrichment.analyze_figure',side_effect=fake):
                enriched=asyncio.run(enrich_pdf(store,paper.id,Manager()))
            self.assertEqual(enriched['figures'][0]['status'],'analyzed')
            evidence=next(f for f,_,_ in store.fragments([paper.id]) if f.id=='vision:fixture')
            self.assertEqual(evidence.origin,'model_interpretation')
            self.assertFalse(evidence.metadata['verified'])
            self.assertEqual(evidence.page,1)
            self.assertEqual((store.files/f'{paper.id}.pdf').read_bytes(),pdf)

    def test_scanned_page_has_explicit_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(Path(directory))
            with pymupdf.open() as doc:
                doc.new_page()
                paper=index_pdf(store,doc.tobytes(),'scanned.pdf')
            self.assertTrue(extract_assets(store,paper.id)['warnings'])
