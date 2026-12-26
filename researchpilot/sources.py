import asyncio
import hashlib
import json
import re
from urllib.parse import urljoin, urlsplit

import httpx

from .documents import MAX_PDF_BYTES, PDFError, index_pdf
from .schema import Paper, Source, StudyRequest
from .settings import Settings
from .storage import Store


def canonical_doi(value: str) -> str:
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.I).lower()


def paper_record(provider: str, external_id: str, title: str, **fields) -> Paper:
    doi = canonical_doi(fields.pop("doi", ""))
    identity = doi or re.sub(r"[\W_]+", "", title.casefold()) or f"{provider}:{external_id}"
    url = fields.pop("url", "")
    if urlsplit(url).scheme not in ("http", "https"):
        url = ""
    return Paper(id=hashlib.sha256(identity.encode()).hexdigest()[:24], title=title.strip(), doi=doi,
                 sources=[Source(provider=provider, external_id=external_id, url=url)], **fields)


def merge_papers(papers: list[Paper]) -> list[Paper]:
    by_id: dict[str, Paper] = {}
    for paper in papers:
        if paper.id not in by_id:
            by_id[paper.id] = paper.model_copy(deep=True)
            continue
        current = by_id[paper.id]
        known = {(source.provider, source.external_id, source.url) for source in current.sources}
        current.sources.extend(source for source in paper.sources if (source.provider, source.external_id, source.url) not in known)
        for field in ("abstract", "open_pdf_url", "authors", "year", "doi"):
            if not getattr(current, field):
                setattr(current, field, getattr(paper, field))
    return list(by_id.values())


def year(value) -> int | None:
    match = re.match(r"^\d{4}", str(value or ""))
    return int(match.group()) if match else None


