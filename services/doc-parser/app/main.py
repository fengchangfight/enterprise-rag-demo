"""
Slim document parser — drop-in replacement for Unstructured.io API.

Supports: PDF (pymupdf), DOCX (python-docx), PPTX (python-pptx),
          XLSX (openpyxl), text/* and markdown (UTF-8).
Image-based / scanned PDFs NOT supported (no OCR).

Exposes the same POST /general/v0/general multipart endpoint that
the normalizer worker already calls, returning Unstructured-compatible
JSON: [{"type": "NarrativeText", "text": "..."}, ...].
"""

from __future__ import annotations

import io
import logging
import os
import re
import uuid
from typing import List

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("doc-parser")

app = FastAPI(title="slim-doc-parser", version="1.0.0")

# ── PDF ──────────────────────────────────────────────────────────

def _parse_pdf(raw: bytes) -> List[dict]:
    import fitz  # pymupdf — lazy import so optional parsers don't block startup

    doc = fitz.open(stream=raw, filetype="pdf")
    elements = []
    for page in doc:
        text = page.get_text("text").strip()
        if text:
            elements.append({
                "type": "NarrativeText",
                "element_id": str(uuid.uuid4()),
                "text": text,
                "metadata": {"page_number": page.number + 1},
            })
    doc.close()
    return elements


# ── DOCX ─────────────────────────────────────────────────────────

def _parse_docx(raw: bytes) -> List[dict]:
    from docx import Document

    doc = Document(io.BytesIO(raw))
    elements = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            elements.append({
                "type": "NarrativeText",
                "element_id": str(uuid.uuid4()),
                "text": text,
            })
    # Tables
    for table in doc.tables:
        header_cells: list[str] | None = None
        for row_idx, row in enumerate(table.rows):
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if not cells:
                continue
            if row_idx == 0:
                header_cells = cells
                elem_type = "Table"
            else:
                elem_type = "TableRow"
            elements.append({
                "type": elem_type,
                "element_id": str(uuid.uuid4()),
                "text": " | ".join(cells),
                "metadata": {
                    "row_index": row_idx,
                    "headers": header_cells or cells,
                },
            })
    return elements


# ── PPTX ─────────────────────────────────────────────────────────

def _parse_pptx(raw: bytes) -> List[dict]:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(raw))
    elements = []
    for idx, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            if shape.has_text_frame:
                text = shape.text_frame.text.strip()
                if text:
                    elements.append({
                        "type": "NarrativeText",
                        "element_id": str(uuid.uuid4()),
                        "text": text,
                        "metadata": {"slide_number": idx},
                    })
    return elements


# ── XLSX ─────────────────────────────────────────────────────────

def _row_values(row) -> list[str]:
    """Extract non-empty string values from an openpyxl row."""
    values = []
    for v in row:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            values.append(s)
    return values


def _parse_xlsx(raw: bytes) -> List[dict]:
    from openpyxl import load_workbook

    wb = load_workbook(filename=io.BytesIO(raw), read_only=True, data_only=True)
    elements = []
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        header_values: list[str] | None = None
        for row_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
            values = _row_values(row)
            if not values:
                continue
            if row_idx == 1:
                # First non-empty row is treated as the header.
                header_values = values
                elements.append({
                    "type": "Table",
                    "element_id": str(uuid.uuid4()),
                    "text": " | ".join(values),
                    "metadata": {
                        "sheet_name": sheet_name,
                        "row_index": 0,
                        "headers": values,
                    },
                })
                continue
            # Data rows carry the header in metadata so chunkers can prepend it.
            elements.append({
                "type": "TableRow",
                "element_id": str(uuid.uuid4()),
                "text": " | ".join(values),
                "metadata": {
                    "sheet_name": sheet_name,
                    "row_index": row_idx,
                    "headers": header_values or values,
                },
            })
    wb.close()
    return elements


# ── Dispatch ─────────────────────────────────────────────────────

PARSER_MAP = {
    "application/pdf": _parse_pdf,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _parse_docx,
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": _parse_pptx,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _parse_xlsx,
}

# Aliases / legacy
PARSER_MAP["application/msword"] = _parse_docx  # .doc (very basic — python-docx may fail on old format)
PARSER_MAP["application/vnd.ms-powerpoint"] = _parse_pptx
PARSER_MAP["application/vnd.ms-excel"] = _parse_xlsx


@app.post("/general/v0/general")
async def partition(
    files: List[UploadFile] = File(...),
    output_format: str | None = Form(None),
):
    """Drop-in replacement for Unstructured.io /general/v0/general."""
    results = []
    for f in files:
        content_type = f.content_type or "application/octet-stream"
        raw = await f.read()
        if not raw:
            continue

        logger.info("Parsing %s (%s, %d bytes)", f.filename, content_type, len(raw))

        parser = PARSER_MAP.get(content_type)
        if parser is not None:
            try:
                elements = parser(raw)
                if elements:
                    results.extend(elements)
                    continue
            except Exception as e:
                logger.warning("Parser %s failed for %s: %s", parser.__name__, f.filename, e)

        # ── Text fallback ──
        if content_type.startswith("text/") or content_type == "application/octet-stream":
            try:
                text = raw.decode("utf-8").strip()
                if text:
                    results.append({
                        "type": "NarrativeText",
                        "element_id": str(uuid.uuid4()),
                        "text": text,
                    })
                    continue
            except UnicodeDecodeError:
                pass

        logger.info("No parser for %s (%s), returning empty", f.filename, content_type)

    return JSONResponse(results)


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
