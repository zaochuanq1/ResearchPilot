import asyncio
import hashlib
import json
import re
from html import unescape
from urllib.parse import quote, urljoin, urlsplit
from pathlib import Path

import httpx

from .documents import MAX_PDF_BYTES, PDFError, save_pdf
from .schema import Paper, Source, StudyRequest, now
from .settings import Settings
from .storage import Store
from .mcp_gateway import MCPGateway, browser_mode
from .browser_files import matching_paths, find_native_pdf


def canonical_doi(value: str) -> str:
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", value.strip(), flags=re.I).lower()


def academic_domain(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or '').lower()
        if parsed.scheme != 'https' or parsed.username or parsed.password:
            return None
        return next((d for d in ('cnki.net', 'sciencedirect.com') if host == d or host.endswith('.' + d)), None)
    except ValueError:
        return None


def browser_acquisition_providers(paper: Paper, providers: list[str]) -> list[str]:
    """Only websites included in this study; prefer an existing article link."""
    allowed = list(dict.fromkeys('sciencedirect' if p == 'sciencedirect_browser' else p
                                for p in providers if p in {'cnki', 'sciencedirect_browser'}))
    linked = ['cnki' if academic_domain(s.url) == 'cnki.net' else 'sciencedirect'
              for s in paper.sources if academic_domain(s.url)]
    return sorted(allowed, key=lambda p: p not in linked)


def same_paper(expected: Paper, candidate: Paper) -> bool:
    if expected.doi and candidate.doi:
        return canonical_doi(expected.doi) == canonical_doi(candidate.doi)
    title = lambda p: re.sub(r'[\W_]+', '', p.title.casefold())
    return bool(title(expected)) and title(expected) == title(candidate) and not (
        expected.year and candidate.year and expected.year != candidate.year)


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
        known = {(source.provider, source.external_id, source.url, source.mcp_server_id, source.tool) for source in current.sources}
        current.sources.extend(source for source in paper.sources
                               if (source.provider, source.external_id, source.url, source.mcp_server_id, source.tool) not in known)
        for field in ("abstract", "open_pdf_url", "authors", "year", "doi"):
            if not getattr(current, field):
                setattr(current, field, getattr(paper, field))
    return list(by_id.values())


def year(value) -> int | None:
    match = re.match(r"^\d{4}", str(value or ""))
    return int(match.group()) if match else None


def mcp_content(result):
    if result.structuredContent is not None:
        data = result.structuredContent
        return data["result"] if isinstance(data, dict) and set(data) == {"result"} else data
    text = next((item.text for item in result.content if item.type == "text"), "")
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text.strip()


def source_modes(settings: Settings, gateway: MCPGateway | None = None) -> dict[str, str]:
    modes = {"openalex": "api", "doaj": "api", "crossref": "api",
             "sciencedirect": "api",
             "cnki": "unconfigured", "sciencedirect_browser": "unconfigured"}
    if settings.mcp_url and settings.mcp_tool and settings.mcp_source in modes:
        modes[settings.mcp_source] = "mcp"
    if gateway is not None:
        try:
            gateway.enabled_server("browser")
            browser_ready = True
        except ValueError:
            browser_ready = False
        if browser_ready:
            modes["sciencedirect_browser"] = "browser"
            if modes["cnki"] == "unconfigured":
                modes["cnki"] = "browser"
        modes["paper_mcp"] = "mcp" if any(server["config"].get("purpose") == "paper" and server["config"]["enabled"]
                                           for server in gateway.servers()) else "unconfigured"
    return modes


def candidate_limit(request: StudyRequest) -> int:
    return min(12, 3 * request.max_papers)


class SourceUnavailable(ValueError):
    pass


