"""Optional parser adapters with real availability, provenance and durable run records."""
import asyncio
import hashlib
import json
import math
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pymupdf
from pydantic import BaseModel, Field, field_validator

from .schema import Fragment, now
from .storage import Store
from .settings import connection_url
from .documents import capture_figure
from .document_enrichment import extract_assets

Engine = Literal['docling','grobid','mineru','paddleocr']


class ParserConfiguration(BaseModel):
    enabled: bool = False
    primary: bool = False
    python_executable: str = ''
    model_dir: str = ''
    config_file: str = ''
    pipeline: Literal['standard','native'] = 'standard'
    base_url: str = ''
    allow_remote: bool = False
    timeout_seconds: int = Field(default=900,ge=30,le=3600)

    @field_validator('base_url')
    @classmethod
    def validate_url(cls,value):
        return connection_url(value,local_mcp=True) if value.strip() else ''


def grobid_segments(content: bytes) -> dict:
    if b'<!ENTITY' in content: raise ValueError('TEI 包含不支持的实体定义。')
    root=ET.fromstring(content)
    ns={'t':'http://www.tei-c.org/ns/1.0'}
    body=root.find('.//t:text/t:body',ns)
    if body is None: raise ValueError('GROBID 没有返回正文，元数据不算全文解析成功。')
    segments=[]
    for index,node in enumerate(body.iter()):
        tag=node.tag.rsplit('}',1)[-1]
        if tag not in {'p','head','figure','table','formula'}: continue
        text=' '.join(''.join(node.itertext()).split())
        if not text: continue
        coords=node.attrib.get('coords','').split(';')
        boxes=[]
        for raw in coords:
            try:
                p,x,y,w,h=map(float,raw.split(',')); boxes.append((int(p),[x,y,x+w,y+h]))
            except (ValueError,TypeError): pass
        page,box=boxes[0] if len({p for p,b in boxes})==1 else (None,None)
        if boxes and page is not None:
            box=[min(b[0] for p,b in boxes),min(b[1] for p,b in boxes),max(b[2] for p,b in boxes),max(b[3] for p,b in boxes)]
        metadata={'tei_tag':tag,'coordinate_missing':page is None}
        rows=[[" ".join(''.join(cell.itertext()).split()) for cell in row] for row in node.findall('.//t:row',ns)]
        if rows: metadata['rows']=rows; metadata['header']=rows[0]
        segments.append({'kind':'table' if tag=='table' or (tag=='figure' and node.attrib.get('type')=='table') else 'figure' if tag=='figure' else 'text',
            'page':page,'bbox':box,'text':text,'locator':node.attrib.get('{http://www.w3.org/XML/1998/namespace}id',f'tei-{index}'),'metadata':metadata})
    return {'engine':'grobid','version':'service','segments':segments,'warnings':['无 coords 的 TEI 片段保留章节定位，不伪造 PDF 页码。']}


def table_column_headers(metadata: dict) -> list[str]:
    """Repeat unambiguous grouped column labels in every evidence chunk."""
    rows=metadata.get('rows') or []
    header=[str(c or '') for c in metadata.get('header', [])]
    spans=metadata.get('spans') or []
    # A first-row header with both merged rows and columns supplies evidence of
    # a multi-row header. Do not infer header depth from arbitrary body spans.
    first=[sp for sp in spans if sp.get('row')==0]
    if not first and metadata.get('cells'):
        spans=[{'row':c['row_start'],'col':c['col_start'],
                'rowspan':c['row_end']-c['row_start'],'colspan':c['col_end']-c['col_start']}
               for c in metadata['cells'] if all(k in c for k in ('row_start','col_start','row_end','col_end'))]
        first=[sp for sp in spans if sp['row']==0]
    if not first or not any(sp.get('colspan',1)>1 for sp in first): return header
    depth=max((sp.get('rowspan',1) for sp in first),default=1)
    if not 1<depth<=min(len(rows),5): return header
    width=max(map(len,rows[:depth]),default=0)
    grid=[[str(rows[y][x] or '') if x<len(rows[y]) else '' for x in range(width)] for y in range(depth)]
    for sp in spans:
        r,c=sp.get('row',-1),sp.get('col',-1)
        if not (0<=r<depth and 0<=c<width):continue
        label=grid[r][c]
        if not label:continue
        for y in range(r,min(depth,r+sp.get('rowspan',1))):
            for x in range(c,min(width,c+sp.get('colspan',1))):
                if not grid[y][x]:grid[y][x]=label
    labels=[]
    for x in range(width):
        parts=list(dict.fromkeys(grid[y][x] for y in range(depth) if grid[y][x]))
        labels.append(' / '.join(parts))
    return labels


