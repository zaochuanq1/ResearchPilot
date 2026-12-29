"""Additive PDF enrichment: original table cells and explicitly labelled Vision evidence."""
import asyncio
import hashlib
import re
from weakref import WeakKeyDictionary

import pymupdf

from .chunking import ChunkPolicy, text_windows
from .documents import PDFError, SECTION, analyze_figure, capture_figure
from .schema import Fragment, now
from .storage import Store

VERSION = "pymupdf-assets-v4"
CAPTION = re.compile(r"^\s*((?:图|表)\s*\d+(?:[.\-－]\d+)*|(?:Fig(?:ure)?\.?|Table)\s*\d+)(?=[\s:：.、])[\s:：.、]*", re.I)
_locks = WeakKeyDictionary()


def _near_caption(box, captions, kind):
    choices = []
    for rect, text, label in captions:
        if (label.startswith("表") or label.lower().startswith("table")) != (kind == "table"):
            continue
        overlap = min(box.x1, rect.x1) - max(box.x0, rect.x0)
        gap = min(abs(box.y1 - rect.y0), abs(box.y0 - rect.y1))
        if overlap > 0 and gap < 75:
            wrong_side = (rect.y0 < box.y1) if kind != 'table' else (rect.y1 > box.y0)
            choices.append((gap + (65 if wrong_side else 0), text, label))
    return min(choices, default=(0, "", ""))[1:]


def _group_panels(boxes, captions):
    """Join aligned subplots, while a figure caption between them is a boundary."""
    groups=list(boxes)
    changed=True
    while changed:
        changed=False
        for i,(left,kind) in enumerate(groups):
            for j in range(i+1,len(groups)):
                right,other_kind=groups[j]
                horizontal = abs(left.y0-right.y0)<12 and abs(left.y1-right.y1)<16 and max(left.x0,right.x0)-min(left.x1,right.x1)<20
                left_labels={label for rect,_,label in captions if 0<=rect.y0-left.y1<50 and min(left.x1,rect.x1)>max(left.x0,rect.x0)}
                right_labels={label for rect,_,label in captions if 0<=rect.y0-right.y1<50 and min(right.x1,rect.x1)>max(right.x0,rect.x0)}
                if left_labels and right_labels and left_labels.isdisjoint(right_labels):
                    horizontal=False
                top,bottom=sorted([left,right],key=lambda r:r.y0)
                vertical = abs(left.x0-right.x0)<12 and abs(left.x1-right.x1)<16 and 0<=bottom.y0-top.y1<25
                between = any(top.y1<=r.y0 and r.y1<=bottom.y0 for r,_,_ in captions)
                if horizontal or (vertical and not between):
                    groups[i]=(left | right,'composite_figure')
                    groups.pop(j); changed=True; break
            if changed: break
    return groups


def _context_fragments(paper_id, document_id, number, page, blocks, table_boxes, policy):
    """Merge contiguous same-column blocks and then split with bounded overlap.

    Bboxes cover only original blocks intersecting the window; they are block-level,
    not character-level coordinates. No context crosses a page, column or large gap.
    """
    columns = [[], [], []]
    for rect, text in blocks:
        if not text.strip() or any(rect.intersects(tb) for tb in table_boxes) or CAPTION.match(text):
            continue
        column = 2 if rect.width > page.rect.width * .62 else 0 if (rect.x0 + rect.x1) / 2 < page.rect.width / 2 else 1
        columns[column].append((rect, text))
    groups = []
    for column in columns:
        current = []
        section = "正文"
        for rect, text in sorted(column, key=lambda b: (round(b[0].y0, 1), b[0].x0)):
            heading = text.splitlines()[0].strip()
            is_heading = bool(SECTION.fullmatch(heading))
            if current and (rect.y0 - current[-1][0].y1 > 20 or is_heading):
                groups.append((section, current))
                current = []
            if is_heading:
                section = heading
            current.append((rect, text))
        if current:
            groups.append((section, current))
    result = []
    for ordinal, (section, group) in enumerate(groups, 1):
        text = "\n".join(t for _, t in group)
        spans = []
        offset = 0
        for rect, block_text in group:
            spans.append((offset, offset + len(block_text), rect))
            offset += len(block_text) + 1
        for start, end in text_windows(text, policy):
            part = text[start:end]
            matched = [rect for lo, hi, rect in spans if lo < end and hi > start]
            if not part.strip() or not matched:
                continue
            box = pymupdf.Rect(matched[0])
            for rect in matched[1:]:
                box |= rect
            result.append(Fragment(id=f'{paper_id}:context:{document_id[:12]}:{policy.signature}:{number}:{ordinal}:{start}',
                paper_id=paper_id, page=number, section=section, bbox=tuple(box), text=part,
                metadata={'document_id':document_id, 'context_window':True, 'chunk_policy':policy.signature,
                          'chunk_size':policy.size, 'chunk_overlap':policy.overlap,
                          'context_group':ordinal, 'char_start':start, 'char_end':end}))
    return result