class ToolRouter:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def search(self, provider: str, query: str, request: StudyRequest) -> list[Paper]:
        if self.settings.mcp_url and self.settings.mcp_tool and provider == self.settings.mcp_source:
            return await self.mcp_search(provider, query, request.max_papers)
        if provider == "openalex":
            return await self.openalex(query, request)
        if provider == "sciencedirect":
            if self.settings.elsevier_key:
                return await self.sciencedirect(query, request)
            return await self.browser_search(query, request.max_papers)
        raise ValueError("知网需配置有访问权限的 MCP 服务，也可以直接导入已取得的 PDF。")

    async def openalex(self, query: str, request: StudyRequest) -> list[Paper]:
        params = {"search": query, "per_page": request.max_papers}
        if self.settings.openalex_key:
            params["api_key"] = self.settings.openalex_key
        dates = []
        if request.year_from:
            dates.append(f"from_publication_date:{request.year_from}-01-01")
        if request.year_to:
            dates.append(f"to_publication_date:{request.year_to}-12-31")
        if dates:
            params["filter"] = ",".join(dates)
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.get("https://api.openalex.org/works", params=params)
            response.raise_for_status()
        papers = []
        for item in response.json().get("results", []):
            title = item.get("title") or ""
            if not title.strip():
                continue
            terms = item.get("abstract_inverted_index") or {}
            abstract = " ".join(term for _, term in sorted((offset, term) for term, offsets in terms.items() for offset in offsets))
            location = item.get("best_oa_location") or {}
            pdf_url = (location.get("pdf_url") or "") if location.get("is_oa") else ""
            authors = [(author.get("author") or {}).get("display_name") for author in item.get("authorships", [])]
            papers.append(paper_record("openalex", item.get("id") or "", title, year=year(item.get("publication_year")),
                                      doi=item.get("doi") or "", authors=[author for author in authors if author],
                                      abstract=abstract, url=item.get("doi") or item.get("id") or "", open_pdf_url=pdf_url))
        return papers

    async def sciencedirect(self, query: str, request: StudyRequest) -> list[Paper]:
        async with httpx.AsyncClient(timeout=25, headers={"X-ELS-APIKey": self.settings.elsevier_key}) as client:
            response = await client.put("https://api.elsevier.com/content/search/sciencedirect",
                                        json={"qs": query, "display": {"show": request.max_papers, "offset": 0}})
            response.raise_for_status()
        papers = []
        for item in response.json().get("results", []):
            title = item.get("title") or ""
            if not title.strip():
                continue
            doi = item.get("doi") or ""
            authors = [author.get("name") or author.get("displayName") for author in (item.get("authors") or []) if isinstance(author, dict)]
            papers.append(paper_record("sciencedirect", item.get("pii") or doi, title, doi=doi,
                                      year=year(item.get("publicationDate") or item.get("coverDate")),
                                      authors=[author for author in authors if author], url=item.get("uri") or ""))
        return papers

    async def browser_search(self, query: str, limit: int) -> list[Paper]:
        from playwright.async_api import Error, async_playwright

        try:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch()
                try:
                    page = await browser.new_page()
                    response = await page.goto(str(httpx.URL("https://www.sciencedirect.com/search", params={"qs": query})),
                                               wait_until="domcontentloaded", timeout=25_000)
                    if response is not None and not response.ok:
                        raise ValueError(f"ScienceDirect 网页检索返回 HTTP {response.status}。可配置官方 API 或导入已有 PDF。")
                    links = page.locator("a.result-list-title-link[href*='/article/']")
                    await links.first.wait_for(timeout=8_000)
                    papers = []
                    for link in (await links.all())[:limit]:
                        title = (await link.inner_text()).strip()
                        url = await link.get_attribute("href")
                        if title and url:
                            papers.append(paper_record("sciencedirect-browser", url.rsplit("/", 1)[-1], title,
                                                       url=urljoin("https://www.sciencedirect.com", url)))
                    return papers
                finally:
                    await browser.close()
        except Error as error:
            raise ValueError("ScienceDirect 网页未返回可读取的检索结果。请确认 Chromium 已安装、页面可访问，或配置官方 API。") from error

    async def mcp_search(self, provider: str, query: str, limit: int) -> list[Paper]:
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client

        try:
            async with asyncio.timeout(35), streamablehttp_client(self.settings.mcp_url) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    if self.settings.mcp_tool not in {tool.name for tool in tools.tools}:
                        raise ValueError("MCP 服务未公开配置的检索工具。")
                    result = await session.call_tool(self.settings.mcp_tool, {"query": query, "limit": limit})
        except (TimeoutError, ExceptionGroup) as error:
            raise ValueError("MCP 检索服务连接或调用失败。") from error
        if result.isError:
            raise ValueError("MCP 检索工具返回错误。")
        structured = result.structuredContent
        if structured is None:
            structured = next((json.loads(item.text) for item in result.content if item.type == "text"), {})
        items = structured.get("papers", []) if isinstance(structured, dict) else structured
        if not isinstance(items, list):
            raise ValueError("MCP 检索返回值应包含 papers 列表。")
        return [paper_record(provider, str(item.get("id", "")), item["title"], doi=item.get("doi") or "",
                             url=item.get("url") or "", abstract=item.get("abstract") or "", year=year(item.get("year")),
                             authors=item.get("authors") or []) for item in items[:limit] if isinstance(item, dict) and item.get("title")]


OPEN_PDF_DOMAINS = ("arxiv.org", "europepmc.org", "ncbi.nlm.nih.gov", "plos.org", "biorxiv.org", "zenodo.org", "mdpi.com", "osti.gov")


def open_pdf_url(url: str) -> bool:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and not parsed.username and parsed.port in (None, 443) and any(
        host == domain or host.endswith("." + domain) for domain in OPEN_PDF_DOMAINS)


async def obtain_pdf(store: Store, paper: Paper) -> Paper:
    url = paper.open_pdf_url
    async with httpx.AsyncClient(timeout=25) as client:
        for _ in range(4):
            if not open_pdf_url(url):
                raise PDFError("开放全文来源暂未启用自动下载，可手动导入 PDF。")
            async with client.stream("GET", url) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    continue
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_PDF_BYTES:
                        raise PDFError("开放全文超过 30 MB。")
                return await asyncio.to_thread(index_pdf, store, bytes(content), paper.title, paper)
    raise PDFError("开放全文重定向次数过多。")