class ParserGateway:
    def __init__(self,store: Store):
        self.store=store
        self.slot=asyncio.Semaphore(1)

    def configs(self):
        with self.store.connect() as db:
            saved={r['engine']:json.loads(r['payload']) for r in db.execute('SELECT engine,payload FROM parser_configs')}
        return [saved.get(engine,{'engine':engine,**ParserConfiguration().model_dump(),'last_probe':None,'last_run':None})
                for engine in ['docling','grobid','mineru','paddleocr']]

    def config(self,engine): return next(c for c in self.configs() if c['engine']==engine)

    def save(self,engine,payload: ParserConfiguration):
        config={'engine':engine,**payload.model_dump(),'last_probe':None,'last_run':None}
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if config['primary']:
                for row in db.execute('SELECT engine,payload FROM parser_configs WHERE engine!=?',(engine,)).fetchall():
                    other=json.loads(row['payload']); other['primary']=False
                    db.execute('UPDATE parser_configs SET payload=? WHERE engine=?',(json.dumps(other),row['engine']))
            db.execute('INSERT INTO parser_configs VALUES (?,?) ON CONFLICT(engine) DO UPDATE SET payload=excluded.payload',(engine,json.dumps(config)))
        return config

    def update(self,config,**fields):
        current=self.config(config['engine'])
        if any(current.get(k)!=config.get(k) for k in ['enabled','primary','python_executable','base_url','allow_remote','timeout_seconds','model_dir','config_file','pipeline']): return
        current.update(fields)
        with self.store.connect() as db:
            db.execute('INSERT INTO parser_configs VALUES (?,?) ON CONFLICT(engine) DO UPDATE SET payload=excluded.payload',(config['engine'],json.dumps(current)))

    def executable(self,config):
        default=self.store.directory/'services'/config['engine']/'.venv'/'Scripts'/'python.exe'
        return Path(config['python_executable']).resolve() if config['python_executable'] else default

    def run_record(self,record):
        with self.store.connect() as db:
            db.execute('INSERT INTO parser_runs VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload',
                (record['id'],record['paper_id'],json.dumps(record,ensure_ascii=False)))

    def runs(self,paper_id):
        with self.store.connect() as db:
            rows=db.execute('SELECT payload FROM parser_runs WHERE paper_id=? ORDER BY rowid DESC',(paper_id,)).fetchall()
        return [json.loads(r['payload']) for r in rows]

    def choose(self,paper):
        configs=[c for c in self.configs() if c['enabled']]
        if not configs:return None
        explicit=next((c for c in configs if c.get('primary')),None)
        with pymupdf.open(self.store.files/f'{paper.id}.pdf') as pdf:
            sample=list(pdf)[:5]
            scanned=not sample or sum(len(p.get_text().strip()) for p in sample)<50*len(sample)
            complex_layout=sum(len(p.get_image_info()) for p in sample)>=3 or any('∑' in p.get_text() for p in sample)
        order=['paddleocr'] if scanned else ['mineru','docling'] if complex_layout else ['docling','mineru']
        selected=next((c for name in order for c in configs if c['engine']==name),None)
        return selected if scanned else explicit or selected

    async def probe(self,engine):
        config=self.config(engine)
        result={'at':now(),'ok':False,'state':'unconfigured','message':'未安装或未配置。'}
        try:
            if engine=='grobid':
                if not config['base_url']: raise ValueError('请配置本地 GROBID 服务地址；当前没有运行服务。')
                if urlsplit(config['base_url']).hostname not in {'localhost','127.0.0.1','::1'} and not config['allow_remote']:
                    raise ValueError('尚未授权向远程 GROBID 上传论文。')
                async with httpx.AsyncClient(timeout=5) as client:
                    response=await client.get(config['base_url']+'/api/isalive'); response.raise_for_status()
                    if response.text.strip().lower() not in {'true','alive','"true"'}: raise ValueError('服务未返回有效 GROBID 健康响应。')
                result.update(ok=True,state='service_reachable',message='真实健康检查通过；尚不代表 PDF 解析验收通过。')
            else:
                executable=self.executable(config)
                if not executable.is_file(): raise ValueError('隔离 Python 环境尚未安装。')
                process=await asyncio.create_subprocess_exec(str(executable),str(Path(__file__).with_name('parser_worker.py')),
                    '--engine',engine,'--probe',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                try: out,_=await asyncio.wait_for(process.communicate(),30)
                except BaseException:
                    if process.returncode is None: process.kill(); await process.wait()
                    raise
                if process.returncode: raise ValueError('解析依赖检查失败。')
                info=json.loads(out)
                result.update(ok=info['installed'],state='installed' if info['installed'] else 'dependency_missing',
                    version=info['version'],message='依赖已安装，等待真实 PDF 验收。' if info['installed'] else '环境存在，但解析包尚未安装。')
        except (OSError,ValueError,httpx.HTTPError) as error:
            result.update(state='unavailable',message=str(error) if isinstance(error,ValueError) else '服务不可达或检查失败。')
        self.update(config,last_probe=result)
        return result

    async def parse(self,paper_id: str,engine: Engine,pages: list[int] | None = None):
        config=self.config(engine)
        if not config['enabled']: raise ValueError('此解析工具尚未启用。')
        paper=self.store.paper(paper_id)
        path=self.store.files/f'{paper_id}.pdf'
        if paper is None or not path.is_file(): raise ValueError('需要已保存的论文 PDF。')
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        signature=hashlib.sha256(json.dumps({k:v for k,v in config.items() if k not in {'last_probe','last_run'}},sort_keys=True).encode()).hexdigest()
        selected=sorted(set(pages)) if pages else None
        for previous in self.runs(paper_id):
            if previous.get('ok') and previous.get('document_id')==digest and previous.get('engine')==engine and previous.get('pages')==selected and previous.get('config_signature')==signature:
                return {**previous,'reused':True}
        async with self.slot:
            for previous in self.runs(paper_id):
                if previous.get('ok') and previous.get('document_id')==digest and previous.get('engine')==engine and previous.get('pages')==selected and previous.get('config_signature')==signature:
                    return {**previous,'reused':True}
            run_id=uuid4().hex[:20]; directory=self.store.directory/'parser-runs'/run_id; directory.mkdir(parents=True)
            record={'id':run_id,'paper_id':paper_id,'engine':engine,'document_id':digest,'pages':selected,
                    'config_signature':signature,'created':now(),'ok':False,'status':'running'}
            self.run_record(record); started=time.monotonic()
            try:
                with pymupdf.open(path) as original:
                    if selected and any(not 1<=p<=len(original) for p in selected): raise ValueError('选择的解析页码无效。')
                    mapping=selected or list(range(1,len(original)+1))
                    sizes={n+1:tuple(original[n].rect) for n in range(len(original))}
                    if selected:
                        with pymupdf.open() as cropped:
                            for p in selected: cropped.insert_pdf(original,from_page=p-1,to_page=p-1)
                            path=directory/'input.pdf'; cropped.save(path)
                if engine=='grobid':
                    probe=await self.probe(engine)
                    if not probe['ok']: raise ValueError(probe['message'])
                    async with httpx.AsyncClient(timeout=config['timeout_seconds']) as client:
                        with path.open('rb') as file:
                            fields=[('input',(path.name,file,'application/pdf')),*[('teiCoordinates',(None,value)) for value in ['p','head','figure','table','formula']]]
                            response=await client.post(config['base_url']+'/api/processFulltextDocument',files=fields,
                                data={'consolidateHeader':'0','consolidateCitations':'0'})
                    response.raise_for_status()
                    if response.status_code!=200 or len(response.content)>60*1024*1024: raise ValueError('GROBID 未返回有效全文结构。')
                    (directory/'original.tei.xml').write_bytes(response.content)
                    result=grobid_segments(response.content)
                    (directory/'result.json').write_text(json.dumps(result,ensure_ascii=False),encoding='utf8')
                else:
                    executable=self.executable(config)
                    if not executable.is_file(): raise ValueError('此工具的隔离环境尚未安装。')
                    env={**os.environ,'PYTHONIOENCODING':'utf-8','HF_HUB_DISABLE_TELEMETRY':'1','DO_NOT_TRACK':'1',
                        'OMP_NUM_THREADS':'4','MKL_NUM_THREADS':'4','HF_HOME':str(self.store.directory/'services'/'model-cache'/'huggingface')}
                    with (directory/'worker.log').open('wb') as log:
                        process=await asyncio.create_subprocess_exec(str(executable),str(Path(__file__).with_name('parser_worker.py')),
                            '--engine',engine,'--input',str(path),'--output',str(directory),
                            '--model-dir',config.get('model_dir',''),'--config-file',config.get('config_file',''),
                            '--pipeline',config.get('pipeline','standard'),env=env,stdout=log,stderr=log)
                        try: await asyncio.wait_for(process.wait(),config['timeout_seconds'])
                        except BaseException:
                            if process.returncode is None: process.kill(); await process.wait()
                            raise
                    if process.returncode: raise ValueError(f'{engine} 解析失败，原始文件和本次 worker.log 已保留。')
                    output=directory/'result.json'
                    if not output.is_file() or output.stat().st_size>60*1024*1024: raise ValueError('解析输出缺失或超出限制。')
                    result=json.loads(output.read_text(encoding='utf8'))
                count=await asyncio.to_thread(self.import_result,paper_id,digest,run_id,result,mapping,sizes)
                if not count: raise ValueError('工具没有返回可用证据；未标记解析成功。')
                record.update(ok=True,status='completed',segment_count=count,version=result['version'],warnings=result.get('warnings',[]),artifact=f'parser-runs/{run_id}/result.json')
                if paper.full_text in {'available','needs_ocr'}:
                    paper.full_text='indexed'
                    paper.full_text_note=f'{engine} 已建立证据。' + ('仅解析选定页码：'+','.join(map(str,selected)) if selected else '')
                    self.store.put_paper(paper)
            except asyncio.CancelledError:
                record.update(status='cancelled',error='解析被中断，原始文件和已有结果已保留。'); raise
            except (ValueError,OSError,TimeoutError,httpx.HTTPError) as error:
                record.update(status='error',error=str(error) if isinstance(error,ValueError) else '解析服务失败或超时，详情见本次本地日志。')
            except Exception as error:
                record.update(status='error',error='解析输出格式异常，原件和本次日志已保留。',error_kind=type(error).__name__)
            finally:
                record['elapsed_ms']=round((time.monotonic()-started)*1000); self.run_record(record)
                self.update(config,last_run={k:v for k,v in record.items() if k not in {'config_signature'}})
            return record

    def import_result(self,paper_id,digest,run_id,result,mapping,sizes):
        engine=result['engine']; fragments=[]
        assets=extract_assets(self.store,paper_id)
        for index,item in enumerate(result['segments']):
            local=item.get('page')
            if local is not None and (type(local) is not int or not 1<=local<=len(mapping)):
                raise ValueError('解析器返回页码超出本次原始页面范围。')
            page=mapping[local-1] if local is not None else None
            box=item.get('bbox')
            if box and page:
                if len(box)!=4 or not all(type(x) in (int,float) and math.isfinite(x) for x in box): raise ValueError('解析器返回无效坐标。')
                if item.get('metadata',{}).get('normalized_bbox'):
                    rect=sizes[page]; scale=item['metadata'].get('bbox_scale',1000)
                    box=[box[0]*rect[2]/scale,box[1]*rect[3]/scale,box[2]*rect[2]/scale,box[3]*rect[3]/scale]
                rect=pymupdf.Rect(box)&pymupdf.Rect(sizes[page])
                if rect.is_empty: raise ValueError('解析坐标不在原始 PDF 页面内。')
                box=tuple(rect)
            else: box=(0,0,0,0)
            text=item.get('text') or ''; kind=item.get('kind','text')
            metadata={**item.get('metadata',{}),'parser':engine,'parser_run_id':run_id,'document_id':digest,
                      'parser_preferred':self.config(engine).get('primary',False),'coordinate_missing':not any(box)}
            if kind=='figure' and page and any(box):
                original=capture_figure(self.store,paper_id,page,box)
                if not any(f['page']==page and (pymupdf.Rect(f['bbox'])&pymupdf.Rect(box)).get_area()/max(1,min(pymupdf.Rect(f['bbox']).get_area(),pymupdf.Rect(box).get_area()))>.8 for f in assets['figures']):
                    assets['figures'].append({**original,'source_kind':engine,'caption':text,'label':'','status':'extracted','analysis_id':None})
                metadata.update(image_id=original['image_id'],image_url=original['image_url'])
                # An uncaptained source image still needs a stable evidence ID and locator.
                # This is an artifact description, not a model interpretation or a claimed caption.
                if not text.strip():
                    metadata['caption_missing']=True
                    text=f'原文第 {page} 页图片区域（解析器未提取图注；请查看原图）'
            if kind=='table' and metadata.get('rows'):
                metadata['column_headers']=table_column_headers(metadata)
                assets['tables'].append({'table_id':f'{engine}:{run_id}:{index}','page':page,'bbox':box,'label':'','caption':metadata.get('caption',''),
                    'header':metadata.get('header',[]),'column_headers':metadata['column_headers'],'rows':metadata['rows'],'row_labels':[],'parser':engine})
            chunks=[]
            rows=metadata.get('rows') if kind=='table' else None
            if rows:
                for offset in range(0,len(rows),6):
                    chunks.append((offset,'\n'.join([metadata.get('caption',''),' | '.join(metadata.get('column_headers',[])),
                        *[' | '.join('[空/合并单元格]' if c is None else str(c) for c in row) for row in rows[offset:offset+6]]]),
                        {**metadata,'rows':rows[offset:offset+6],'cells':[],'row_start':offset}))
            else:
                chunks=[(start,text[max(0,start-100):start+1400],metadata) for start in range(0,len(text),1400)]
            for start,chunk,meta in chunks:
                fragments.append(Fragment(id=f'{paper_id}:{engine}:{run_id}:{index}:{start}',paper_id=paper_id,page=page,bbox=box,
                    kind=kind,locator=item.get('locator',''),text=chunk,metadata=meta))
        self.store.append_evidence(fragments); self.store.save_enrichment(paper_id,assets)
        return len(fragments)
