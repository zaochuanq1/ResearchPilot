import hashlib
import re

import pymupdf

from .schema import Fragment, Paper, Source
from .storage import Store

MAX_PDF_BYTES = 30 * 1024 * 1024
MAX_PAGES = 250
SECTION = re.compile(r"^(?:\d+(?:\.\d+)*\.?\s+)?(abstract|introduction|materials(?: and methods)?|methods|methodology|results(?: and discussion)?|discussion|conclusions?|references|摘要|引言|材料与方法|实验方法|结果与讨论|结论|参考文献)$", re.I)


class PDFError(ValueError):
    pass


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
                    for start in range(0, len(value), 900):
                        part = value[max(0, start - 100):start + 900].strip()
                        fragments.append(Fragment(id=f"{paper_id}:{len(fragments) + 1}", paper_id=paper_id,
                                                  page=page_number, section=section, bbox=(x0, y0, x1, y1), text=part))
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
    pending = target.with_suffix(f".{digest[:12]}.tmp")
    pending.write_bytes(content)
    pending.replace(target)
    record.full_text = "indexed" if fragments else "needs_ocr"
    record.full_text_note = "" if fragments else "未检测到可提取文字，可能是扫描件。请提供已做 OCR 的 PDF。"
    store.set_index(record, fragments)
    return record
