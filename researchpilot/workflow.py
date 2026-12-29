import asyncio
import hashlib
import json
import time
from collections.abc import Callable
from itertools import zip_longest
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from .documents import PDFError, index_pdf, index_structured, usable_pdf_file
from .document_enrichment import enrich_pdf
from .model import ResearchModel, ModelError
from .performance import ExecutionPolicy, model_paper_id
from .retrieval import Retriever
from .schema import Analysis, Audit, Comparison, Experiment, Fragment, Issue, Paper, Plan, Report, Screening, StudyRequest, now
from .sources import SourceUnavailable, ToolRouter, merge_papers, obtain_pdf, browser_acquisition_providers
from .storage import Store


class WorkState(TypedDict, total=False):
    plan: Plan
    papers: list[Paper]
    coverage: list[dict]
    paper_evidence: list[Fragment]
    accepted_evidence: list[Fragment]
    cross_evidence: list[Fragment]
    paper_index: int
    paper_version: int
    paper_analyses: list[dict]
    paper_report: Report
    resume_node: str
    paper_next: str
    paper_analysis: Analysis
    allow_partial: bool
    paper_audit: Audit
    comparison: Comparison
    report: Report
    report_audit: Audit
    report_version: int
    report_retry_cycle: int
    audit_log: list[dict]
    status: str
    no_analysis_reason: str
    paper_error: str
    paper_retrieval: str


RETURN_LIMIT = 2


def as_dict(items):
    return [item.model_dump(mode="json") for item in items]


def merge_experiments(items: list[Experiment]) -> list[Experiment]:
    """Merge duplicate extraction records, not distinct experiments or replicates."""
    merged={}
    for item in items:
        # A condition that simply repeats the metric label adds no experimental condition.
        conditions={k:v for k,v in item.conditions.items()
                    if not (k in {'评价指标','指标','metric'} and v.strip()==item.metric.strip())}
        key=(item.group,item.metric,item.value,item.unit,tuple(sorted(conditions.items())))
        previous=merged.get(key)
        if previous is None:
            merged[key]=item.model_copy(update={'conditions':conditions})
        else:
            merged[key]=previous.model_copy(update={'evidence':list(dict.fromkeys(previous.evidence+item.evidence))})
    return list(merged.values())


def model_evidence(fragments: list[Fragment]) -> list[dict]:
    return [fragment.model_dump(include={"id", "paper_id", "page", "section", "kind", "text", "locator", "origin", "metadata"}) for fragment in fragments]


def patch_targeted_output(prior, new, audit, prefix):
    """Only replace explicitly targeted top-level fields; ambiguous audits get full repair."""
    if not prior or not audit.issues:
        return new
    fields=set()
    for issue in audit.issues:
        target=issue.target.strip().lower()
        if prefix=='single_report' and not target.startswith('single_report.'):
            return new
        if prefix!='single_report' and not target.startswith(prefix+'.'):
            # Explicit issues in a different role/report do not change this role.
            if target.startswith(('paper_analysis.','method_data.','single_report.')) or target in {'method_data','single_report'} and target!=prefix:
                continue
            return new
        field=target[len(prefix)+1:].split('.',1)[0].split('[',1)[0]
        if field not in type(new).model_fields:
            return new
        fields.add(field)
    if not fields:return new
    original=type(new).model_validate(prior)
    return original.model_copy(update={field:getattr(new,field) for field in fields})


def invalid_ids(value: Any, evidence: list[Fragment]) -> set[str]:
    valid = {item.id for item in evidence}
    def scan(item: Any) -> set[str]:
        if isinstance(item, dict):
            cited = set(item.get("evidence", [])) - valid
            return cited | set().union(*(scan(value) for key, value in item.items() if key != "evidence"))
        if isinstance(item, list):
            return set().union(*(scan(value) for value in item))
        return set()
    return scan(value.model_dump())


def reconcile(audit: Audit, output: Any, evidence: list[Fragment], target: str) -> Audit:
    valid = {item.id for item in evidence}
    issues = [issue.model_copy(update={"evidence": [item for item in issue.evidence if item in valid]}) for issue in audit.issues]
    unknown = invalid_ids(output, evidence)
    if unknown:
        issues.append(Issue(reason=f"引用了 {len(unknown)} 个不在提供证据中的编号。", target=target))
    origins = {f.id:f.origin for f in evidence}
    for experiment in output.model_dump().get('experiments', []):
        if experiment.get('evidence') and all(origins.get(i)=='model_interpretation' for i in experiment['evidence']):
            issues.append(Issue(reason='实验数值仅引用模型图表估读，缺少原文数值证据。',target=target))
    if not audit.approved and not issues:
        issues.append(Issue(reason="审核未通过，模型未说明原因。", target=target))
    return Audit(approved=audit.approved and not issues, issues=issues)


