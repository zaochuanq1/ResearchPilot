"""Isolated optional parser process; never import heavy parsers in the API server."""
import argparse
import importlib.metadata
import importlib.util
import json
import os
import re
from pathlib import Path


def docling_parse(source, output, pipeline='standard', model_dir=''):
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, AcceleratorOptions, AcceleratorDevice
    options=PdfPipelineOptions(do_ocr=False,do_table_structure=True)
    if model_dir:options.artifacts_path=Path(model_dir)
    options.accelerator_options=AcceleratorOptions(num_threads=4,device=AcceleratorDevice.CPU)
    if pipeline=='native':
        from docling.pipeline.native_pdf_pipeline import NativePdfPipeline
        option=PdfFormatOption(pipeline_cls=NativePdfPipeline)
    else:
        option=PdfFormatOption(pipeline_options=options)
    result=DocumentConverter(format_options={InputFormat.PDF:option}).convert(source)
    doc=result.document
    (output/'docling-original.json').write_text(json.dumps(doc.export_to_dict(),ensure_ascii=False),encoding='utf8')
    segments=[]
    for item,_ in doc.iterate_items():
        kind=str(item.label.value)
        if not getattr(item,'prov',None): continue
        prov=item.prov[0]; box=prov.bbox; page=prov.page_no
        height=doc.pages[page].size.height
        bbox=[box.l,height-box.t,box.r,height-box.b] if str(box.coord_origin.value)=='BOTTOMLEFT' else [box.l,box.t,box.r,box.b]
        bbox=[min(bbox[0],bbox[2]),min(bbox[1],bbox[3]),max(bbox[0],bbox[2]),max(bbox[1],bbox[3])]
        text=getattr(item,'text','') or ''
        meta={'docling_label':kind,'docling_ref':item.self_ref}
        if kind=='table':
            data=item.data
            rows=[[None]*data.num_cols for _ in range(data.num_rows)]
            spans=[]
            for cell in data.table_cells:
                r,c=cell.start_row_offset,cell.start_col_offset
                if 0<=r<len(rows) and 0<=c<len(rows[r]): rows[r][c]=cell.text
                spans.append({'row_start':r,'row_end':cell.end_row_offset,'col_start':c,'col_end':cell.end_col_offset,'text':cell.text})
            meta.update(rows=rows,cells=spans,header=rows[0] if rows else [])
            text='\n'.join(' | '.join('[空/合并单元格]' if c is None else c for c in row) for row in rows)
        if kind=='picture' or kind=='table':
            captions=[ref.resolve(doc).text for ref in getattr(item,'captions',[]) if hasattr(ref.resolve(doc),'text')]
            meta['caption']='\n'.join(captions)
            text=meta['caption']+'\n'+text
        if not text.strip() and kind!='picture': continue
        segments.append({'kind':'table' if kind=='table' else 'figure' if kind=='picture' else 'text',
            'page':page,'bbox':bbox,'text':text.strip(),'locator':item.self_ref,'metadata':meta})
    return segments,[]


def paddle_parse(source, output, model_dir):
    import pypdfium2 as pdfium
    from paddleocr import PaddleOCR
    model_dir=Path(model_dir)
    for name in ['PP-OCRv6_medium_det','PP-OCRv6_medium_rec']:
        if not (model_dir/name/'inference.pdiparams').is_file(): raise RuntimeError('本地 PaddleOCR 模型不完整；不会自动下载。')
    ocr=PaddleOCR(text_detection_model_name='PP-OCRv6_medium_det',text_detection_model_dir=str(model_dir/'PP-OCRv6_medium_det'),
        text_recognition_model_name='PP-OCRv6_medium_rec',text_recognition_model_dir=str(model_dir/'PP-OCRv6_medium_rec'),
        use_doc_orientation_classify=False,use_doc_unwarping=False,use_textline_orientation=False,device='cpu',enable_mkldnn=False)
    pdf=pdfium.PdfDocument(source)
    segments=[]
    for index in range(len(pdf)):
        page=pdf[index]; width,height=page.get_size()
        image=page.render(scale=2).to_pil(); path=output/f'ocr-page-{index+1}.png'; image.save(path)
        for result in ocr.predict(input=str(path)):
            raw=result.json
            (output/f'paddle-page-{index+1}.json').write_text(json.dumps(raw,ensure_ascii=False),encoding='utf8')
            data=raw.get('res',raw)
            for n,(text,score,poly) in enumerate(zip(data['rec_texts'],data['rec_scores'],data['rec_polys'])):
                xs=[p[0]/2 for p in poly]; ys=[p[1]/2 for p in poly]
                segments.append({'kind':'text','page':index+1,'bbox':[min(xs),min(ys),max(xs),max(ys)],'text':text,
                    'locator':f'ocr-page-{index+1}-line-{n}','metadata':{'ocr':True,'confidence':float(score),'pixel_scale':2}})
        page.close()
    pdf.close()
    return segments,['OCR 是机器识别，低置信度字符、公式和单位须核对原图。']


