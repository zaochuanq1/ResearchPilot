import asyncio
import hashlib
import tempfile
import unittest
from pathlib import Path

import pymupdf

from researchpilot.documents import index_pdf
from researchpilot.parsers import ParserGateway,ParserConfiguration,grobid_segments
from researchpilot.retrieval import Retriever
from researchpilot.storage import Store


class ParserAdapterTest(unittest.TestCase):
    def test_mineru4_normalization_keeps_table_spans_formula_and_unit_box(self):
        from researchpilot.parser_worker import mineru_segments
        data={'pages':[{'page_idx':0,'blocks':[
            {'type':'table','bbox':[.1,.2,.8,.4],'content':'<table><tr><td rowspan="2">Model</td><td>MAE</td></tr><tr><td>1.2</td></tr></table>'},
            {'type':'equation','bbox':[.1,.5,.8,.6],'content':'y = x^2'},
            {'type':'chart','bbox':[.1,.7,.8,.9],'content':'','captions':[{'content':'Figure 1'}]}]}]}
        parsed=mineru_segments(data)
        self.assertEqual(parsed[0]['metadata']['rows'],[['Model','MAE'],[None,'1.2']])
        self.assertEqual(parsed[1]['metadata']['bbox_scale'],1)
        self.assertEqual(parsed[1]['text'],'y = x^2')
        self.assertEqual(parsed[2]['kind'],'figure')

    def pdf(self):
        with pymupdf.open() as doc:
            doc.new_page(width=300,height=400).insert_text((30,60),'Original page one')
            doc.new_page(width=300,height=400).insert_text((30,60),'Original page two')
            return doc.tobytes()

    def test_missing_dependency_never_counts_as_tool_success(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)); paper=index_pdf(store,self.pdf(),'paper.pdf'); gateway=ParserGateway(store)
            gateway.save('docling',ParserConfiguration(enabled=True))
            self.assertFalse(asyncio.run(gateway.probe('docling'))['ok'])
            result=asyncio.run(gateway.parse(paper.id,'docling'))
            self.assertFalse(result['ok']); self.assertEqual(result['status'],'error')
            self.assertTrue(gateway.runs(paper.id))
            self.assertEqual(store.paper(paper.id).full_text,'indexed')

    def test_adapter_import_maps_subset_pages_keeps_cells_and_old_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)); content=self.pdf(); paper=index_pdf(store,content,'paper.pdf')
            original={f.id:f.text for f,_,_ in store.fragments([paper.id])}
            gateway=ParserGateway(store); gateway.save('docling',ParserConfiguration(enabled=True,primary=True))
            raw={'engine':'docling','version':'fixture','segments':[
                {'page':1,'bbox':[30,90,260,200],'kind':'table','text':'Original cells','metadata':{'rows':[['Time/min','COD/mg/L'],['10','25.5'],['20',None]],'header':['Time/min','COD/mg/L']}},
                {'page':1,'bbox':[30,30,260,80],'kind':'text','text':'New structured paragraph','metadata':{}}]}
            count=gateway.import_result(paper.id,hashlib.sha256(content).hexdigest(),'fixture-run',raw,[2],{1:(0,0,300,400),2:(0,0,300,400)})
            self.assertEqual(count,2)
            rows=store.fragments([paper.id]); added=[f for f,_,_ in rows if f.metadata.get('parser')=='docling']
            self.assertTrue(all(f.page==2 for f in added))
            self.assertIn('mg/L',added[0].text); self.assertIn('25.5',added[0].text)
            self.assertIn('[空/合并单元格]',added[0].text)
            self.assertTrue(all(original[f.id]==f.text for f,_,_ in rows if f.id in original))
            self.assertEqual((store.files/f'{paper.id}.pdf').read_bytes(),content)
            ranked=Retriever.corpus(rows)
            self.assertTrue(all(f.metadata.get('parser')=='docling' for f,_,_ in ranked if f.page==2))
            with self.assertRaises(ValueError):
                gateway.import_result(paper.id,'hash','bad',{'engine':'docling','segments':[{'page':3,'text':'bad'}]},[2],{2:(0,0,300,400)})

    def test_merged_table_headers_are_repeated_in_later_evidence_chunks(self):
        from researchpilot.parser_worker import mineru_segments
        data={'pages':[{'page_idx':0,'blocks':[{'type':'table','bbox':[.1,.2,.8,.6],
            'content':'<table><tr><td rowspan="2">序号</td><td colspan="2">模型 A</td></tr><tr><td>RMSE</td><td>MAE</td></tr>'+''.join(f'<tr><td>{n}</td><td>{n}.1</td><td>{n}.2</td></tr>' for n in range(1,6))+'</table>'}]}]}
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)); content=self.pdf(); paper=index_pdf(store,content,'paper.pdf')
            gateway=ParserGateway(store);gateway.save('mineru',ParserConfiguration(enabled=True,primary=True))
            raw={'engine':'mineru','segments':mineru_segments(data)}
            count=gateway.import_result(paper.id,hashlib.sha256(content).hexdigest(),'table-run',raw,[1],{1:(0,0,300,400)})
            self.assertEqual(count,2)
            rows=sorted((f for f,_,_ in store.fragments([paper.id]) if f.metadata.get('parser_run_id')=='table-run'),key=lambda f:f.metadata['row_start'])
            self.assertEqual(rows[1].metadata['column_headers'],['序号','模型 A / RMSE','模型 A / MAE'])
            self.assertIn('模型 A / RMSE | 模型 A / MAE',rows[1].text)
            self.assertEqual(rows[1].metadata['rows'],[['5','5.1','5.2']])
            self.assertEqual(raw['segments'][0]['metadata']['rows'][0],['序号','模型 A',None])

    def test_uncaptioned_figure_has_source_locator_without_invented_caption(self):
        with tempfile.TemporaryDirectory() as folder:
            store=Store(Path(folder)); content=self.pdf(); paper=index_pdf(store,content,'paper.pdf')
            gateway=ParserGateway(store); gateway.save('docling',ParserConfiguration(enabled=True))
            raw={'engine':'docling','version':'fixture','segments':[
                {'page':1,'bbox':[30,30,260,80],'kind':'figure','text':'','locator':'#/pictures/0','metadata':{'caption':''}}]}
            count=gateway.import_result(paper.id,hashlib.sha256(content).hexdigest(),'figure-run',raw,[2],{1:(0,0,300,400),2:(0,0,300,400)})
            self.assertEqual(count,1)
            figure=next(f for f,_,_ in store.fragments([paper.id]) if f.metadata.get('parser_run_id')=='figure-run')
            self.assertEqual(figure.page,2); self.assertEqual(figure.kind,'figure')
            self.assertEqual(figure.origin,'source'); self.assertTrue(figure.metadata['caption_missing'])
            self.assertEqual(figure.metadata['caption'],''); self.assertTrue(figure.metadata['image_id'])
            self.assertIn('未提取图注',figure.text)
            self.assertEqual((store.files/f'{paper.id}.pdf').read_bytes(),content)

    def test_grobid_tei_structure_and_coordinates_and_abstract_rejection(self):
        xml=b'''<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><body><div><head coords="1,10,20,100,10">Methods</head><p coords="1,10,40,100,30">Original experimental results.</p></div></body></text></TEI>'''
        parsed=grobid_segments(xml)
        self.assertEqual(parsed['engine'],'grobid')
        self.assertEqual(parsed['segments'][1]['bbox'],[10.,40.,110.,70.])
        with self.assertRaises(ValueError): grobid_segments(b'<TEI><abstract>Only abstract</abstract></TEI>')

    def test_remote_service_requires_explicit_upload_authorization(self):
        with tempfile.TemporaryDirectory() as folder:
            gateway=ParserGateway(Store(Path(folder)))
            gateway.save('grobid',ParserConfiguration(enabled=True,base_url='https://example.com'))
            result=asyncio.run(gateway.probe('grobid'))
            self.assertFalse(result['ok'])
            self.assertIn('远程',result['message'])
