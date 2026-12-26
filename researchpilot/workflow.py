import asyncio
from collections.abc import Callable
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from .documents import PDFError
from .model import ResearchModel
from .retrieval import Retriever
from .schema import Analysis, Audit, Comparison, Fragment, Gaps, Issue, Paper, Plan, Report, Screening, StudyRequest
from .sources import ToolRouter, merge_papers, obtain_pdf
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
    paper_analysis: Analysis
    method_audit: Audit
    paper_audit: Audit
    comparison: Comparison
    gaps: Gaps
    report: Report
    report_audit: Audit
    report_version: int
    audit_log: list[dict]
    status: str


RETURN_LIMIT = 2


def as_dict(items):
    return [item.model_dump(mode="json") for item in items]


def model_evidence(fragments: list[Fragment]) -> list[dict]:
    return [fragment.model_dump(include={"id", "page", "section", "kind", "text"}) for fragment in fragments]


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
    if not audit.approved and not issues:
        issues.append(Issue(reason="审核未通过，模型未说明原因。", target=target))
    return Audit(approved=audit.approved and not issues, issues=issues)


class StudyWorkflow:
    def __init__(self, store: Store, study_id: str, request: StudyRequest, model: ResearchModel,
                 router: ToolRouter, retriever: Retriever, cancelled: Callable[[], bool]):
        self.store = store
        self.study_id = study_id
        self.request = request
        self.model = model
        self.router = router
        self.retriever = retriever
        self.cancelled = cancelled

    def step(self, key: str, message: str):
        if self.cancelled():
            raise asyncio.CancelledError
        self.store.event(self.study_id, key, message)

    async def plan(self, _: WorkState) -> dict:
        self.step("planner", "Planner 正在整理研究问题与检索范围。")
        plan = await self.model.ask("Planner", "拆分研究问题，输出不超过三条检索词或检索式及纳入标准。至少给出一条英文检索词，保留原始专业缩写。",
                                    self.request.model_dump(), Plan)
        self.store.update_study(self.study_id, plan=plan.model_dump())
        return {"plan": plan}

    async def search(self, state: WorkState) -> dict:
        self.step("search", "Search 正在汇总上传论文并查询选定来源。")
        uploaded = [self.store.paper(paper_id) for paper_id in self.request.paper_ids]
        papers = [paper for paper in uploaded if paper]
        coverage: list[dict] = []
        queries = [query.strip() for query in state["plan"].queries if query.strip()][:3] or [self.request.question]
        for provider in self.request.providers:
            for query in queries:
                self.step("search", f"查询 {provider}。")
                try:
                    found = await self.router.search(provider, query[:400], self.request)
                    found = [paper for paper in found if not (
                        paper.year and ((self.request.year_from and paper.year < self.request.year_from)
                                        or (self.request.year_to and paper.year > self.request.year_to)))]
                    coverage.append({"source": provider, "query": query, "count": len(found)})
                    papers.extend(found)
                except httpx.HTTPStatusError as error:
                    coverage.append({"source": provider, "query": query, "error": f"HTTP {error.response.status_code}"})
                except (httpx.RequestError, ValueError, TypeError, KeyError) as error:
                    explanation = str(error) if type(error) is ValueError else "连接失败或服务返回格式异常。"
                    coverage.append({"source": provider, "query": query, "error": explanation})
        merged = merge_papers(papers)
        uploaded_ids = set(self.request.paper_ids)
        candidates = [paper for paper in merged if paper.id not in uploaded_ids]
        relevant = set()
        if candidates:
            self.step("screen", "Search 正在按研究计划筛选检索结果。")
            screen = await self.model.ask("Search", "按纳入标准筛选候选文献，只返回相关的候选论文 ID，按相关程度排序。",
                                          {"question": self.request.question, "inclusion": state["plan"].inclusion,
                                           "papers": [{"id": paper.id, "title": paper.title, "abstract": paper.abstract[:400],
                                                       "year": paper.year} for paper in candidates[:36]]}, Screening)
            rank = {paper_id: index for index, paper_id in enumerate(screen.relevant_paper_ids)}
            relevant = {paper.id for paper in candidates[:36] if paper.id in rank}
            merged.sort(key=lambda paper: -1 if paper.id in uploaded_ids else rank.get(paper.id, len(rank)))
        indexed = 0
        for paper in merged:
            current = self.store.paper(paper.id)
            if current:
                paper.full_text, paper.full_text_note = current.full_text, current.full_text_note
            if paper.id in relevant and paper.full_text != "indexed" and paper.open_pdf_url and self.request.fetch_open_full_text and indexed < self.request.max_papers:
                self.step("fulltext", f"检查开放全文：{paper.title[:80]}")
                try:
                    paper = await obtain_pdf(self.store, paper)
                except (PDFError, httpx.HTTPError, ValueError):
                    paper.full_text_note = "开放全文未成功获取，可手动导入已有 PDF。"
            if paper.full_text == "indexed" and paper.id in relevant:
                indexed += 1
            self.store.put_paper(paper)
        selected = [paper for paper in merged if paper.full_text == "indexed"]
        selected = [paper for paper in selected if paper.id in uploaded_ids] + [paper for paper in selected if paper.id in relevant][:self.request.max_papers]
        selected = selected[:12]
        self.store.update_study(self.study_id, papers=as_dict(merged), coverage=coverage, selected_paper_ids=[paper.id for paper in selected])
        return {"papers": selected, "coverage": coverage, "paper_index": 0, "paper_version": 0,
                "paper_analyses": [], "accepted_evidence": [], "audit_log": [], "report_version": 0}

    async def paper_start(self, state: WorkState) -> dict:
        paper = state["papers"][state["paper_index"]]
        self.step("research_analysis", f"Research Analysis 正在为 {paper.title[:80]} 准备证据。")
        plan = state["plan"]
        queries = dict.fromkeys([self.request.question, *plan.queries[:3], "Methods Results experiment table conditions 实验 方法 结果"])
        evidence = {}
        for query in (query.strip() for query in queries if query.strip()):
            for fragment in await self.retriever.find(query, [paper.id], limit=4):
                evidence.setdefault(fragment.id, fragment)
        return {"paper_evidence": list(evidence.values()), "paper_version": 0, "paper_audit": Audit(approved=True, issues=[])}

    async def analyze(self, state: WorkState) -> dict:
        paper = state["papers"][state["paper_index"]]
        self.step("paper_analysis", f"Paper Analysis 正在逐篇提取：{paper.title[:75]}")
        payload = {"question": self.request.question, "paper": paper.model_dump(), "evidence": model_evidence(state["paper_evidence"]),
                   "feedback": as_dict(state["paper_audit"].issues)}
        analysis = await self.model.ask("Paper Analysis", "提取能回答问题的原文信息。每条可由原文支持的方法或发现写入 claims 并引用证据。明确给出的数值写入 experiments，保留原始值与单位，按实验组区分，缺失信息不要推断。每条实验引用能支持条件和结果的片段。",
                                        payload, Analysis)
        return {"paper_analysis": analysis}

    async def method(self, state: WorkState) -> dict:
        self.step("method_data", "Method & Data 正在回到原文核对实验组、数值与单位。")
        analysis, evidence = state["paper_analysis"], state["paper_evidence"]
        audit = await self.model.ask("Method & Data", "逐项核对实验方法、组别、数值、单位和归属。每个实验条目的引用必须同时覆盖列出的实验条件和结果。如果只有其他片段能支持，给出实际片段编号并退回补引。",
                                     {"question": self.request.question, "analysis": analysis.model_dump(), "evidence": model_evidence(evidence)}, Audit)
        return {"method_audit": reconcile(audit, analysis, evidence, "paper_analysis")}

    async def paper_review(self, state: WorkState) -> dict:
        self.step("paper_review", "独立 Reviewer 正在验收单篇分析。")
        analysis, evidence = state["paper_analysis"], state["paper_evidence"]
        audit = await self.model.ask("Reviewer（单篇）", "独立检查引用、结论和实验数据，逐项核对原文证据，定位错误到作者。若任务明确是虚构样本测试，检查提取是否忠实于样本，并保留其虚构性质。",
                                     {"question": self.request.question, "analysis": analysis.model_dump(), "evidence": model_evidence(evidence),
                                      "method_check": state["method_audit"].model_dump()}, Audit)
        audit = reconcile(audit, analysis, evidence, "paper_analysis")
        if not any(claim.text.strip() for claim in analysis.claims) and not any(
            experiment.metric.strip() and experiment.value.strip() for experiment in analysis.experiments
        ):
            audit.issues.append(Issue(reason="缺少带原文引用的方法、发现或实验数据，无法验收单篇分析。", target="paper_analysis"))
        if state["method_audit"].issues:
            audit = Audit(approved=False, issues=list({(issue.reason, issue.target): issue for issue in state["method_audit"].issues + audit.issues}.values()))
        audit.approved = audit.approved and not audit.issues
        paper = state["papers"][state["paper_index"]]
        log = state["audit_log"] + [{"phase": "paper", "paper_id": paper.id, "attempt": state["paper_version"] + 1, **audit.model_dump()}]
        self.store.update_study(self.study_id, audit_log=log)
        return {"paper_audit": audit, "paper_version": state["paper_version"] + 1, "audit_log": log}

    async def paper_finish(self, state: WorkState) -> dict:
        paper = state["papers"][state["paper_index"]]
        accepted = state["paper_audit"].approved
        analysis_rows = state["paper_analyses"] + [{"paper_id": paper.id, "title": paper.title,
                         "analysis": state["paper_analysis"].model_dump(), "approved": accepted}]
        self.store.update_study(self.study_id, paper_analyses=analysis_rows, retrieval=self.retriever.mode)
        return {"paper_index": state["paper_index"] + 1, "paper_analyses": analysis_rows,
                "accepted_evidence": state["accepted_evidence"] + (state["paper_evidence"] if accepted else [])}

    async def cross_start(self, state: WorkState) -> dict:
        self.step("research_analysis", "Research Analysis 正在组织已通过审核的论文。")
        ids = [row["paper_id"] for row in state["paper_analyses"] if row["approved"]]
        cited_ids = {reference for row in state["paper_analyses"] if row["approved"]
                     for entry in row["analysis"]["claims"] + row["analysis"]["experiments"] for reference in entry["evidence"]}
        evidence = {item.id: item for item in state["accepted_evidence"] if item.id in cited_ids}
        for item in await self.retriever.find(self.request.question, ids, limit=12):
            evidence.setdefault(item.id, item)
        return {"cross_evidence": list(evidence.values())[:30]}

    def cross_payload(self, state: WorkState) -> dict:
        evidence = state["cross_evidence"]
        return {"question": self.request.question, "coverage": state["coverage"],
                "analyses": [row for row in state["paper_analyses"] if row["approved"]],
                "evidence": model_evidence(evidence), "feedback": as_dict(state["report_audit"].issues) if "report_audit" in state else []}

    async def comparison(self, state: WorkState) -> dict:
        self.step("comparison", "Comparison 正在对齐实验条件和结果。")
        comparison = await self.model.ask("Comparison", "对齐条件、指标和单位，说明能否比较以及差异。只有一篇时明确无法做跨篇比较。",
                                          self.cross_payload(state), Comparison)
        return {"comparison": comparison}

    async def gap(self, state: WorkState) -> dict:
        self.step("research_gap", "Research Gap 正在分析本次检索覆盖与研究不足。")
        gaps = await self.model.ask("Research Gap", "根据本次实际检索覆盖与原文证据指出有依据的研究不足，允许结果为空。",
                                    self.cross_payload(state), Gaps)
        return {"gaps": gaps}

    async def synthesis(self, state: WorkState) -> dict:
        self.step("synthesis", "Synthesis 正在撰写综合研究报告。")
        payload = {**self.cross_payload(state), "comparison": state["comparison"].model_dump(), "gaps": state["gaps"].model_dump()}
        report = await self.model.ask("Synthesis", "基于证据写综合报告，明确范围、结论与局限。保留论文对可能机理的限定。索引片段中未检得的信息只说明本次未提取，不能断定全文未报告。", payload, Report)
        return {"report": report}

    async def final_review(self, state: WorkState) -> dict:
        self.step("final_review", "独立 Reviewer 正在审核综合报告、比较矩阵和研究不足。")
        evidence = state["cross_evidence"]
        report, comparison, gaps = state["report"], state["comparison"], state["gaps"]
        audit = await self.model.ask("Reviewer（综合）", "逐项验收引用、条件、数值和推论。如果把可能机理写成已证实结论，或把片段中未检得的信息写成全文未报告，退回修正。问题 target 填 comparison、research_gap 或 synthesis。",
                                     {**self.cross_payload(state), "report": report.model_dump(),
                                      "comparison": comparison.model_dump(), "gaps": gaps.model_dump()}, Audit)
        audit = reconcile(audit, report, evidence, "synthesis")
        if not any(claim.text.strip() for claim in report.conclusions):
            audit.issues.append(Issue(reason="综合报告缺少带原文引用的有效结论。", target="synthesis"))
        if invalid_ids(comparison, evidence):
            audit.issues.append(Issue(reason="比较矩阵存在不属于本次证据的引用。", target="comparison"))
        if invalid_ids(gaps, evidence):
            audit.issues.append(Issue(reason="研究不足存在不属于本次证据的引用。", target="research_gap"))
        audit.approved = audit.approved and not audit.issues
        log = state["audit_log"] + [{"phase": "final", "attempt": state["report_version"] + 1, **audit.model_dump()}]
        self.store.update_study(self.study_id, comparison=comparison.model_dump(), gaps=gaps.model_dump(), report=report.model_dump(),
                                audit_log=log, retrieval=self.retriever.mode)
        return {"report_audit": audit, "report_version": state["report_version"] + 1, "audit_log": log}

    def after_paper_review(self, state: WorkState) -> str:
        return "finish_paper" if state["paper_audit"].approved or state["paper_version"] > RETURN_LIMIT else "paper_analysis"

    @staticmethod
    def after_paper(state: WorkState) -> str:
        if state["paper_index"] < len(state["papers"]):
            return "paper_start"
        return "cross_start" if any(row["approved"] for row in state["paper_analyses"]) else "finish"

    @staticmethod
    def after_final(state: WorkState) -> str:
        if state["report_audit"].approved or state["report_version"] > RETURN_LIMIT:
            return "finish"
        targets = {issue.target for issue in state["report_audit"].issues}
        return "comparison" if "comparison" in targets else "gap" if "research_gap" in targets else "synthesis"

    async def finish(self, state: WorkState) -> dict:
        if "report_audit" in state:
            status = "approved" if state["report_audit"].approved else "review_failed"
        else:
            status = "review_failed" if state["papers"] else "needs_full_text"
        self.step("supervisor", {"approved": "独立审核通过，研究成果已保存。", "review_failed": "审核意见已保存，成果尚未验收通过。",
                                 "needs_full_text": "已保存检索记录。导入有效全文后可再运行分析。"}[status])
        return {"status": status}

    def build(self):
        single = StateGraph(WorkState)
        single.add_node("extract", self.analyze)
        single.add_node("method", self.method)
        single.add_edge(START, "extract")
        single.add_edge("extract", "method")
        single.add_edge("method", END)
        cross = StateGraph(WorkState)
        cross.add_node("compare", self.comparison)
        cross.add_node("gaps", self.gap)
        cross.add_node("write", self.synthesis)
        cross.add_edge(START, "compare")
        cross.add_edge("compare", "gaps")
        cross.add_edge("gaps", "write")
        cross.add_edge("write", END)
        graph = StateGraph(WorkState)
        for name, node in (("plan_study", self.plan), ("search_papers", self.search), ("paper_start", self.paper_start),
                           ("paper_analysis", single.compile()), ("review_paper", self.paper_review),
                           ("finish_paper", self.paper_finish), ("cross_start", self.cross_start),
                           ("synthesize_study", cross.compile()), ("review_report", self.final_review),
                           ("comparison", self.comparison), ("gap", self.gap), ("synthesis", self.synthesis), ("finish", self.finish)):
            graph.add_node(name, node)
        graph.add_edge(START, "plan_study")
        graph.add_edge("plan_study", "search_papers")
        graph.add_conditional_edges("search_papers", lambda state: "paper_start" if state["papers"] else "finish", ["paper_start", "finish"])
        graph.add_edge("paper_start", "paper_analysis")
        graph.add_edge("paper_analysis", "review_paper")
        graph.add_conditional_edges("review_paper", self.after_paper_review, ["finish_paper", "paper_analysis"])
        graph.add_conditional_edges("finish_paper", self.after_paper, ["paper_start", "cross_start", "finish"])
        graph.add_edge("cross_start", "synthesize_study")
        graph.add_edge("synthesize_study", "review_report")
        graph.add_conditional_edges("review_report", self.after_final, ["comparison", "gap", "synthesis", "finish"])
        graph.add_edge("comparison", "gap")
        graph.add_edge("gap", "synthesis")
        graph.add_edge("synthesis", "review_report")
        graph.add_edge("finish", END)
        return graph.compile()
