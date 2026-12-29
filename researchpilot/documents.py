import hashlib
import re
import json
import asyncio
import math
import shutil
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from uuid import uuid4

import pymupdf

from .chunking import ChunkPolicy, text_windows
from .schema import Fragment, Paper, Source, now
from .storage import Store

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_PAGES = 250
SECTION = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?(abstract|introduction|materials(?: and methods)?|methods|methodology|results(?: and discussion)?|discussion|conclusions?|references|摘要|引言|材料与方法|实验方法|结果与讨论|结论|参考文献)$", re.I)


class PDFError(ValueError):
    pass


def usable_pdf_file(path) -> bool:
    try:
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_PDF_BYTES:
            return False
        with path.open('rb') as source:
            if b'%PDF-' not in source.read(1024):
                return False
        with pymupdf.open(path) as pdf:
            return pdf.is_pdf and not pdf.needs_pass and 1 <= pdf.page_count <= MAX_PAGES
    except (OSError, ValueError, RuntimeError, pymupdf.FileDataError):
        return False


def connection_test_image() -> bytes:
    with pymupdf.open() as document:
        page = document.new_page(width=96, height=96)
        page.draw_rect(page.rect, color=(0, 0, 1), fill=(0, 0, 1))
        return page.get_pixmap(alpha=False).tobytes("png")


def capture_figure(store: Store, paper_id: str, page_number: int, bbox) -> dict:
    if store.paper(paper_id) is None:
        raise PDFError("未找到论文。")
    path = store.files / f"{paper_id}.pdf"
    if not path.is_file():
        raise PDFError("请先取得论文 PDF。")
    content = path.read_bytes()
    document_id = hashlib.sha256(content).hexdigest()
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        if not 1 <= page_number <= pdf.page_count:
            raise PDFError("所选页码不存在。")
        page = pdf[page_number - 1]
        if bbox and not all(math.isfinite(value) for value in bbox):
            raise PDFError("图片区域坐标无效。")
        region = pymupdf.Rect(bbox) if bbox else page.rect
        if region.is_empty or not page.rect.contains(region):
            raise PDFError("图片区域必须完整位于所选页面内。")
        scale = min(2.0, 2048 / max(region.width, region.height))
        image = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=region, alpha=False).tobytes("png")
    image_id = hashlib.sha256(f"{paper_id}:{document_id}:{page_number}:{tuple(region)}".encode()).hexdigest()[:24]
    directory = store.directory / "figures"
    directory.mkdir(exist_ok=True)
    target = directory / f"{image_id}.png"
    pending = target.with_suffix(f".{uuid4().hex}.tmp")
    try:
        pending.write_bytes(image)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    return {"paper_id": paper_id, "document_id": document_id, "page": page_number,
            "image_id": image_id, "bbox": tuple(region), "source_kind": "page_region",
            "image_url": f"/api/papers/{paper_id}/figures/{image_id}"}


async def analyze_figure(store: Store, api_management, paper_id: str, page: int, bbox, connection_id: str) -> dict:
    config = api_management.connection(connection_id)
    if config['purpose'] != 'vision':
        raise PDFError('图表分析请选择 Vision 用途的模型配置。')
    gateway = api_management.gateway(connection_id)
    original = await asyncio.to_thread(capture_figure, store, paper_id, page, bbox)
    image_path = store.directory / "figures" / f'{original["image_id"]}.png'
    description = await gateway.describe_image(image_path.read_bytes(),
        "识别科研论文图片的图例、坐标轴、变量、单位及趋势。分别说明明确标注的数据、视觉估读和无法辨认的信息。视觉估读只作辅助解释，不得表述为论文原始数值。")
    evidence_id = f"vision:{uuid4().hex}"
    record = {**original, "evidence_id": evidence_id, "connection_id": connection_id,
              "model": config["model"], "provider": config["provider"], "created": now(),
              "analysis": description, "kind": "model_interpretation", "verified": False}
    with store.connect() as db:
        db.execute("INSERT INTO figure_analyses VALUES (?,?,?)", (evidence_id, paper_id, json.dumps(record, ensure_ascii=False)))
    return record


class ArticleHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "nav", "header", "footer"}:
            self.skip += 1
        if not self.skip and tag in {"p", "h1", "h2", "h3", "h4", "tr", "table"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "nav", "header", "footer"} and self.skip:
            self.skip -= 1
        if not self.skip and tag in {"td", "th"}:
            self.parts.append(" | ")
        if not self.skip and tag in {"p", "h1", "h2", "h3", "h4", "tr", "table"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def structured_blocks(content: bytes, format: str) -> list[tuple[str, str, str]]:
    if len(content) > MAX_PDF_BYTES:
        raise PDFError("结构化全文超过 30 MB。")
    blocks = []
    if format == "xml":
        if b"<!ENTITY" in content:
            raise PDFError("XML 包含不支持的实体定义。")
        try:
            root = ET.fromstring(content)
        except ET.ParseError as error:
            raise PDFError("XML 全文格式无效。") from error
        local = lambda node: node.tag.rsplit("}", 1)[-1].lower()
        body = next((node for node in root.iter() if local(node) in {"body", "sections"}), None)
        if body is None:
            raise PDFError("XML 仅有元数据或摘要，未取得正文。")
        for node in body.iter():
            kind = local(node)
            if kind not in {"p", "para", "title", "section-title", "table"}:
                continue
            text = " ".join("".join(node.itertext()).split())
            if text:
                blocks.append(("table" if kind == "table" else "text", node.attrib.get("id", f"xml-{len(blocks)+1}"), text))
    else:
        text = content.decode("utf8", errors="replace")
        if not re.search(r"<(?:article|main)\b", text, re.I):
            raise PDFError("HTML 未检测到论文正文容器，不能将落地页视为全文。")
        parser = ArticleHTML()
        parser.feed(text)
        paragraphs = [part.strip() for part in "".join(parser.parts).splitlines() if part.strip()]
        headings = sum(any(word in part.lower() for word in ["introduction", "method", "result", "discussion", "conclusion", "引言", "方法", "结果", "结论"]) for part in paragraphs if len(part) < 160)
        if headings < 2:
            raise PDFError("HTML 正文完整性检查未通过，可能仅有摘要或登录页面。")
        blocks = [("table" if " | " in text else "text", f"html-{index+1}", text) for index, text in enumerate(paragraphs)]
    if sum(len(text) for _, _, text in blocks) < 1000:
        raise PDFError("结构化内容不足以确认完整正文，不能作为已获取全文。")
    return blocks


def save_structured_fulltext(store: Store, content: bytes, paper: Paper, format: str) -> Paper:
    if format not in {"xml", "html"}:
        raise PDFError("不支持该全文格式。")
    structured_blocks(content, format)
    target = store.files / f"{paper.id}.{format}"
    pending = target.with_suffix(f".{uuid4().hex}.tmp")
    try:
        pending.write_bytes(content)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    paper.full_text_format, paper.full_text = format, "available"
    paper.full_text_note = f"{format.upper()} 正文已保存，等待选择解析。"
    store.put_paper(paper)
    return paper


def index_structured(store: Store, paper: Paper) -> Paper:
    blocks = structured_blocks((store.files / f"{paper.id}.{paper.full_text_format}").read_bytes(), paper.full_text_format)
    fragments = []
    section = "正文"
    for kind, locator, text in blocks:
        if len(text) < 160 and any(word in text.lower() for word in ["introduction", "method", "result", "discussion", "conclusion", "引言", "方法", "结果", "结论"]):
            section = text
        for start in range(0, len(text), 1400):
            fragments.append(Fragment(id=f"{paper.id}:{len(fragments)+1}", paper_id=paper.id, page=None,
                                      section=section, kind=kind, locator=locator, bbox=(0, 0, 0, 0), text=text[max(0,start-100):start+1400]))
    paper.full_text, paper.full_text_note = "indexed", ""
    store.set_index(paper, fragments)
    return paper


def save_pdf(store: Store, content: bytes, filename: str, paper: Paper | None = None) -> Paper:
    """Validate and retain a source file. Parsing requires a separate user decision."""
    if len(content) > MAX_PDF_BYTES or b"%PDF-" not in content[:1024]:
        raise PDFError("文件需为有效 PDF，且不超过 30 MB。")
    digest = hashlib.sha256(content).hexdigest()
    try:
        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            if pdf.needs_pass or not 1 <= pdf.page_count <= MAX_PAGES:
                raise PDFError("目前支持 1 至 250 页且无需密码的 PDF。")
            title = (pdf.metadata or {}).get("title", "").strip()
    except (pymupdf.FileDataError, RuntimeError) as error:
        raise PDFError("PDF 文件无效或不完整。") from error
    paper_id = paper.id if paper else digest[:24]
    existing = store.paper(paper_id)
    target = store.files / f"{paper_id}.pdf"
    if existing and usable_pdf_file(target):
        if existing.full_text_format == 'pdf' and existing.full_text not in {'available', 'indexed', 'needs_ocr'}:
            existing.full_text = 'available'
            existing.full_text_note = '已重新验证本地 PDF，等待选择解析。'
            store.put_paper(existing)
        return existing
    safe_name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    record = paper or Paper(id=paper_id, title=title or safe_name.removesuffix(".pdf"),
                            sources=[Source(provider="upload", external_id=digest)])
    pending = target.with_suffix(f".{uuid4().hex}.tmp")
    try:
        pending.write_bytes(content)
        if target.is_file():
            shutil.copyfile(target, target.with_name(f'{paper_id}.invalid-{uuid4().hex}.pdf'))
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    record.full_text_format = "pdf"
    record.full_text = "available"
    record.full_text_note = "PDF 已保存，等待选择解析。"
    store.put_paper(record)
    return record


def index_pdf(store: Store, content: bytes, filename: str, paper: Paper | None = None) -> Paper:
    if len(content) > MAX_PDF_BYTES or b"%PDF-" not in content[:1024]:
        raise PDFError("文件需为有效 PDF，且不超过 30 MB。")
    digest = hashlib.sha256(content).hexdigest()
    paper_id = paper.id if paper else digest[:24]
    existing = store.paper(paper_id)
    if existing and existing.full_text == "indexed" and (store.files / f"{paper_id}.pdf").exists():
        return existing
    fragments = []
    section = "正文"
    policy = ChunkPolicy.from_env()
    try:
        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            if pdf.needs_pass or not 1 <= pdf.page_count <= MAX_PAGES:
                raise PDFError("目前支持 1 至 250 页且无需密码的 PDF。")
            title = (pdf.metadata or {}).get("title", "").strip()
            safe_name = filename.replace("\\", "/").rsplit("/", 1)[-1]
            record = paper or Paper(id=paper_id, title=title or safe_name.removesuffix(".pdf"),
                                    sources=[Source(provider="upload", external_id=digest)])
            for page_number, page in enumerate(pdf, 1):
                for block in page.get_text("blocks", sort=True):
                    x0, y0, x1, y1, value, _, block_type = block
                    if block_type != 0:
                        continue
                    value = value.strip()
                    if not value:
                        continue
                    first_line = value.splitlines()[0].strip()
                    if SECTION.fullmatch(first_line):
                        section = first_line
                    for start, end in text_windows(value, policy):
                        part = value[start:end]
                        if not part.strip():
                            continue
                        fragments.append(Fragment(id=f"{paper_id}:{len(fragments) + 1}", paper_id=paper_id,
                                                  page=page_number, section=section, bbox=(x0, y0, x1, y1), text=part,
                                                  metadata={"chunk_size": policy.size, "chunk_overlap": policy.overlap,
                                                            "char_start": start, "char_end": end}))
                if page.get_drawings():
                    for table in page.find_tables().tables[:10]:
                        rows = table.extract()
                        if len(rows) < 2 or max(map(len, rows)) < 2:
                            continue
                        header = " | ".join(str(cell or "") for cell in rows[0])
                        for offset in range(1, len(rows), 8):
                            body = "\n".join(" | ".join(str(cell or "") for cell in row) for row in rows[offset:offset + 8])
                            fragments.append(Fragment(id=f"{paper_id}:{len(fragments) + 1}", paper_id=paper_id,
                                                      page=page_number, section=section, kind="table", bbox=tuple(table.bbox),
                                                      text=f"{header}\n{body}"[:2200]))
    except (pymupdf.FileDataError, RuntimeError) as error:
        raise PDFError("PDF 解析失败，请确认文件完整或重新导出。") from error
    target = store.files / f"{paper_id}.pdf"
    pending = target.with_suffix(f".{uuid4().hex}.tmp")
    try:
        pending.write_bytes(content)
        pending.replace(target)
    finally:
        pending.unlink(missing_ok=True)
    record.full_text_format = "pdf"
    record.full_text = "indexed" if fragments else "needs_ocr"
    record.full_text_note = "" if fragments else "未检测到可提取文字，可能是扫描件。请提供已做 OCR 的 PDF。"
    store.set_index(record, fragments)
    return record