def mineru_parse(source, output):
    from mineru.model.registry import model_repos_for_tier,model_path_exists
    missing=[str(p.local_path()) for repo in model_repos_for_tier('standard') for p in repo.required_paths() if not model_path_exists(p)]
    if missing: raise RuntimeError('MinerU 标准模型缺失，未下载：'+'; '.join(missing))
    from mineru.parser import parse
    parsed=parse(source,tier='standard',image_analysis=False)
    (output/'mineru-original.json').write_text(json.dumps(parsed.to_dict(),ensure_ascii=False),encoding='utf8')
    structured=parsed.structured_content()
    (output/'mineru-structured.json').write_text(json.dumps(structured,ensure_ascii=False),encoding='utf8')
    return mineru_segments(structured),[]


def mineru_segments(structured):
    from html.parser import HTMLParser
    class Table(HTMLParser):
        def __init__(self): super().__init__();self.grid={};self.row=-1;self.cell=None;self.spans=[]
        def handle_starttag(self,tag,attrs):
            if tag=='tr': self.row+=1;self.col=0
            if tag in {'td','th'}:
                while (self.row,self.col) in self.grid:self.col+=1
                a=dict(attrs);self.cell=[self.row,self.col,int(a.get('rowspan','1')),int(a.get('colspan','1')),[]]
        def handle_data(self,data):
            if self.cell:self.cell[-1].append(data)
        def handle_endtag(self,tag):
            if tag in {'td','th'} and self.cell:
                r,c,rs,cs,parts=self.cell;text=''.join(parts).strip()
                for y in range(r,r+rs):
                    for x in range(c,c+cs):self.grid[y,x]=text if (y,x)==(r,c) else None
                self.spans.append({'row':r,'col':c,'rowspan':rs,'colspan':cs});self.cell=None
        def rows(self):
            return [[self.grid.get((r,c)) for c in range(max(x for y,x in self.grid)+1)] for r in range(max(y for y,x in self.grid)+1)] if self.grid else []
    segments=[]
    for page in structured['pages']:
      for n,item in enumerate(page['blocks']):
        kind=item['type'];text=item.get('content') or ''
        if not isinstance(text,str):text=json.dumps(text,ensure_ascii=False)
        captions='\n'.join(c.get('content','') for c in item.get('captions',[]))
        meta={'mineru_type':kind,'normalized_bbox':True,'bbox_scale':1,'caption':captions}
        if kind=='table':
            if '<table' in text.lower():
                table=Table();table.feed(text);meta.update(rows=table.rows(),spans=table.spans,raw_html=text)
            else:meta['rows']=[[c.strip() for c in line.strip().strip('|').split('|')] for line in text.splitlines() if '|' in line and not re.fullmatch(r'[\s|:\-]+',line)]
            meta['header']=(meta.get('rows') or [[]])[0]
        segments.append({'kind':'table' if kind=='table' else 'figure' if kind in {'image','chart'} else 'text',
            'page':page['page_idx']+1,'bbox':item.get('bbox'),'text':(captions+'\n'+text).strip(),
            'locator':f'mineru-p{page["page_idx"]+1}-{n}','metadata':meta})
    return segments


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--engine',required=True,choices=['docling','paddleocr','mineru'])
    parser.add_argument('--probe',action='store_true')
    parser.add_argument('--input'); parser.add_argument('--output')
    parser.add_argument('--model-dir',default='');parser.add_argument('--config-file',default='');parser.add_argument('--pipeline',default='standard',choices=['native','standard'])
    args=parser.parse_args()
    found=importlib.util.find_spec(args.engine) is not None
    if args.probe:
        print(json.dumps({'installed':found,'version':importlib.metadata.version(args.engine) if found else None}))
        return
    if not found: raise RuntimeError('解析依赖尚未安装。')
    output=Path(args.output); output.mkdir(parents=True,exist_ok=True)
    source=Path(args.input).resolve()
    os.environ.update(HF_HUB_OFFLINE='1',TRANSFORMERS_OFFLINE='1',MINERU_MODEL_SOURCE='local',MINERU_MODEL_ONNX_DEVICE='cpu')
    if args.config_file:os.environ['MINERU_CONFIG']=args.config_file
    if args.model_dir and args.engine=='mineru':os.environ['MINERU_MODEL_BASE_DIR']=args.model_dir
    if args.engine=='docling':segments,warnings=docling_parse(source,output,args.pipeline,args.model_dir)
    elif args.engine=='paddleocr':segments,warnings=paddle_parse(source,output,args.model_dir)
    else:segments,warnings=mineru_parse(source,output)
    if not segments: raise RuntimeError('解析工具没有返回正文、表格或图片位置。')
    payload={'engine':args.engine,'version':importlib.metadata.version(args.engine),'segments':segments,'warnings':warnings}
    (output/'result.json').write_text(json.dumps(payload,ensure_ascii=False),encoding='utf8')


if __name__=='__main__': main()