def _refresh_contexts(store, paper_id, content, old, policy):
    """Refresh only text windows; original table/figure assets and evidence stay intact."""
    extra = []
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        for number, page in enumerate(pdf, 1):
            blocks = [(pymupdf.Rect(b[:4]), b[4].strip()) for b in page.get_text("blocks") if b[6] == 0]
            boxes = [pymupdf.Rect(t['bbox']) for t in old['tables']
                     if t['page'] == number and not t.get('parser')]
            extra.extend(_context_fragments(paper_id, old['document_id'], number, page, blocks, boxes, policy))
    active = {f.id for f in extra}
    obsolete = []
    for fragment, _, _ in store.fragments([paper_id]):
        if fragment.metadata.get('context_window') and fragment.id not in active and not fragment.metadata.get('superseded'):
            fragment.metadata['superseded'] = True
            obsolete.append(fragment)
    store.append_evidence(obsolete + extra)
    result = {**old, 'chunk_policy':policy.signature}
    store.save_enrichment(paper_id, result)
    return result


def extract_assets(store: Store, paper_id: str) -> dict:
    paper = store.paper(paper_id)
    if paper is None or paper.full_text_format != "pdf":
        raise PDFError("自动图表提取目前需要已保存的 PDF。")
    path = store.files / f"{paper_id}.pdf"
    content = path.read_bytes()
    document_id = hashlib.sha256(content).hexdigest()
    policy = ChunkPolicy.from_env()
    old = store.enrichment(paper_id)
    # v3 is the already-approved single-paper asset snapshot; do not force a
    # table/figure upgrade as a side effect of changing text-window parameters.
    if old and old.get("document_id") == document_id and old.get("parser_version") in {VERSION, "pymupdf-assets-v3"}:
        if old.get('chunk_policy') == policy.signature:
            return old
        return _refresh_contexts(store, paper_id, content, old, policy)
    result = {"paper_id": paper_id, "document_id": document_id, "parser_version": VERSION,
              "chunk_policy": policy.signature, "created": now(), "figures": [], "tables": [], "warnings": []}
    extra = []
    with pymupdf.open(stream=content, filetype="pdf") as pdf:
        for number, page in enumerate(pdf, 1):
            blocks = [(pymupdf.Rect(b[:4]), b[4].strip()) for b in page.get_text("blocks") if b[6] == 0]
            captions = [(r, t, m.group(1)) for r, t in blocks if (m := CAPTION.match(t))]
            if not blocks:
                result["warnings"].append(f"第 {number} 页无可提取文字，表格和图号可能缺失，需要 OCR。")
            try:
                tables = list(page.find_tables().tables)
            except (ValueError, RuntimeError):
                tables = []
                result["warnings"].append(f"第 {number} 页表格检测失败，原始页面已保留。")
            table_boxes = []
            for ordinal, table in enumerate(tables, 1):
                rows = table.extract()
                if len(rows) < 2 or max(map(len, rows), default=0) < 2:
                    continue
                box = pymupdf.Rect(table.bbox)
                table_boxes.append(box)
                caption, label = _near_caption(box, captions, "table")
                header = list(table.header.names or rows[0])
                cells = [[None if c is None else str(c) for c in row] for row in rows]
                # Unruled leftmost labels can sit outside find_tables' grid. Preserve the
                # text located on each row beside the grid, without guessing merged values.
                row_labels = []
                for row in table.rows:
                    rect = pymupdf.Rect(row.bbox)
                    strip = pymupdf.Rect(max(0,box.x0-110),rect.y0,box.x0-1,rect.y1)
                    words = [w for w in page.get_text('words',clip=strip) if strip.contains(pymupdf.Rect(w[:4]))
                             and not any(pymupdf.Rect(other.bbox).intersects(pymupdf.Rect(w[:4])) for other in tables if other is not table)]
                    row_labels.append(' '.join(w[4] for w in sorted(words,key=lambda w:(round(w[1]/5),w[0]))))
                if not any(row_labels):
                    row_labels=[]
                context = "\n".join(t for r, t in blocks if r.intersects(box + (-8, -45, 8, 45)) and not box.contains(r))
                table_id = f"{paper_id}:table:{document_id[:12]}:{VERSION}:{number}:{ordinal}"
                item = {"table_id": table_id, "page": number, "bbox": tuple(box), "label": label,
                        "caption": caption, "header": header, "rows": cells, "row_labels":row_labels, "context": context,
                        "merged_or_empty_cells": any(c is None or not c.strip() for row in cells for c in row)}
                result["tables"].append(item)
                # Never invent values for merged cells. Keep every cell, row order, unit and footnote.
                for offset in range(0, len(cells), 6):
                    text = "\n".join([caption, context, " | ".join(str(c or "") for c in header),
                                      *[(f'[表格左侧同行文字：{row_labels[offset+j]}] ' if row_labels else '') + " | ".join("[空/合并单元格]" if c is None else c for c in row) for j,row in enumerate(cells[offset:offset+6])]])
                    extra.append(Fragment(id=f"{table_id}:{offset}", paper_id=paper_id, page=number,
                        kind="table", section=label or "表格", bbox=tuple(box), text=text,
                        metadata={"table_id": table_id, "row_start": offset, "row_end": min(offset+6,len(cells)),
                                  "header": header, "cells": cells[offset:offset+6], "caption": caption,
                                  "row_labels":row_labels[offset:offset+6] if row_labels else [],
                                  "document_id": document_id, "empty_cells_preserved": True}))
            extra.extend(_context_fragments(paper_id, document_id, number, page, blocks, table_boxes, policy))
            boxes = []
            for image in page.get_image_info():
                box = pymupdf.Rect(image["bbox"]) & page.rect
                if box.width >= 45 and box.height >= 35 and box.get_area() < page.rect.get_area() * .85:
                    boxes.append((box, "embedded_image"))
            # Vector charts are not embedded images. Require a nearby figure caption to reject decorations/tables.
            for rect in page.cluster_drawings() if hasattr(page, "cluster_drawings") else []:
                box = pymupdf.Rect(rect) & page.rect
                caption, label = _near_caption(box, captions, "figure")
                if caption and box.width >= 60 and box.height >= 45 and box.get_area() < page.rect.get_area()*.75:
                    if not any((box & tb).get_area() / max(1,box.get_area()) > .35 for tb in table_boxes):
                        boxes.append((box, "vector_chart"))
            kept = []
            for box, source_kind in _group_panels(boxes,captions):
                if any((box & other).get_area()/max(1,min(box.get_area(),other.get_area())) > .75 for other in kept):
                    continue
                kept.append(box)
                caption, label = _near_caption(box, captions, "figure")
                if source_kind=='composite_figure' and caption:
                    caption_box=next((r for r,t,l in captions if t==caption and 0<=r.y0-box.y1<50),None)
                    if caption_box:
                        box=(box | caption_box) & page.rect
                original = capture_figure(store, paper_id, number, tuple(box))
                item = {**original, "source_kind": source_kind, "caption": caption, "label": label,
                        "status": "extracted", "analysis_id": None}
                result["figures"].append(item)
                if caption:
                    extra.append(Fragment(id=f'{paper_id}:caption:{original["image_id"]}',paper_id=paper_id,
                        page=number, bbox=tuple(box), kind="figure", section=label or "原文图注", text=caption,
                        metadata={"image_id": original["image_id"], "document_id": document_id, "image_url":original["image_url"]}))
                else:
                    result["warnings"].append(f"第 {number} 页图片未能可靠匹配图号，保留页码和坐标，不猜测图号。")
    active_images={f['image_id'] for f in result['figures']}
    active_evidence={f.id for f in extra}
    superseded=[]
    for fragment,_,_ in store.fragments([paper_id]):
        obsolete_figure = fragment.kind=='figure' and fragment.metadata.get('document_id')==document_id and fragment.metadata.get('image_id') not in active_images
        obsolete_source = (fragment.metadata.get('context_window') or fragment.metadata.get('table_id')) and fragment.id not in active_evidence
        if obsolete_figure or obsolete_source:
            fragment.metadata['superseded']=True
            superseded.append(fragment)
    store.append_evidence(superseded+extra)
    store.save_enrichment(paper_id, result)
    return result