class ToolRouter:
    def __init__(self, settings: Settings, gateway: MCPGateway | None = None):
        self.settings = settings
        self.gateway = gateway

    def source_fingerprint(self, provider: str) -> str:
        values = {"mode": source_modes(self.settings, self.gateway).get(provider),
                  "key": self.settings.elsevier_key if provider == "sciencedirect" else self.settings.openalex_key if provider == "openalex" else ""}
        if values['mode'] == 'mcp' and provider == self.settings.mcp_source:
            values['legacy_mcp'] = {'url':self.settings.mcp_url,'tool':self.settings.mcp_tool,
                                    'token_hash':hashlib.sha256(self.settings.mcp_token.encode()).hexdigest()}
        if self.gateway and (provider == "paper_mcp" or values["mode"] == "browser"):
            purpose = "paper" if provider == "paper_mcp" else "browser"
            values["servers"] = [{'id':s['id'],'config':s['config'],
                'tools':[{'name':t['name'],'enabled':t['enabled'],'schema':t.get('input_schema')} for t in s['tools']]}
                for s in self.gateway.servers() if s['config'].get('purpose') == purpose]
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    def source_states(self) -> dict:
        if not self.gateway:
            return {}
        with self.gateway.store.connect() as db:
            rows = db.execute("SELECT provider,payload FROM source_states").fetchall()
        states = {row["provider"]: json.loads(row["payload"]) for row in rows}
        for provider, state in states.items():
            if state.get("fingerprint") != self.source_fingerprint(provider):
                state.update(state="configuration_changed", ready=False, message="来源配置已变化，请重新初始化。")
            elif state.get("mode") == "browser":
                try:
                    self.gateway.require_browser_authorization(self.gateway.enabled_server("browser"), provider)
                except ValueError:
                    state.update(state="authorization_required", ready=False, message="Chrome 当前尚未授权该来源标签页。")
        return states

    async def initialize(self, provider: str, open_login: bool = True) -> dict:
        mode = source_modes(self.settings, self.gateway).get(provider)
        state = {"provider": provider, "mode": mode, "checked_at": now(), "ready": False,
                 "fingerprint": self.source_fingerprint(provider)}
        try:
            if mode == "unconfigured" or mode is None:
                raise SourceUnavailable("请先配置并启用相应的 MCP 服务或 API。")
            if mode == "browser":
                observed = await self.browser_session(provider, open_login)
                state.update(observed)
                state["ready"] = observed.get("account_session", False) or observed.get("institution_access", False)
                state["state"] = "ready" if state["ready"] else "login_required"
                state["message"] = "已检测到登录或机构访问标记，可复用会话检索；全文权限仍需逐篇验证。" if state["ready"] else "请在已授权的浏览器标签页内手动完成登录或验证码，再重新检测。"
            else:
                if provider == "sciencedirect" and not self.settings.elsevier_key:
                    raise SourceUnavailable("请在文献来源设置中填写 Elsevier API Key。")
                papers = await self.search(provider, "electrocoagulation", StudyRequest(question="electrocoagulation", max_papers=1))
                state.update(state="ready", ready=True, message="真实检索接口调用成功。", probe_count=len(papers))
        except httpx.HTTPStatusError as error:
            state.update(state="error", message=f"来源初始化返回 HTTP {error.response.status_code}，请检查权限、配置或服务限制。")
        except (ValueError, httpx.RequestError) as error:
            message = str(error) if isinstance(error, SourceUnavailable) else "来源连接失败，请核对配置、网络及服务状态。"
            state.update(state="error", message=message)
        if self.gateway:
            with self.gateway.store.connect() as db:
                db.execute("INSERT INTO source_states VALUES (?,?) ON CONFLICT(provider) DO UPDATE SET payload=excluded.payload",
                           (provider, json.dumps(state, ensure_ascii=False)))
        return state

    async def browser_code(self, code: str, provider: str | None = None):
        if not self.gateway:
            raise SourceUnavailable("请先配置 Browser MCP。")
        server = self.gateway.enabled_server("browser")
        try:
            self.gateway.require_browser_authorization(server, provider)
        except ValueError as error:
            raise SourceUnavailable(str(error)) from error
        if not server["config"].get("keep_alive"):
            raise SourceUnavailable("Browser MCP 需要启用保持连接以复用登录会话。")
        code_tool = next((tool["name"] for tool in server["tools"] if tool["name"] in {"browser_run_code", "browser_run_code_unsafe"} and tool["enabled"]), None)
        if code_tool is None:
            raise SourceUnavailable("请在 MCP 管理中启用当前版本的 Playwright 代码执行工具，用于受控的会话检测和全文获取。")
        result = await self.gateway.call(server["id"], code_tool, {"code": code})
        value = mcp_content(result)
        if isinstance(value, str):
            value = value.split("### Result\n", 1)[-1].split("\n### ", 1)[0].strip()
            if value.startswith("```"):
                value = value.split("\n", 1)[-1].rsplit("```", 1)[0]
            try:
                value = json.loads(value)
            except ValueError as error:
                raise SourceUnavailable("Browser MCP 未返回可验证的结构化结果。") from error
        return value

    async def browser_session(self, provider: str, open_login: bool) -> dict:
        cnki = provider == "cnki"
        domain = "cnki.net" if cnki else "sciencedirect.com"
        home = "https://www.cnki.net/" if cnki else "https://www.sciencedirect.com/"
        extension = browser_mode(self.gateway.enabled_server("browser")) == "extension"
        code = """async (page) => {
          const domain = DOMAIN;
          const context = page.context();
          let target = context.pages().find(p => { try { const h=new URL(p.url()).hostname; return h===domain || h.endsWith('.'+domain); } catch { return false; } });
          let status = null;
          if (!target && OPEN && !EXTENSION) { target=await context.newPage(); const response=await target.goto(HOME,{waitUntil:'domcontentloaded',timeout:30000}); status=response?.status(); }
          if (!target) return {account_session:false,institution_access:false,http_status:status};
          if (OPEN) await target.bringToFront();
          let account=false,institution=false;
          const pages=context.pages().filter(p=>{try{const h=new URL(p.url()).hostname;return h===domain||h.endsWith('.'+domain)}catch{return false}});
          for (const candidate of pages) {
            for (const frame of candidate.frames()) {
              let host;try{host=new URL(frame.url()).hostname}catch{continue}
              if (!(host===domain||host.endsWith('.'+domain))) continue;
              const text=(await frame.locator('body').innerText({timeout:3000}).catch(()=>''));
              account=account||/sign out|log out|退出登录|退出账号|退出账户/i.test(text)||await frame.getByText('退出',{exact:true}).first().isVisible().catch(()=>false);
              institution=institution||/access provided by|brought to you by|机构用户已登录|机构名称[:：]|海南大学|Hainan University|太原理工大学|Taiyuan University/i.test(text.slice(0,20000));
            }
          }
          return {account_session:account,institution_access:institution,http_status:status,host:new URL(target.url()).hostname};
        }""".replace("DOMAIN", json.dumps(domain)).replace("HOME", json.dumps(home)).replace("OPEN", "true" if open_login else "false").replace("EXTENSION", "true" if extension else "false")
        return await self.browser_code(code, provider)

    async def search(self, provider: str, query: str, request: StudyRequest) -> list[Paper]:
        if provider == "paper_mcp":
            return await self.paper_mcp_search(query, request)
        mode = source_modes(self.settings, self.gateway).get(provider)
        if mode == "browser":
            return await self.browser_mcp_search(provider, query, candidate_limit(request))
        if mode == "mcp":
            return await self.mcp_search(provider, query, request.max_papers)
        if provider == "openalex":
            return await self.openalex(query, request)
        if provider == "doaj":
            return await self.doaj(query, request)
        if provider == "crossref":
            return await self.crossref(query, request)
        if provider == "sciencedirect":
            if mode == "api":
                return await self.sciencedirect(query, request)
            return await self.browser_search(query, request.max_papers)
        raise SourceUnavailable("知网需配置有访问权限的 MCP 服务。")

    async def browser_mcp_search(self, provider: str, query: str, limit: int) -> list[Paper]:
        cnki = provider == "cnki"
        domain = "cnki.net" if cnki else "sciencedirect.com"
        url = "https://kns.cnki.net/kns8s/defaultresult/index?kw=" + quote(query) if cnki else str(httpx.URL("https://www.sciencedirect.com/search", params={"qs": query}))
        extension = browser_mode(self.gateway.enabled_server("browser")) == "extension"
        selector = 'a.fz14,a[href*="/detail/"],a[href*="detail.aspx"]' if cnki else 'a.result-list-title-link,a[href*="/science/article/"]'
        code = """async (page) => {
          const context=page.context(), domain=DOMAIN;
          let target=context.pages().find(p => { try { const h=new URL(p.url()).hostname; return h===domain || h.endsWith('.'+domain); } catch { return false; } });
          if (!target && EXTENSION) return {status:0,papers:[],reason:"所需授权标签页不再可用，请重新连接。"};
          if (!target) target=await context.newPage();
          const response=await target.goto(__TARGET_URL__,{waitUntil:'domcontentloaded',timeout:30000});
          if (response && response.status()>=400) return {status:response.status(),papers:[]};
          await target.locator(SELECTOR).first().waitFor({timeout:15000}).catch(()=>{});
          const papers=await target.locator(SELECTOR).evaluateAll(links => links.map(a=>{
            const row=a.closest('tr')||a.closest('article')||a.closest('li');
            const text=s=>(row?.querySelector(s)?.textContent||'').trim();
            const authors=text('.author').split(/[;；,，、]/).map(x=>x.trim()).filter(Boolean);
            const date=text('.date')||text('time');
            const year=date.match(/(?:19|20)\d{2}/)?.[0]||null;
            const doi=text('.doi').match(/10\.\d{4,9}\/\S+/)?.[0]||'';
            return {title:a.innerText.trim(),url:a.href,authors,year,doi,abstract:text('.abstract')};
          }).filter(x=>x.title.length>0&&!/^(摘要|全文|下载|PDF|详情|查看详情|Abstract|Full text|Download)$/i.test(x.title)));
          return {status:response?.status(),papers:papers.slice(0,LIMIT)};
        }""".replace("DOMAIN",json.dumps(domain)).replace("__TARGET_URL__",json.dumps(url)).replace("SELECTOR",json.dumps(selector)).replace("LIMIT",str(limit)).replace("EXTENSION", "true" if extension else "false")
        data = await self.browser_code(code, provider)
        if data.get("reason"):
            raise SourceUnavailable(data["reason"])
        if data.get("status", 200) and data["status"] >= 400:
            raise SourceUnavailable(f"学术网站网页检索返回 HTTP {data['status']}，请检查登录与实际访问权限。")
        return merge_papers([paper_record(provider, item["url"], item["title"], url=item["url"],
            authors=item.get('authors') or [],year=year(item.get('year')),doi=item.get('doi') or '',abstract=item.get('abstract') or '') for item in data.get("papers", [])])

    async def elsevier_full_text(self, store: Store, paper: Paper) -> Paper:
        from .documents import save_structured_fulltext
        pii = next((s.external_id for s in paper.sources if s.provider=='sciencedirect' and not s.external_id.startswith(('10.','http'))), '')
        response = await self.elsevier_article_request(paper.doi, pii, 'FULL', 'text/xml')
        return await asyncio.to_thread(save_structured_fulltext, store, response.content, paper, "xml")

    async def elsevier_article_request(self, doi: str = '', pii: str = '', view: str = 'META_ABS', accept: str = 'application/json'):
        if not self.settings.elsevier_key:
            raise SourceUnavailable('请先配置 Elsevier API Key；Key 不代表已有全文权限。')
        doi = re.sub(r'^https?://(?:dx\.)?doi\.org/', '', doi.strip())
        if doi:
            if not re.fullmatch(r'10\.\d{4,9}/\S+',doi):
                raise SourceUnavailable('DOI 格式无效。')
            identifier = 'doi/' + quote(doi,safe='')
        elif re.fullmatch(r'[A-Za-z0-9()-]{8,40}',pii):
            identifier = 'pii/' + quote(pii,safe='')
        else:
            raise SourceUnavailable('请提供有效 DOI 或 PII。')
        async with httpx.AsyncClient(timeout=60,headers={'X-ELS-APIKey':self.settings.elsevier_key,'Accept':accept}) as client:
            async with client.stream('GET','https://api.elsevier.com/content/article/'+identifier,params={'view':view}) as response:
                response.raise_for_status()
                parts = bytearray()
                async for chunk in response.aiter_bytes():
                    parts.extend(chunk)
                    if len(parts)>MAX_PDF_BYTES:
                        raise PDFError('Elsevier 响应超过 30 MB。')
                return httpx.Response(response.status_code,content=bytes(parts),headers=response.headers,request=response.request)

    async def elsevier_metadata(self, doi: str = '', pii: str = '') -> Paper:
        response = await self.elsevier_article_request(doi,pii)
        result = response.json().get('full-text-retrieval-response',{})
        core = result.get('coredata') or {}
        title = core.get('dc:title')
        if not isinstance(title,str) or not title.strip():
            raise SourceUnavailable('Elsevier 未返回可用的论文元数据。')
        authors = core.get('dc:creator') or (result.get('authors') or {}).get('author') or []
        if isinstance(authors,(str,dict)):
            authors=[authors]
        names = [a if isinstance(a,str) else a.get('ce:indexed-name') or a.get('$') or a.get('name') or '' for a in authors]
        return paper_record('sciencedirect',core.get('pii') or pii or doi,title,
            doi=core.get('prism:doi') or doi,year=year(core.get('prism:coverDate')),authors=[n for n in names if n],
            abstract=unescape(re.sub(r'<[^>]+>',' ',core.get('dc:description') or '')),
            url=core.get('prism:url') or ('https://www.sciencedirect.com/science/article/pii/'+pii if pii else 'https://doi.org/'+doi))

    async def resolve_browser_source(self, paper: Paper, provider: str) -> Source:
        if not self.gateway or provider not in {'cnki', 'sciencedirect'}:
            raise SourceUnavailable('请先配置并授权本次研究所选网站的 Browser MCP。')
        try:
            server = self.gateway.enabled_server('browser')
            self.gateway.require_browser_authorization(server, provider)
        except ValueError as error:
            raise SourceUnavailable(str(error)) from error
        domain = 'cnki.net' if provider == 'cnki' else 'sciencedirect.com'
        source = next((s for s in paper.sources if academic_domain(s.url) == domain), None)
        if source:
            return source
        for query in dict.fromkeys(q for q in [paper.doi, paper.title] if q.strip()):
            found = await self.browser_mcp_search(provider, query, 12)
            matches = [p for p in found if same_paper(paper, p)
                       and any(academic_domain(s.url) == domain for s in p.sources)]
            if len(matches) > 1:
                raise SourceUnavailable('网站检索返回多个同名论文，无法唯一核对；请补充 DOI 或年份，未下载其他论文。')
            if not matches:
                continue
            matched = matches[0]
            source = next(s for s in matched.sources if academic_domain(s.url) == domain)
            known = {(s.provider, s.url) for s in paper.sources}
            paper.sources.extend(s for s in matched.sources if (s.provider, s.url) not in known)
            for field in ('doi', 'authors', 'year', 'abstract'):
                if not getattr(paper, field):
                    setattr(paper, field, getattr(matched, field))
            return source
        site = '知网' if provider == 'cnki' else 'ScienceDirect'
        raise SourceUnavailable(f'{site} 未找到 DOI 或完整标题匹配的论文，未点击不匹配结果。')

    async def browser_full_text(self, store: Store, paper: Paper, provider: str | None = None) -> Paper:
        if provider is None:
            domain = next((academic_domain(s.url) for s in paper.sources if academic_domain(s.url)), None)
            if not domain:
                raise SourceUnavailable('论文没有学术网站地址，请指定本研究已选择的浏览器来源以按标题检索。')
            provider = 'cnki' if domain == 'cnki.net' else 'sciencedirect'
        source = await self.resolve_browser_source(paper, provider)
        store.put_paper(paper)
        domain = academic_domain(source.url)
        server = self.gateway.enabled_server('browser')
        extension = browser_mode(server) == "extension"
        native_dir = Path(server["config"].get("chrome_download_dir") or (Path.home() / "Downloads"))
        before = matching_paths(native_dir, paper.title) if extension else set()
        import time
        started_ns = time.time_ns()
        from uuid import uuid4
        # A fresh filename prevents accidentally accepting an earlier/manual download.
        output = store.directory / "browser-downloads" / f"{paper.id}-{uuid4().hex}.pdf"
        output.parent.mkdir(exist_ok=True)
        code = r"""async (page) => {
          const domain=__DOMAIN__, context=page.context();
          const allowed = u => { try {const h = new URL(u).hostname; return h===domain || h.endsWith('.'+domain);} catch {return false;} };
          const target=context.pages().find(p=>allowed(p.url()));
          if (!target) return {ok:false,reason:'所需授权标签页不可用，请重新连接或手动打开网站。'};
          const response=await target.goto(__TARGET_URL__,{waitUntil:'domcontentloaded',timeout:30000});
          if (response && response.status()>=400) return {ok:false,reason:'页面返回 HTTP '+response.status()};
          if (!allowed(target.url())) return {ok:false,reason:'页面跳转到其他网站，请手动完成登录后重试。'};
          const pdfName=/^\s*(PDF\s*(下载|全文)|下载\s*PDF|Download\s*PDF|View\s*PDF|PDF)\s*$/i;
          let button=null;
          const candidates = [target.getByRole('link',{name:pdfName}),target.getByRole('button',{name:pdfName}),
                                 target.getByText(pdfName,{exact:true}), target.locator('#pdfDown, #pdfdown, a.btn-dlpdf')];
          await Promise.any(candidates.map(group=>group.first().waitFor({state:'visible',timeout:8000}))).catch(()=>{});
          for (const selector of candidates) {
            for (const candidate of await selector.all()) {
              if (await candidate.isVisible().catch(()=>false)) {button=candidate;break;}
            }
            if (button) break;
          }
          if (!button) return {ok:false,reason:'未找到可见 PDF 下载按钮；请检查登录、机构权限或验证码。'};
          const result = await Promise.allSettled([
            target.waitForEvent('download',{timeout:20000}),
            button.click({timeout:10000})
          ]);
          if (result[0].status !== 'fulfilled') {
            return {ok:false,clicked:result[1].status==='fulfilled', reason:result[1].status==='rejected'?'PDF 下载按钮无法点击，请检查页面提示。':'点击 PDF 后没有收到下载事件。'};
          }
          const download=result[0].value;
          if (await download.failure()) return {ok:false,reason:'浏览器报告文件下载失败。'};
          if (!download.suggestedFilename().toLowerCase().endsWith('.pdf')) return {ok:false,reason:'浏览器返回非 PDF 文件，未作为有效全文导入。'};
          await download.saveAs(__OUTPUT__);
          return {ok:true};
        }""".replace("__DOMAIN__", json.dumps(domain)).replace("__TARGET_URL__", json.dumps(source.url)).replace("__OUTPUT__", json.dumps(str(output)))
        try:
            result = await self.browser_code(code, provider)
            if not isinstance(result, dict) or not result.get("ok"):
                if extension and isinstance(result, dict) and result.get("clicked") is True:
                    content = await find_native_pdf(native_dir, paper.title, before, started_ns)
                    if content is not None:
                        return await asyncio.to_thread(save_pdf, store, content, paper.title, paper)
                    raise SourceUnavailable("扩展未收到下载事件，Chrome 下载目录亦未找到本次新增且身份匹配的完整 PDF。")
                raise SourceUnavailable(result.get("reason", "浏览器未取得可验证全文。") if isinstance(result, dict) else "浏览器未返回有效下载结果。")
            if not output.is_file():
                raise SourceUnavailable("浏览器报告成功但未生成本次下载文件。")
            return await asyncio.to_thread(save_pdf, store, output.read_bytes(), paper.title, paper)
        finally:
            # Keep original user downloads intact; only remove this attempt's staging file.
            output.unlink(missing_ok=True)

    async def paper_mcp_search(self, query: str, request: StudyRequest) -> list[Paper]:
        if self.gateway is None:
            raise SourceUnavailable("请先在 MCP 管理中配置论文服务。")
        server = self.gateway.enabled_server("paper")
        result = await self.gateway.call(server["id"], "search_papers", {
            "query": query, "max_results_per_source": candidate_limit(request),
            "sources": server["config"].get("paper_sources", "europepmc,openalex"),
        })
        data = mcp_content(result)
        if not isinstance(data, dict) or not isinstance(data.get("papers"), list):
            raise SourceUnavailable("Paper MCP 未返回有效的论文列表。")
        if not data["papers"] and data.get("errors"):
            raise SourceUnavailable("Paper MCP 所选来源未完成查询，请查看服务或网络状态。")
        papers = []
        for item in data["papers"]:
            if not isinstance(item, dict) or not item.get("title"):
                continue
            authors = item.get("authors") or []
            if isinstance(authors, str):
                authors = [author.strip() for author in authors.split(";") if author.strip()]
            paper = paper_record(item.get("source") or "paper_mcp", str(item.get("paper_id") or ""),
                                 item["title"], doi=item.get("doi") or "", abstract=item.get("abstract") or "",
                                 authors=authors, year=year(item.get("published_date")), url=item.get("url") or "",
                                 open_pdf_url=item.get("pdf_url") or "")
            paper.sources[0].mcp_server_id = server["id"]
            paper.sources[0].tool = "search_papers"
            papers.append(paper)
        return merge_papers(papers)

    async def acquire_via_mcp(self, store: Store, paper: Paper) -> Paper:
        if self.gateway is None:
            raise SourceUnavailable("Paper MCP Gateway 未配置。")
        if not any(source.mcp_server_id for source in paper.sources):
            candidates = await self.paper_mcp_search(paper.doi or paper.title, StudyRequest(question=paper.doi or paper.title, max_papers=1))
            exact = next((candidate for candidate in candidates if same_paper(paper, candidate)), None)
            if exact:
                paper.sources.extend(exact.sources)
                paper.open_pdf_url = paper.open_pdf_url or exact.open_pdf_url
        if not any(source.mcp_server_id for source in paper.sources):
            raise SourceUnavailable("Paper MCP 未检索到与当前论文匹配的条目，未尝试下载。")
        from uuid import uuid4
        directory = (store.directory / 'mcp-downloads' / f'{paper.id}-{uuid4().hex}').resolve()
        directory.mkdir(parents=True, exist_ok=True)
        for source in paper.sources:
            if not source.mcp_server_id:
                continue
            try:
                result = await self.gateway.call(source.mcp_server_id, "download_with_fallback", {
                    "source": source.provider, "paper_id": source.external_id, "doi": paper.doi,
                    "title": paper.title, "save_path": str(directory), "use_scihub": False,
                })
                value = mcp_content(result)
            except (ValueError, KeyError, OSError, httpx.HTTPError):
                continue
            if not isinstance(value, str) or len(value) > 4000:
                continue
            try:
                path = Path(value).resolve()
                if not path.is_relative_to(directory) or not path.is_file() or path.stat().st_size > MAX_PDF_BYTES:
                    continue
                return await asyncio.to_thread(save_pdf, store, path.read_bytes(), paper.title, paper)
            except (OSError, ValueError):
                continue
        raise PDFError("Paper MCP 未取得可验证的完整 PDF。")

    async def openalex(self, query: str, request: StudyRequest) -> list[Paper]:
        params = {"search": query, "per_page": candidate_limit(request)}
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

    async def doaj(self, query: str, request: StudyRequest) -> list[Paper]:
        if request.year_from or request.year_to:
            query = f"({query}) AND bibjson.year:[{request.year_from or 1500} TO {request.year_to or 2100}]"
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.get(f"https://doaj.org/api/v4/search/articles/{quote(query, safe='')}",
                                        params={"pageSize": candidate_limit(request)})
            response.raise_for_status()
        papers = []
        for item in response.json()["results"]:
            metadata = item.get("bibjson") or {}
            title = metadata.get("title") or ""
            if not title.strip():
                continue
            item_id = item.get("id") or ""
            doi = next((entry.get("id") for entry in metadata.get("identifier", []) if entry.get("type") == "doi"), "") or ""
            links = [link["url"] for link in metadata.get("link", []) if link.get("type") == "fulltext" and link.get("url")]
            pdf = next((url for url in links if urlsplit(url).path.lower().endswith((".pdf", "/pdf"))), "")
            papers.append(paper_record("doaj", item_id, title, doi=doi, year=year(metadata.get("year")),
                                      authors=[entry["name"] for entry in metadata.get("author", []) if entry.get("name")],
                                      abstract=metadata.get("abstract") or "", open_pdf_url=pdf,
                                      url=f"https://doaj.org/article/{item_id}" if item_id else next(iter(links), "")))
        return papers

    async def crossref(self, query: str, request: StudyRequest) -> list[Paper]:
        keywords = re.sub(r"\b(?:AND|OR|NOT)\b|[()\"]", " ", query)
        params = {"query.bibliographic": " ".join(keywords.split()), "rows": candidate_limit(request)}
        dates = []
        if request.year_from:
            dates.append(f"from-pub-date:{request.year_from}-01-01")
        if request.year_to:
            dates.append(f"until-pub-date:{request.year_to}-12-31")
        if dates:
            params["filter"] = ",".join(dates)
        async with httpx.AsyncClient(timeout=25) as client:
            response = await client.get("https://api.crossref.org/works", params=params)
            response.raise_for_status()
        papers = []
        for item in response.json()["message"]["items"]:
            title = next(iter(item.get("title") or []), "")
            if not title.strip():
                continue
            doi = item.get("DOI") or ""
            date_parts = (item.get("published") or item.get("issued") or {}).get("date-parts") or [[]]
            authors = [" ".join(filter(None, (entry.get("given"), entry.get("family")))) or entry.get("name")
                       for entry in item.get("author", [])]
            abstract = unescape(re.sub(r"<[^>]+>", " ", item.get("abstract") or ""))
            papers.append(paper_record("crossref", doi, title, doi=doi, url=item.get("URL") or "",
                                      year=year(next(iter(date_parts[0]), None)), abstract=abstract,
                                      authors=[author for author in authors if author]))
        return papers

    async def sciencedirect(self, query: str, request: StudyRequest) -> list[Paper]:
        if not self.settings.elsevier_key:
            raise SourceUnavailable('请先配置 Elsevier API Key。')
        payload = {'qs':query,'display':{'show':candidate_limit(request),'offset':0}}
        if request.year_from or request.year_to:
            payload['date']=f'{request.year_from or 1500}-{request.year_to or 2100}'
        async with httpx.AsyncClient(timeout=25, headers={"X-ELS-APIKey": self.settings.elsevier_key}) as client:
            response = await client.put("https://api.elsevier.com/content/search/sciencedirect",
                                        json=payload)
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
                                      authors=[author for author in authors if author], abstract=item.get('abstract') or '',
                                      url=item.get("uri") or ('https://www.sciencedirect.com/science/article/pii/'+item['pii'] if item.get('pii') else '')))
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
                        raise SourceUnavailable(f"ScienceDirect 网页检索返回 HTTP {response.status}。可配置官方 API 或导入已有 PDF。")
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
            headers = {"Authorization": f"Bearer {self.settings.mcp_token}"} if self.settings.mcp_token else None
            async with asyncio.timeout(35), streamablehttp_client(self.settings.mcp_url, headers=headers) as (read, write, _):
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


OPEN_PDF_DOMAINS = ("arxiv.org", "europepmc.org", "ncbi.nlm.nih.gov", "plos.org", "biorxiv.org", "zenodo.org", "mdpi.com", "osti.gov", "scholarworks.aub.edu.lb", "repositorio.unesp.br")


def open_pdf_url(url: str) -> bool:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and not parsed.username and parsed.port in (None, 443) and any(
        host == domain or host.endswith("." + domain) for domain in OPEN_PDF_DOMAINS)


async def obtain_pdf(store: Store, paper: Paper) -> Paper:
    url = paper.open_pdf_url
    parsed = urlsplit(url)
    bitstream = re.fullmatch(r"/bitstreams/([a-f0-9-]+)/download", parsed.path)
    if parsed.hostname in {"scholarworks.aub.edu.lb", "repositorio.unesp.br"} and bitstream:
        url = f"https://{parsed.hostname}/server/api/core/bitstreams/{bitstream.group(1)}/content"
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
                paper.open_pdf_url = url
                return await asyncio.to_thread(save_pdf, store, bytes(content), paper.title, paper)
    raise PDFError("开放全文重定向次数过多。")
