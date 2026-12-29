from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Source(BaseModel):
    provider: str
    external_id: str = ""
    url: str = ""
    mcp_server_id: str = ""
    tool: str = ""
    retrieved_at: str = Field(default_factory=now)


class Paper(BaseModel):
    id: str
    title: str
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    doi: str = ""
    abstract: str = ""
    sources: list[Source] = Field(default_factory=list)
    open_pdf_url: str = ""
    full_text: Literal["unavailable", "available", "indexed", "needs_ocr", "failed"] = "unavailable"
    full_text_note: str = ""
    full_text_format: Literal["pdf", "xml", "html"] = "pdf"
    acquisition_attempts: list[dict] = Field(default_factory=list)


class Fragment(BaseModel):
    id: str
    paper_id: str
    page: int | None = Field(default=None, ge=1)
    locator: str = ""
    section: str = "正文"
    kind: Literal["text", "table", "figure"] = "text"
    origin: Literal["source", "model_interpretation"] = "source"
    metadata: dict = Field(default_factory=dict)
    bbox: tuple[float, float, float, float]
    text: str


SearchProvider = Literal["openalex", "doaj", "crossref", "sciencedirect", "cnki", "paper_mcp", "sciencedirect_browser"]


class StudyRequest(BaseModel):
    question: str = Field(min_length=3, max_length=4000)
    paper_ids: list[str] = Field(default_factory=list, max_length=12)
    providers: list[SearchProvider] = Field(default_factory=list, max_length=7)
    max_papers: int = Field(default=4, ge=1, le=8)
    year_from: int | None = Field(default=None, ge=1500, le=2100)
    year_to: int | None = Field(default=None, ge=1500, le=2100)
    fetch_open_full_text: bool = True
    external_consent: bool = False
    connection_version: int | None = None
    access_grant: str = ''
    reranker_revision: str | None = None


class Plan(BaseModel):
    questions: list[str]
    queries: list[str]
    inclusion: list[str]
    exclusion: list[str] = Field(default_factory=list)
    scope: str = ''


class Screening(BaseModel):
    relevant_paper_ids: list[str]
    reasons: dict[str, str] = Field(default_factory=dict)


class PaperSelection(BaseModel):
    paper_ids: list[str] = Field(min_length=1, max_length=12)
    exclusion_reasons: dict[str,str] = Field(default_factory=dict)


class Claim(BaseModel):
    text: str
    evidence: list[str] = Field(min_length=1)


class Experiment(BaseModel):
    group: str
    conditions: dict[str, str] = Field(default_factory=dict)
    metric: str
    value: str
    unit: str
    evidence: list[str] = Field(min_length=1)


class Analysis(BaseModel):
    background: str
    methods: str
    claims: list[Claim]
    experiments: list[Experiment]
    limitations: list[str]


class Issue(BaseModel):
    reason: str
    evidence: list[str] = Field(default_factory=list)
    target: str = ""


class Audit(BaseModel):
    approved: bool
    issues: list[Issue]


class ComparisonRow(BaseModel):
    topic: str
    findings: list[Claim]
    comparability: str
    comparability_status: Literal['direct', 'qualified', 'not_comparable'] = 'qualified'
    paper_ids: list[str] = Field(default_factory=list)
    condition_differences: list[str] = Field(default_factory=list)


class Comparison(BaseModel):
    rows: list[ComparisonRow]


class Gaps(BaseModel):
    scope: str
    findings: list[Claim]


class Report(BaseModel):
    title: str
    scope: str
    conclusions: list[Claim]
    limitations: list[str]