async def enrich_pdf(store: Store, paper_id: str, api_management=None, connection_id: str | None = None,
                     analyze: bool = True, notify=None) -> dict:
    locks = _locks.setdefault(asyncio.get_running_loop(), {})
    lock = locks.setdefault((str(store.directory),paper_id),asyncio.Lock())
    async with lock:
        return await _enrich_pdf(store,paper_id,api_management,connection_id,analyze,notify)


async def _enrich_pdf(store: Store, paper_id: str, api_management=None, connection_id: str | None = None,
                     analyze: bool = True, notify=None) -> dict:
    result = await asyncio.to_thread(extract_assets, store, paper_id)
    if not analyze:
        return result
    if api_management and not connection_id:
        connection_id = next((c["id"] for c in reversed(api_management.connections()) if c["purpose"] == "vision" and c["enabled"]), None)
    with store.connect() as db:
        import json
        previous = [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM figure_analyses WHERE paper_id=?", (paper_id,))]
    for item in result["figures"]:
        prior = next((p for p in reversed(previous) if p["image_id"] == item["image_id"] and p["document_id"] == result["document_id"]), None)
        if prior is None:
            if not api_management or not connection_id:
                item.update(status="vision_unconfigured", error="未配置启用的 Vision 服务，原始图片已保留。")
                continue
            if notify:
                notify("figure_analysis", f'Vision 正在理解第 {item["page"]} 页 {item["label"] or "图片"}。')
            try:
                prior = await analyze_figure(store, api_management, paper_id, item["page"], item["bbox"], connection_id)
                previous.append(prior)
            except (ValueError, RuntimeError, KeyError) as error:
                item.update(status="error", error=str(error))
                store.save_enrichment(paper_id, result)
                continue
        item.update(status="analyzed", analysis_id=prior["evidence_id"], error="")
        store.append_evidence([Fragment(id=prior["evidence_id"], paper_id=paper_id, page=item["page"],
            bbox=item["bbox"], section=item["label"] or "图表解读", kind="figure", origin="model_interpretation",
            text="[模型图表解读，未经人工核实；估读不得当作原始实验数据]\n" + item["caption"] + "\n" + prior["analysis"],
            metadata={"image_id":item["image_id"],"image_url":item["image_url"],"document_id":result["document_id"],
                      "caption":item["caption"],"verified":False,"model":prior["model"],"analysis_id":prior["evidence_id"]})])
        store.save_enrichment(paper_id, result)
    store.save_enrichment(paper_id, result)
    return result