class StudyWorkflow:
    def __init__(self, store: Store, study_id: str, request: StudyRequest, model: ResearchModel,
                 router: ToolRouter, retriever: Retriever, cancelled: Callable[[], bool], api_management=None, parser_gateway=None):
        self.store = store
        self.study_id = study_id
        self.request = request
        self.model = model
        self.router = router
        self.retriever = retriever
        self.cancelled = cancelled
        self.api_management = api_management
        self.parser_gateway = parser_gateway
        self.policy = ExecutionPolicy.from_env()
        self.text_slot = asyncio.Semaphore(self.policy.text_concurrency)
        self.retrieval_slot = asyncio.Lock()

    def step(self, key: str, message: str):
        if self.cancelled():
            raise asyncio.CancelledError
        self.store.event(self.study_id, key, message)

    async def plan(self, _: WorkState) -> dict:
        self.step("planner", "Planner 正在整理研究问题与检索范围。")
        plan = await self.model.ask("Planner", "拆分研究问题，输出两到三条简短检索词和纳入标准。保留用户语言和专业缩写，再给一个英文对应词。每条必须有明确的研究对象，优先使用人名、书名或专有术语。主题太宽时，分别给有代表性的具体对象。多词专名用双引号，例如检索中国名著时使用“红楼梦”或英文 \"Dream of the Red Chamber\"，避免单独检索 research、literature 等泛词。",
                                    {**self.request.model_dump(),'plan_requirements':'提供研究范围scope和排除标准exclusion；不得引入独立Research Gap步骤。'}, Plan)
        self.store.update_study(self.study_id, plan=plan.model_dump())
        return {"plan": plan}

    async def search(self, state: WorkState) -> dict:
        self.step("search", "Search 正在汇总上传论文并查询选定来源。")
        uploaded = [self.store.paper(paper_id) for paper_id in self.request.paper_ids]
        papers = [paper for paper in uploaded if paper]
        coverage: list[dict] = []
        batches: list[tuple[dict, list[Paper]]] = []
        queries = list(dict.fromkeys(query.strip()[:400] for query in state["plan"].queries if query.strip()))[:3] or [self.request.question[:400]]
        for provider in dict.fromkeys(self.request.providers):
            for query in queries:
                self.step("search", f"尝试查询 {provider}。")
                row = {"source": provider, "query": query}
                coverage.append(row)
                try:
                    found = await self.router.search(provider, query, self.request)
                    found = [paper for paper in found if not (
                        paper.year and ((self.request.year_from and paper.year < self.request.year_from)
                                        or (self.request.year_to and paper.year > self.request.year_to)))]
                    row["count"] = len(found)
                    batches.append((row, found))
                except SourceUnavailable as error:
                    row["error"] = str(error)
                    break
                except httpx.HTTPStatusError as error:
                    row["error"] = f"HTTP {error.response.status_code}"
                    if error.response.status_code in {401, 403, 429}:
                        break
                except (httpx.RequestError, ValueError, TypeError, KeyError) as error:
                    row["error"] = str(error) if type(error) is ValueError else "连接失败或服务返回格式异常。"
                    break
        for group in zip_longest(*(found for _, found in batches)):
            papers.extend(paper for paper in group if paper is not None)
        merged = merge_papers(papers)
        uploaded_ids = set(self.request.paper_ids)
        candidates = [paper for paper in merged if paper.id not in uploaded_ids]
        relevant = set()
        reasons = {}
        if candidates:
            self.step("screen", "Search 正在按研究计划筛选检索结果。")
            screen = await self.model.ask("Search", "只保留标题或摘要明确涉及用户研究对象的文献，按相关度排列原始 ID，并在 reasons 中为每个输入 ID 给出简短筛选理由。仅共享泛词、研究不同国家或时代、改用其他对象的文章排除。若看不出相关性，可以返回空列表。",
                                          {"question": self.request.question, "inclusion": state["plan"].inclusion,
                                           "exclusion":state['plan'].exclusion,'scope':state['plan'].scope,
                                           "papers": [{"id": paper.id, "title": paper.title, "abstract": paper.abstract[:400],
                                                       "year": paper.year} for paper in candidates[:36]]}, Screening)
            reasons = screen.reasons
            rank = {paper_id: index for index, paper_id in enumerate(screen.relevant_paper_ids)}
            relevant = {paper.id for paper in candidates[:36] if paper.id in rank}
            merged.sort(key=lambda paper: -1 if paper.id in uploaded_ids else rank.get(paper.id, len(rank)))
        for row, found in batches:
            row["relevant_count"] = len({paper.id for paper in found} & relevant)
        for index, paper in enumerate(merged):
            current = self.store.paper(paper.id)
            if current:
                paper = merge_papers([current, paper])[0]
                merged[index] = paper
            self.store.put_paper(paper)
        recommended = [paper.id for paper in merged if paper.id in uploaded_ids or paper.id in relevant]
        screening = {paper.id: {"recommended": paper.id in recommended,
                     "reason": reasons.get(paper.id) or ("用户导入的论文。" if paper.id in uploaded_ids
                         else "初筛建议纳入。" if paper.id in relevant else "初筛未推荐，可查看原文后手动纳入。")}
                     for paper in merged}
        self.store.update_study(self.study_id, papers=as_dict(merged), coverage=coverage,
                                screening=screening, recommended_paper_ids=recommended)
        return {"papers": merged, "coverage": coverage}

    async def acquire(self, paper_ids: list[str], channel: str = 'auto') -> None:
        for paper_id in paper_ids:
            paper = self.store.paper(paper_id)
            cached = self.store.files / f'{paper.id}.{paper.full_text_format}'
            if paper.full_text in {"available", "indexed", "needs_ocr"} and (
                    usable_pdf_file(cached) if paper.full_text_format == 'pdf' else cached.is_file() and cached.stat().st_size > 0):
                continue
            attempts = list(paper.acquisition_attempts)
            channels = []
            if self.request.fetch_open_full_text and channel == 'auto':
                if hasattr(self.router, "acquire_via_mcp") and getattr(self.router, "gateway", None):
                    channels.append(("Paper MCP", '', lambda: self.router.acquire_via_mcp(self.store, paper)))
                if paper.open_pdf_url:
                    channels.append(("开放 PDF", '', lambda: obtain_pdf(self.store, paper)))
                if (paper.doi.startswith(("10.1016/","10.1006/")) or any(s.provider=='sciencedirect' for s in paper.sources)) and hasattr(self.router, "elsevier_full_text"):
                    channels.append(("Elsevier API", '', lambda: self.router.elsevier_full_text(self.store, paper)))
            browser_providers = browser_acquisition_providers(paper, self.request.providers)
            if (self.request.fetch_open_full_text or channel == 'browser') and hasattr(self.router, 'browser_full_text'):
                for provider in browser_providers:
                    channels.append(('Browser MCP', provider,
                                     lambda p=provider: self.router.browser_full_text(self.store, paper, p)))
            # A retry explores previously unattempted routes before repeating failed ones.
            attempted = {(row['channel'], row.get('provider', '')) for row in attempts}
            channels.sort(key=lambda row: (row[0], row[1]) in attempted)
            for route, provider, acquire in channels:
                label = route + (' · ' + ('知网' if provider == 'cnki' else 'ScienceDirect') if provider else '')
                self.step("fulltext", f"{label} 正在获取全文：{paper.title[:80]}" + ('；缺少文章链接时先按 DOI/完整标题核对。' if provider else ''))
                try:
                    paper = await acquire()
                    if paper.full_text not in {'available', 'indexed', 'needs_ocr'} or not (self.store.files / f'{paper.id}.{paper.full_text_format}').is_file():
                        raise PDFError('渠道未生成可验证的完整全文文件。')
                    attempts.append({"channel": route, "provider": provider, "at": now(), "ok": True, "format": paper.full_text_format})
                    paper.acquisition_attempts = attempts
                    self.store.put_paper(paper)
                    break
                except (PDFError, httpx.HTTPError, ValueError, OSError) as error:
                    reason = f"HTTP {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else str(error) if isinstance(error, (PDFError, SourceUnavailable)) else "来源连接失败或调用超时。"
                    attempts.append({"channel": route, "provider": provider, "at": now(), "ok": False, "reason": reason})
                    paper.acquisition_attempts = attempts
                    self.store.put_paper(paper)
                    self.step('fulltext', f'{label} 未成功：{reason}。将继续检查其他允许的获取渠道。')
            if paper.full_text not in {"available", "indexed", "needs_ocr"} or not (self.store.files / f'{paper.id}.{paper.full_text_format}').is_file():
                paper.full_text_note = "；".join(f"{row['channel']}：{row.get('reason', '失败')}" for row in attempts[-4:]) or "目前仅有元数据或摘要，尚未取得完整全文。"
                if not browser_providers:
                    paper.full_text_note += '；本研究未选择浏览器网站，未擅自使用其他网站或登录会话。'
                if attempts:
                    paper.full_text = "failed"
            self.store.put_paper(paper)
        self.refresh_papers()

    def refresh_papers(self) -> None:
        result = self.store.study(self.study_id)["result"]
        papers = [self.store.paper(item["id"]) for item in result.get("papers", [])]
        self.store.update_study(self.study_id, papers=as_dict([paper for paper in papers if paper]))

    async def parse(self, paper_ids: list[str]) -> list[Paper]:
        parsed = []
        for paper_id in paper_ids:
            paper = self.store.paper(paper_id)
            if paper.full_text != "indexed":
                self.step("parse", f"解析用户选定的全文：{paper.title[:80]}")
                try:
                    if paper.full_text_format == "pdf":
                        path = self.store.files / f"{paper.id}.pdf"
                        paper = await asyncio.to_thread(index_pdf, self.store, path.read_bytes(), paper.title, paper)
                    else:
                        paper = await asyncio.to_thread(index_structured, self.store, paper)
                except (PDFError, OSError):
                    paper.full_text = "failed"
                    paper.full_text_note = "全文解析失败，原始文件已保留，可重试。"
                    self.store.put_paper(paper)
            if self.parser_gateway and paper.full_text_format=='pdf':
                primary=self.parser_gateway.choose(paper)
                if primary:
                    self.step('parser_tool',f'正在使用 {primary["engine"]} 解析：{paper.title[:60]}')
                    try:
                        run=await self.parser_gateway.parse(paper.id,primary['engine'])
                        if not run['ok']:
                            self.step('parse_warning',f'{primary["engine"]} 未通过：{run.get("error", "未知错误")}；保留 PyMuPDF 已有结果。')
                        else:
                            self.step('parser_tool',f'{primary["engine"]} 完成，{run["segment_count"]} 条证据，复用缓存：{run.get("reused",False)}。')
                    except ValueError as error:
                        self.step('parse_warning',str(error))
                    paper=self.store.paper(paper.id)
            if paper.full_text == "indexed":
                if self.api_management and paper.full_text_format == 'pdf':
                    try:
                        assets = await enrich_pdf(self.store, paper.id, self.api_management, notify=self.step)
                        self.step('parse_assets', f'图表补解析完成：{len(assets["figures"])} 张图片、{len(assets["tables"])} 处结构化表格。')
                        for warning in assets['warnings']:
                            self.step('parse_warning',warning)
                        if any(f['status']!='analyzed' for f in assets['figures']):
                            self.step('parse_warning','部分图片尚未完成视觉分析，原始图像已保留，可单独重试。')
                    except (PDFError, OSError, ValueError, RuntimeError):
                        self.step('parse_warning','图表补解析失败，原有正文证据保留；请在论文详情重试。')
                parsed.append(paper)
        self.refresh_papers()
        return parsed

    def paper_checkpoint(self, state: WorkState, next_node: str, *, role_result=None, audit_entry=None, **fields):
        paper = state["papers"][state["paper_index"]]
        def update(result):
            checkpoint = result.setdefault('paper_checkpoints',{}).setdefault(paper.id,{})
            checkpoint.update(next=next_node, version=state['paper_version'], **fields)
            if role_result:
                role, output = role_result
                checkpoint.setdefault('role_outputs',{})[role] = output.model_dump()
            if audit_entry is not None:
                result.setdefault('audit_log',[]).append(audit_entry)
        return self.store.mutate_study_result(self.study_id,update)

    def checkpoint(self, paper_id: str) -> dict:
        return self.store.study(self.study_id)['result'].get('paper_checkpoints',{}).get(paper_id,{})

    def evidence_signature(self, paper, state, evidence):
        # Old evidence can be superseded for retrieval yet still support a saved report.
        # Bind to original citation text, location and role, not mutable cache flags.
        data={'paper':paper.id,'question':self.request.question,'plan':state['plan'].model_dump(),
              'evidence':[{**f.model_dump(),'metadata':{k:v for k,v in f.metadata.items() if k!='superseded'}} for f in evidence]}
        return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def reset_paper_checkpoint(self, paper_id: str, reason: str):
        def update(result):
            checkpoints=result.setdefault('paper_checkpoints',{})
            old=checkpoints.get(paper_id,{})
            if old:
                result.setdefault('checkpoint_history',[]).append({'paper_id':paper_id,'saved_at':now(),'reason':reason,'checkpoint':old})
            checkpoints[paper_id]={'next':'paper_analysis','version':0,'retry_cycle':old.get('retry_cycle',0)}
        self.store.mutate_study_result(self.study_id,update)

    async def paper_start(self, state: WorkState) -> dict:
        paper = state['papers'][state['paper_index']]
        checkpoint=self.checkpoint(paper.id)
        try:
            evidence=[]
            if checkpoint.get('evidence_ids'):
                evidence=[self.store.fragment(i) for i in checkpoint['evidence_ids']]
                if (any(f is None or f.paper_id!=paper.id for f in evidence)
                        or self.evidence_signature(paper,state,evidence)!=checkpoint.get('evidence_signature')):
                    self.reset_paper_checkpoint(paper.id,'原始证据发生变化或缺失，需重新建立证据')
                    checkpoint=self.checkpoint(paper.id);evidence=[]
            if evidence:
                self.step('retrieval_reused',f'复用已保存的同篇证据：{paper.title[:70]}（{len(evidence)}条）')
                prepared={'paper_evidence':evidence,'paper_retrieval':checkpoint.get('paper_retrieval','cached'),
                          'paper_audit':Audit(approved=True,issues=[]),'paper_version':0}
            else:
                # The shared retriever exposes mutable mode/diagnostics. Keep its external
                # Embedding/Reranker requests serial; text analysis overlaps afterwards.
                async with self.retrieval_slot:
                    prepared=await self.prepare_paper(state)
                    prepared['paper_retrieval']=self.retriever.mode
                evidence=prepared['paper_evidence']
                if not evidence:
                    raise ModelError('未找到可用于分析的原文证据。')
                # Legacy checkpoints have no retrieval snapshot. Recover all cited original
                # IDs for this paper before reusing their already-completed analysis/report.
                known={f.id:f for f in evidence}
                missing=set()
                for key, schema in [('paper_analysis',Analysis),('paper_report',Report)]:
                    if checkpoint.get(key):missing.update(invalid_ids(schema.model_validate(checkpoint[key]),list(known.values())))
                for i in sorted(missing):
                    fragment=self.store.fragment(i)
                    if fragment is None or fragment.paper_id!=paper.id:
                        self.reset_paper_checkpoint(paper.id,'旧检查点引用不可恢复')
                        checkpoint=self.checkpoint(paper.id);break
                    known[i]=fragment
                prepared['paper_evidence']=list(known.values())
                evidence=prepared['paper_evidence']
                self.paper_checkpoint({**state,'paper_version':checkpoint.get('version',0)},checkpoint.get('next','paper_analysis'),
                    evidence_ids=[f.id for f in evidence],evidence_signature=self.evidence_signature(paper,state,evidence),
                    paper_retrieval=prepared['paper_retrieval'])
                checkpoint=self.checkpoint(paper.id)
            prepared.update(paper_error='',paper_next=checkpoint.get('next','paper_analysis'),paper_version=checkpoint.get('version',0))
            for key,schema in [('paper_analysis',Analysis),('paper_report',Report),('paper_audit',Audit)]:
                if key in checkpoint:prepared[key]=schema.model_validate(checkpoint[key])
            return prepared
        except Exception as exc:
            reason=str(exc) if isinstance(exc,ModelError) else '准备论文证据失败，可单独重试。'
            version=checkpoint.get('version',0)
            self.paper_checkpoint({**state,'paper_version':version},checkpoint.get('next','paper_analysis'),execution_error=reason)
            return {'paper_evidence':[],'paper_version':version,'paper_next':'paper_analysis','paper_error':reason,
                    'paper_audit':Audit(approved=False,issues=[]),'paper_retrieval':'unavailable'}

    async def prepare_paper(self, state: WorkState) -> dict:
        paper = state["papers"][state["paper_index"]]
        self.step("research_analysis", f"Research Analysis 正在为 {paper.title[:80]} 准备证据。")
        plan = state["plan"]
        queries = dict.fromkeys(q.strip() for q in [self.request.question, *plan.queries[:3], "Methods Results experiment table conditions 实验 方法 结果"] if q.strip())
        evidence = {}
        for query in (query.strip() for query in queries if query.strip()):
            for fragment in await self.retriever.find(query, [paper.id], limit=4):
                evidence.setdefault(fragment.id, fragment)
            self.step('retrieval',f'{paper.title[:60]}：实际证据检索 {self.retriever.mode}，累计 {len(evidence)} 条。')
        # Protect methods/results coverage when generic queries have little lexical overlap.
        available = [f for f,_,_ in self.retriever.corpus(self.store.fragments([paper.id]))]
        tables = [f for f in available if f.kind=='table' and f.metadata.get('table_id')]
        if not tables:
            tables = [f for f in available if f.kind=='table']
        figures = [f for f in available if f.origin=='model_interpretation' and not f.metadata.get('superseded')]
        for f in tables[:8] + figures[:4]:
            evidence.setdefault(f.id,f)
        return {"paper_evidence": list(evidence.values()), "paper_version": 0, "paper_audit": Audit(approved=True, issues=[])}

    async def analyze(self, state: WorkState) -> dict:
        if state.get("paper_error"):
            return {}
        paper = state["papers"][state["paper_index"]]
        self.step("paper_analysis", f"Paper Analysis 正在逐篇提取：{paper.title[:75]}")
        payload = {"question": self.request.question, "paper": paper.model_dump(), "evidence": model_evidence(state["paper_evidence"]),
                   "feedback": as_dict(state["paper_audit"].issues)}
        assets = self.store.enrichment(paper.id) or {}
        payload['parse_coverage']={'warnings':assets.get('warnings',[]),
            'figures':[{'page':f['page'],'label':f['label'],'status':f['status']} for f in assets.get('figures',[])],
            'table_count':len(assets.get('tables',[])),
            'note':'未完成视觉分析、未能匹配图号、空合并单元格均为提取缺项，不等于原文未报告。'}
        prompts = {'Paper Analysis': "提取论文背景、研究设计和能回答用户问题的发现。所有 claims 和 experiments 必须引用支持该条内容的原文证据，不确定处写入 limitations。若用户选定的论文与研究主模型不完全匹配，仅如实描述其相关性、可作背景或限定比较的范围，不冒称直接证据；不存在或未检得的实验条件写为未知。区分BP前馈神经网络与广义ANN（LSTM、CNN等），不能把没有BP基线写成没有ANN基线。该角色专注背景、方法概述、主要发现和局限；结构化实验记录由 Method & Data 独立负责，experiments 输出空数组，涉及数值的关键发现可以在 claims 引用原文证据。",
                   'Method & Data': "独立提取实验方法、组别、条件、数值和单位，按论文领域保留关键条件。机器学习论文提取数据集/地区、样本量、训练验证测试划分、特征、模型参数、对照方法、指标定义与重复试验；工程论文提取对象、剂量、pH、时间等。未提取的条件写明未知。每条实验引用能同时支持条件及结果的证据，无法提取的内容说明缺项，禁止估造数值。origin=model_interpretation 的内容仅为模型图表解释，不能单独作为原始实验数值依据，视觉估读必须标注。仅提取原文明示的实验条件，数据源总量不等同于某次实验的实际样本数；不得为满足研究问题补造原文缺少的条件。同一数据表中的同一模型、同一实验条件、同一指标只提取一次，组别名和条件字段使用一致的写法；完整保留各不同水平和独立重复试验，不将同一观察重复计数。"}
        checkpoint=self.checkpoint(paper.id)
        cached=checkpoint.get('role_outputs',{})
        prior=checkpoint.get('prior_role_outputs',{})

        async def run_role(role):
            if role in cached:
                self.step('agent_reused',f'{role} 复用已完成检查点：{paper.title[:60]}')
                return Analysis.model_validate(cached[role])
            self.step('method_data' if role=='Method & Data' else 'paper_analysis',f'{role} 正在处理：{paper.title[:70]}')
            role_payload={**payload}
            instruction=prompts[role]
            if role in prior:
                role_payload['prior_role_output']=prior[role]
                instruction+=' 若有 prior_role_output，仅修正审核定位到本角色的问题及其一致性影响，保留其他有证据支持的字段与引用。'
            async with self.text_slot:
                output=await self.model.ask(role,instruction,role_payload,Analysis)
            if role in prior:
                output=patch_targeted_output(prior[role],output,state['paper_audit'],
                    'paper_analysis' if role=='Paper Analysis' else 'method_data')
            # Save immediately, even if sibling extraction fails or task is cancelled.
            self.paper_checkpoint(state,'paper_analysis',role_result=(role,output))
            return output

        results=await asyncio.gather(*(run_role(role) for role in prompts),return_exceptions=True)
        if any(isinstance(item,asyncio.CancelledError) for item in results):raise asyncio.CancelledError
        failures=[item for item in results if isinstance(item,BaseException)]
        if failures:
            reason=str(failures[0]) if isinstance(failures[0],ModelError) else '模型调用失败，已保存成功 Agent 的结果，可单独恢复。'
            self.paper_checkpoint(state,'paper_analysis',execution_error=reason)
            return {'paper_error':reason}
        primary,methods=results
        experiments = merge_experiments(methods.experiments + primary.experiments)
        claims = {item.model_dump_json(): item for item in primary.claims + methods.claims}
        analysis = Analysis(background=primary.background,
                            methods="\n".join(dict.fromkeys([primary.methods, methods.methods])),
                            claims=list(claims.values()), experiments=experiments,
                            limitations=list(dict.fromkeys(primary.limitations + methods.limitations)))
        self.paper_checkpoint(state, "paper_synthesis", paper_analysis=analysis.model_dump(),execution_error=None)
        return {"paper_analysis": analysis}

    async def paper_synthesis(self,state:WorkState)->dict:
        paper=state['papers'][state['paper_index']]
        self.step('paper_synthesis',f'Synthesis 正在生成单篇报告：{paper.title[:70]}')
        try:
            payload={'question':self.request.question,'analysis':state['paper_analysis'].model_dump(),
                     'evidence':model_evidence(state['paper_evidence']),'feedback':as_dict(state['paper_audit'].issues)}
            if state.get('paper_report') and state['paper_audit'].issues:
                payload['prior_report']=state['paper_report'].model_dump()
            async with self.text_slot:
                report=await self.model.ask('Synthesis（单篇）','基于单篇分析和原文证据生成单篇报告。结论逐条引用，不引入其他论文或无依据的数值。如果有prior_report和feedback，仅修复指出的字段及依赖关系，保留其他有据内容。',payload,Report)
        except Exception as exc:
            reason=str(exc) if isinstance(exc,ModelError) else '单篇报告生成失败，分析和证据已保留，可单独恢复。'
            self.paper_checkpoint(state,'paper_synthesis',execution_error=reason)
            return {'paper_error':reason}
        if payload.get('prior_report'):
            report=patch_targeted_output(payload['prior_report'],report,state['paper_audit'],'single_report')
        self.paper_checkpoint(state,'review_paper',paper_report=report.model_dump(),execution_error=None)
        return {'paper_report':report}

    async def paper_execution_failed(self, state: WorkState) -> dict:
        self.step("paper_error", state["paper_error"])
        return {"paper_analysis": state.get('paper_analysis') or Analysis(background="", methods="", claims=[], experiments=[],
                                            limitations=[state["paper_error"]]),
                "paper_audit": Audit(approved=False, issues=[])}

    @staticmethod
    def repair_roles(audit: Audit) -> set[str]:
        roles=set()
        for issue in audit.issues:
            target=issue.target.strip().lower()
            if target=='single_report' or target.startswith('single_report.'):
                continue
            if target=='method_data' or target.startswith('method_data.'):
                roles.add('Method & Data')
            elif target.startswith('paper_analysis.'):
                roles.add('Paper Analysis')
            else:
                # Generic/unknown target includes both roles; do not guess a narrow fix.
                roles.update(('Paper Analysis','Method & Data'))
        return roles

    def repair_checkpoint(self,state,audit):
        paper=state['papers'][state['paper_index']]
        cp=self.checkpoint(paper.id)
        roles=self.repair_roles(audit)
        old_outputs=cp.get('role_outputs',{})
        cached={role:output for role,output in old_outputs.items() if role not in roles}
        prior={role:output for role,output in old_outputs.items() if role in roles}
        return ('paper_analysis' if roles else 'paper_synthesis'),cached,prior

    async def paper_review(self, state: WorkState) -> dict:
        self.step("paper_review", "独立 Reviewer 正在验收单篇分析。")
        analysis, evidence = state["paper_analysis"], state["paper_evidence"]
        try:
            async with self.text_slot:
                audit = await self.model.ask("Reviewer（单篇）", "独立验收 ResearchPilot 的 analysis 与 single_report 是否忠实于该篇论文。逐项检查引用、结论、实验条件及数值；退回的 issues 必须定位到具体字段，并说明可执行的修正。明确只涉及论文背景/发现时使用 paper_analysis.claims 或 paper_analysis.background；只涉及结构化实验数据时使用 method_data.experiments；仅报告表述时使用 single_report.conclusions 等具体字段。涉及合并方法或无法明确角色时使用 analysis（两角色重审），绝不为了省成本缩小真实错误范围。论文作者未报告参数、研究主题部分不匹配、不能直接对比、原文局限，本身不是分析失败；若报告如实披露并限制结论，则允许通过，否则针对错误或遗漏退回。用户已手动确认纳入对象，不代替用户删除论文；与主模型不匹配的论文只可作为背景或限定比较，不得冒充直接实验依据。不能将未检得的信息写成全文未报告。引用错误、数据混淆、未证实视觉读数、无证据结论仍须退回。若任务明确是虚构样本测试，检查提取是否忠实于样本，并保留其虚构性质。",
                                         {"question": self.request.question, "analysis": analysis.model_dump(), "single_report": state["paper_report"].model_dump(), "evidence": model_evidence(evidence)}, Audit)
        except Exception as error:
            reason=str(error) if isinstance(error,ModelError) else '单篇 Reviewer 执行失败，已保存输入和报告。'
            self.step('paper_error',reason)
            audit=Audit(approved=False,issues=[Issue(reason=reason,target='paper_analysis')])
            paper=state['papers'][state['paper_index']]
            self.paper_checkpoint(state,'review_paper',execution_error=reason,audit_entry={
                'phase':'paper','paper_id':paper.id,'attempt':state['paper_version']+1,
                'execution_error':True,**audit.model_dump()})
            return {'paper_error':reason,'paper_audit':audit}
        audit = reconcile(audit, analysis, evidence, "paper_analysis")
        audit = reconcile(audit, state["paper_report"], evidence, "single_report")
        if not state["paper_report"].conclusions:
            audit.issues.append(Issue(reason="单篇报告缺少有证据支持的结论。", target="single_report"))
        if not any(claim.text.strip() for claim in analysis.claims) and not any(
            experiment.metric.strip() and experiment.value.strip() for experiment in analysis.experiments
        ):
            audit.issues.append(Issue(reason="缺少带原文引用的方法、发现或实验数据，无法验收单篇分析。", target="paper_analysis"))
        audit.approved = audit.approved and not audit.issues
        paper = state["papers"][state["paper_index"]]
        updated={**state,'paper_version':state['paper_version']+1}
        entry={'phase':'paper','paper_id':paper.id,'attempt':updated['paper_version'],
               'cycle':self.checkpoint(paper.id).get('retry_cycle',0),**audit.model_dump()}
        fields={'paper_audit':audit.model_dump(),'execution_error':None}
        if audit.approved or updated['paper_version']>RETURN_LIMIT:
            next_node='finish_paper'
        else:
            next_node,cached,prior=self.repair_checkpoint(state,audit)
            fields.update(role_outputs=cached,prior_role_outputs=prior)
            self.step('targeted_revision',f'{paper.title[:60]}：' + ('仅修订单篇报告' if next_node=='paper_synthesis' else '修订 '+ '、'.join(sorted(self.repair_roles(audit)))+' 后更新报告'))
        self.paper_checkpoint(updated,next_node,audit_entry=entry,**fields)
        return {'paper_audit':audit,'paper_version':updated['paper_version'],'paper_next':next_node}

    async def paper_finish(self,state:WorkState)->dict:
        paper=state['papers'][state['paper_index']]
        accepted=not state.get('paper_error') and state['paper_audit'].approved
        row={'paper_id':paper.id,'title':paper.title,'analysis':state['paper_analysis'].model_dump(),
             'report':state['paper_report'].model_dump() if state.get('paper_report') and not state.get('paper_error') else None,
             'approved':bool(accepted),'error':state.get('paper_error','')}
        def update(result):
            rows=[r for r in result.get('paper_analyses',[]) if r['paper_id']!=paper.id]+[row]
            order={pid:i for i,pid in enumerate(result.get('parse_paper_ids',[]))}
            rows.sort(key=lambda r:order.get(r['paper_id'],len(order)))
            result['paper_analyses']=rows
            result['retrieval']=state.get('paper_retrieval',self.retriever.mode)
        self.store.mutate_study_result(self.study_id,update)
        return {'paper_index':state['paper_index']+1,'paper_analyses':[row],
                'accepted_evidence':state['paper_evidence'] if accepted else []}

    async def paper_batch(self,state:WorkState)->dict:
        """Run bounded independent single-paper LangGraph subgraphs; only join reviewed results."""
        pending=state['papers'][state['paper_index']:]
        slot=asyncio.Semaphore(self.policy.paper_concurrency)
        graph=self.build_single()
        started=time.monotonic()
        self.step('parallel_papers',f'单篇分析调度：{len(pending)}篇，最多{self.policy.paper_concurrency}篇并行、{self.policy.text_concurrency}个文本模型调用。')
        async def run(paper):
            async with slot:
                token=model_paper_id.set(paper.id)
                t0=time.monotonic()
                outcome='interrupted'
                try:
                    child={'plan':state['plan'],'papers':[paper],'coverage':state['coverage'],'paper_index':0,
                           'paper_version':0,'paper_analyses':[],'accepted_evidence':[],'audit_log':[]}
                    result=await graph.ainvoke(child,config={'recursion_limit':24})
                    outcome='approved' if result['paper_analyses'][0]['approved'] else 'not_approved'
                    return result
                finally:
                    self.store.event(self.study_id,'paper_worker_elapsed',json.dumps({'paper_id':paper.id,'outcome':outcome,'elapsed_ms':round((time.monotonic()-t0)*1000)},ensure_ascii=False))
                    model_paper_id.reset(token)
        tasks=[asyncio.create_task(run(paper)) for paper in pending]
        try:
            outputs=await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            raise
        saved=self.store.study(self.study_id)['result']
        accepted={f.id:f for f in state.get('accepted_evidence',[])}
        for child in outputs:
            for f in child.get('accepted_evidence',[]):accepted.setdefault(f.id,f)
        self.store.event(self.study_id,'paper_batch_elapsed',json.dumps({'paper_count':len(pending),'elapsed_ms':round((time.monotonic()-started)*1000),'paper_concurrency':self.policy.paper_concurrency,'text_concurrency':self.policy.text_concurrency},ensure_ascii=False))
        return {'paper_index':len(state['papers']),'paper_analyses':saved.get('paper_analyses',[]),
                'accepted_evidence':list(accepted.values()),'audit_log':saved.get('audit_log',[])}

    def cross_signature(self,state,evidence):
        data={'question':self.request.question,'rows':[row for row in state['paper_analyses'] if row['approved']],
              'evidence':[{**f.model_dump(),'metadata':{k:v for k,v in f.metadata.items() if k!='superseded'}} for f in evidence]}
        return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    async def cross_start(self, state: WorkState) -> dict:
        self.step("research_analysis", "Research Analysis 正在组织已通过审核的论文。")
        ids = [row["paper_id"] for row in state["paper_analyses"] if row["approved"]]
        saved=self.store.study(self.study_id)['result']
        cached=[self.store.fragment(i) for i in saved.get('cross_evidence_ids',[])]
        if cached and all(f is not None and f.paper_id in ids for f in cached) and self.cross_signature(state,cached)==saved.get('cross_evidence_signature'):
            self.step('retrieval_reused',f'复用已审核论文的综合证据 {len(cached)} 条，无需新检索及重排序。')
            self.retriever.mode=saved.get('cross_retrieval',self.retriever.mode)
            return {'cross_evidence':cached}
        cited_ids = {reference for row in state["paper_analyses"] if row["approved"]
                     for entry in row["analysis"]["claims"] + row["analysis"]["experiments"] + (row.get('report') or {}).get('conclusions',[]) for reference in entry["evidence"]}
        evidence = {item.id: item for item in state["accepted_evidence"] if item.id in cited_ids and item.paper_id in ids}
        for ref in cited_ids-evidence.keys():
            f=self.store.fragment(ref)
            if f is not None and f.paper_id in ids:evidence.setdefault(ref,f)
        if cited_ids-evidence.keys():
            raise ModelError('已审核论文的原始引用存在缺失，不能安全生成综合报告。')
        for item in await self.retriever.find(self.request.question, ids, limit=12):
            evidence.setdefault(item.id, item)
        items=list(evidence.values())
        self.store.update_study(self.study_id,cross_evidence_ids=[f.id for f in items],
            cross_evidence_signature=self.cross_signature(state,items),cross_retrieval=self.retriever.mode)
        return {"cross_evidence": items}

    def cross_payload(self, state: WorkState) -> dict:
        evidence = state["cross_evidence"]
        return {"question": self.request.question, "coverage": state["coverage"],
                "comparison_constraints": "数据集/研究区域、样本规模、训练测试划分、特征、调参及评价指标定义不一致时，不能按模型得分直接跨论文排名；工程实验对象/工况/单位不同也不能直接排名或合并数值。缺失条件不能假设相同。区分定性共同点、条件限定的差异和确有可比条件的矛盾。",
                "analyses": [row for row in state["paper_analyses"] if row["approved"]],
                "excluded_papers": [{"paper_id": row["paper_id"], "title": row["title"], "reason": "单篇审核未通过"}
                                    for row in state["paper_analyses"] if not row["approved"]],
                "evidence": model_evidence(evidence), "feedback": as_dict(state["report_audit"].issues) if "report_audit" in state else []}

    async def comparison(self, state: WorkState) -> dict:
        self.step("comparison", "Comparison 正在对齐实验条件和结果。")
        if len([row for row in state["paper_analyses"] if row["approved"]]) < 2:
            self.store.update_study(self.study_id, comparison=Comparison(rows=[]).model_dump(), resume_node="synthesis")
            return {"comparison": Comparison(rows=[])}
        payload=self.cross_payload(state)
        if state.get('comparison') and state.get('report_audit') and not state['report_audit'].approved:
            payload['prior_comparison']=state['comparison'].model_dump()
        comparison = await self.model.ask("Comparison", "按研究问题和领域动态分组，逐项对齐实验条件、数据集/样本划分、指标定义和单位。每组填写 comparability_status（direct/qualified/not_comparable）、paper_ids 和 condition_differences。条件不一致或未知时禁止直接优劣排名，分别呈现原始条件和结果。共同点与矛盾必须有各自论文证据，条件不同造成差异不能冒称矛盾。已知相同、已知不同、所给证据未检得三种情况分别记录；不得将未知写成不同，若有任意相同或未知条件则不得声称“均不同”。禁止用“全文未报告、无、未采用”代替“提供证据未见”；引用明确论文标题或paper_id，不用可能随重试排序变化的序号代称。若有prior_comparison及feedback，以原来的矩阵为底稿，只修正具体问题和必要关联范围，不重新编造其他结果。",
                                          payload, Comparison)
        self.store.update_study(self.study_id, comparison=comparison.model_dump(), resume_node="synthesis")
        return {"comparison": comparison}

    async def synthesis(self, state: WorkState) -> dict:
        self.step("synthesis", "Synthesis 正在撰写综合研究报告。")
        payload = {**self.cross_payload(state), "comparison": state["comparison"].model_dump()}
        if state.get('report') and state.get('report_audit') and not state['report_audit'].approved:
            payload['prior_report'] = state['report'].model_dump()
        report = await self.model.ask("Synthesis", "基于证据生成报告，单篇任务写单篇研究报告，多篇写综合报告。scope 必须列明实际纳入论文，以及 excluded_papers 中各篇排除原因。明确范围、结论与局限。保留论文对可能机理的限定。索引片段中未检得的信息只说明本次未提取，不能断定全文未报告。上述规则同时适用于conclusions、limitations与scope。已知相同、已知不同、未知或未对齐的条件分别表述，不得将未知当成已确认不同。引用具体论文标题或paper_id，避免单独使用第一/第二/第三篇代称。若提供prior_report与feedback，请以原有报告为底稿，只修正审核明确指出的问题及其一致性影响，保留其他有据结论、数值、引用与范围；逐项确认反馈全部已处理。", payload, Report)
        included = [row["title"] for row in state["paper_analyses"] if row["approved"]]
        excluded = [f'{row["title"]}（{row.get("error") or "单篇审核未通过"}）'
                    for row in state["paper_analyses"] if not row["approved"]]
        scope = "实际纳入论文：" + "；".join(included)
        if excluded:
            scope += "\n未纳入论文：" + "；".join(excluded)
        if not report.scope.startswith(scope):
            report.scope = scope + "\n" + report.scope
        self.store.update_study(self.study_id, report=report.model_dump(), resume_node="review_report")
        return {"report": report}

    async def final_review(self, state: WorkState) -> dict:
        self.step("final_review", "独立 Reviewer 正在审核报告与比较结果。")
        evidence = state["cross_evidence"]
        report, comparison = state["report"], state["comparison"]
        audit = await self.model.ask("Reviewer（综合）", "逐项验收引用、条件、数值和推论。如果把可能机理写成已证实结论，或把片段中未检得的信息写成全文未报告，退回修正。问题 target 填 comparison 或 synthesis。",
                                     {**self.cross_payload(state), "report": report.model_dump(),
                                      "comparison": comparison.model_dump()}, Audit)
        audit = reconcile(audit, report, evidence, "synthesis")
        if not any(claim.text.strip() for claim in report.conclusions):
            audit.issues.append(Issue(reason="综合报告缺少带原文引用的有效结论。", target="synthesis"))
        if invalid_ids(comparison, evidence):
            audit.issues.append(Issue(reason="比较矩阵存在不属于本次证据的引用。", target="comparison"))
        evidence_papers = {f.id:f.paper_id for f in evidence}
        for row in comparison.rows:
            cited = {evidence_papers.get(ref) for finding in row.findings for ref in finding.evidence} - {None}
            if row.comparability_status == 'direct' and (len(cited)<2 or row.condition_differences):
                audit.issues.append(Issue(reason='直接比较缺少至少两篇论文证据，或仍存在未对齐的实验条件。',target='comparison'))
        audit.approved = audit.approved and not audit.issues
        log = state["audit_log"] + [{"phase": "final", "cycle":state.get("report_retry_cycle",0), "attempt": state["report_version"] + 1, **audit.model_dump()}]
        self.store.update_study(self.study_id, comparison=comparison.model_dump(), report=report.model_dump(),
                                audit_log=log, retrieval=self.retriever.mode, report_version=state["report_version"] + 1, report_audit=audit.model_dump(),
                                resume_node=self.after_final({**state,'report_audit':audit,'report_version':state['report_version']+1}))
        return {"report_audit": audit, "report_version": state["report_version"] + 1, "audit_log": log}

    def after_paper_review(self, state: WorkState) -> str:
        return 'finish_paper' if state.get('paper_error') or state['paper_audit'].approved or state['paper_version']>RETURN_LIMIT else state['paper_next']

    @staticmethod
    def after_paper(state: WorkState) -> str:
        if state["paper_index"] < len(state["papers"]):
            return "paper_batch"
        if any(not row["approved"] for row in state["paper_analyses"]) and not state.get("allow_partial"):
            return "wait_cross"
        return "cross_start" if any(row["approved"] for row in state["paper_analyses"]) else "finish"

    @staticmethod
    def comparison_feedback(audit: Audit) -> bool:
        return any((target := issue.target.strip().lower()) == 'comparison'
                   or target.startswith(('comparison.', 'comparison[')) for issue in audit.issues)

    @staticmethod
    def after_final(state: WorkState) -> str:
        if state["report_audit"].approved or state["report_version"] > RETURN_LIMIT:
            return "finish"
        return "comparison" if StudyWorkflow.comparison_feedback(state['report_audit']) else "synthesis"

    async def wait_cross(self, state: WorkState) -> dict:
        self.step("waiting_review", "部分单篇审核未通过。请决定使用通过的论文生成报告，或先处理未通过论文。")
        return {"status": "waiting_review"}

    async def finish(self, state: WorkState) -> dict:
        if "report_audit" in state:
            status = "approved" if state["report_audit"].approved else "review_failed"
        else:
            status = "review_failed" if state["paper_analyses"] else state["no_analysis_reason"]
        self.step("supervisor", {"approved": "独立审核通过，研究成果已保存。", "review_failed": "审核意见已保存，成果尚未验收通过。",
                                 "needs_full_text": "有相关文献，但当前没有可解析的全文。导入 PDF 后可继续分析。",
                                 "no_relevant_papers": "所选来源没有返回通过相关性筛选的文献。可使用更具体的书名、作者或研究术语。",
                                 "sources_unavailable": "所选来源均未完成查询。请查看检索覆盖中的失败原因。"}[status])
        self.store.update_study(self.study_id, resume_node="finish")
        return {"status": status}

    def build_single(self):
        graph=StateGraph(WorkState)
        for name,node in [('paper_start',self.paper_start),('paper_analysis',self.analyze),('paper_synthesis',self.paper_synthesis),
                          ('review_paper',self.paper_review),('paper_failed',self.paper_execution_failed),('finish_paper',self.paper_finish)]:
            graph.add_node(name,node)
        graph.add_edge(START,'paper_start')
        graph.add_conditional_edges('paper_start',lambda s:s.get('paper_next','paper_analysis'),['paper_analysis','paper_synthesis','review_paper','finish_paper'])
        graph.add_conditional_edges('paper_analysis',lambda s:'paper_failed' if s.get('paper_error') else 'paper_synthesis',['paper_failed','paper_synthesis'])
        graph.add_conditional_edges('paper_synthesis',lambda s:'paper_failed' if s.get('paper_error') else 'review_paper',['paper_failed','review_paper'])
        graph.add_edge('paper_failed','finish_paper')
        graph.add_conditional_edges('review_paper',self.after_paper_review,['finish_paper','paper_analysis','paper_synthesis'])
        graph.add_edge('finish_paper',END)
        return graph.compile()

    def build(self):
        graph=StateGraph(WorkState)
        for name,node in [('paper_batch',self.paper_batch),('cross_start',self.cross_start),('review_report',self.final_review),
                          ('wait_cross',self.wait_cross),('comparison',self.comparison),('synthesis',self.synthesis),('finish',self.finish)]:
            graph.add_node(name,node)
        graph.add_conditional_edges(START,self.after_paper,['paper_batch','cross_start','wait_cross','finish'])
        graph.add_conditional_edges('paper_batch',self.after_paper,['paper_batch','cross_start','wait_cross','finish'])
        graph.add_conditional_edges('cross_start',lambda s:s.get('resume_node') or 'comparison',['comparison','synthesis','review_report','finish'])
        graph.add_conditional_edges('review_report',self.after_final,['comparison','synthesis','finish'])
        graph.add_edge('comparison','synthesis')
        graph.add_edge('synthesis','review_report')
        graph.add_edge('wait_cross',END)
        graph.add_edge('finish',END)
        return graph.compile()
