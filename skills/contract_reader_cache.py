"""
Document text extractor and persistent SQLite cache for ContractReader.

Features:
  - Cache keyed by `(driveFileId, md5Checksum / modifiedTime)` so repeated CSR
    queries answer in ~2-5 seconds while automatically invalidating on edits.
  - Digital PDF extraction via `pypdf` with automatic scanned-PDF detection and
    one-time multimodal Gemini OCR transcription (cached after first read).
  - `.docx` extraction preserving paragraphs AND tables in exact document order
    (critical for Exhibit C pricing schedules).
  - `.xlsx` extraction via `openpyxl` (for Client Paperwork queries).
  - Best-effort legacy `.doc` text extraction and plain text / CSV support.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Callable, Optional

from docx import Document as DocxDocument
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.table import Table
from docx.text.paragraph import Paragraph
from google import genai
from google.genai import types
import openpyxl
from pypdf import PdfReader

from skills.contract_reader_drive import DriveDocumentMeta, GoogleDriveContractClient
from utils.cost_tracker import CostTracker, DEFAULT_GEMINI_MODEL

logger = logging.getLogger(__name__)

# Scanned PDF heuristic thresholds
MIN_PDF_TOTAL_CHARS = 80
MIN_PDF_AVG_CHARS_PER_PAGE = 40
# Gemini inline PDF cap (20 MB)
MAX_OCR_PDF_BYTES = 20 * 1024 * 1024
# Per-document extracted text cap to prevent runaway token bloat
MAX_EXTRACTED_CHARS_PER_DOC = 120_000


@dataclass
class ExtractedDocument:
    """Drive metadata paired with extracted (or cached) text content."""

    meta: DriveDocumentMeta
    text: str
    extraction_method: str  # "pypdf" | "gemini_ocr" | "python-docx" | "openpyxl" | "text" | "doc_fallback" | "error"
    from_cache: bool = False
    error: Optional[str] = None


def _default_cache_dir() -> Path:
    env_dir = (os.getenv("CONTRACT_READER_CACHE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(__file__).resolve().parent.parent / ".cache" / "contract_reader"


class DocumentExtractionCache:
    """
    Thread-safe SQLite + in-memory cache keyed by `(file_id, version_key)`.
    Automatically prunes superseded versions of the same `file_id` on write.
    """

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else _default_cache_dir()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.cache_dir / "doc_cache.sqlite3"
        self._lock = threading.Lock()
        self._memory: dict[tuple[str, str], tuple[str, str]] = {}
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            with closing(self._connect()) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS extracted_docs (
                        file_id TEXT NOT NULL,
                        version_key TEXT NOT NULL,
                        file_name TEXT NOT NULL,
                        extraction_method TEXT NOT NULL,
                        extracted_text TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (file_id, version_key)
                    )
                    """
                )
                conn.commit()

    def get(self, file_id: str, version_key: str) -> Optional[tuple[str, str]]:
        """Returns `(extracted_text, extraction_method)` if cached, else `None`."""
        key = (file_id, version_key)
        with self._lock:
            if key in self._memory:
                return self._memory[key]
            with closing(self._connect()) as conn:
                row = conn.execute(
                    """
                    SELECT extracted_text, extraction_method
                    FROM extracted_docs
                    WHERE file_id = ? AND version_key = ?
                    """,
                    (file_id, version_key),
                ).fetchone()
            if row is not None:
                result = (str(row[0]), str(row[1]))
                self._memory[key] = result
                return result
        return None

    def put(
        self,
        file_id: str,
        version_key: str,
        file_name: str,
        extracted_text: str,
        extraction_method: str,
    ) -> None:
        """Stores extracted text and removes stale older versions for `file_id`."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._memory[(file_id, version_key)] = (extracted_text, extraction_method)
            # Evict stale in-memory versions of this file_id
            stale_keys = [k for k in self._memory if k[0] == file_id and k[1] != version_key]
            for k in stale_keys:
                self._memory.pop(k, None)

            with closing(self._connect()) as conn:
                conn.execute(
                    "DELETE FROM extracted_docs WHERE file_id = ? AND version_key != ?",
                    (file_id, version_key),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO extracted_docs
                        (file_id, version_key, file_name, extraction_method, extracted_text, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (file_id, version_key, file_name, extraction_method, extracted_text, now_iso),
                )
                conn.commit()


def _create_genai_client() -> genai.Client:
    """Creates a Gemini client matching Burgess Buddy's Vertex AI / API key conventions."""
    use_vertex = os.getenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE").strip().upper() == "TRUE"
    try:
        return genai.Client(
            vertexai=use_vertex,
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
            location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"),
            http_options=types.HttpOptions(timeout=90000),
        )
    except TypeError:
        return genai.Client(
            vertexai=use_vertex,
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
            location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"),
        )


def ocr_pdf_with_gemini(
    pdf_bytes: bytes,
    file_name: str,
    cost_tracker: Optional[CostTracker] = None,
    model_name: Optional[str] = None,
) -> str:
    """
    Transcribes a scanned PDF using Gemini multimodal PDF input, preserving
    tables, fees, inspection types, effective dates, and signatures verbatim.
    """
    if len(pdf_bytes) > MAX_OCR_PDF_BYTES:
        raise ValueError(
            f"Scanned PDF '{file_name}' ({len(pdf_bytes)} bytes) exceeds "
            f"{MAX_OCR_PDF_BYTES} byte inline OCR limit."
        )

    active_model = (
        (model_name or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
        or DEFAULT_GEMINI_MODEL
    )
    client = _create_genai_client()
    prompt = (
        "Transcribe this scanned builder contract / change order / fee schedule PDF "
        "faithfully and completely.\n"
        "Rules:\n"
        "- Preserve ALL dollar amounts, inspection types, scopes of work, effective dates, "
        "signature dates, division/community names, and footnotes verbatim.\n"
        "- Format any pricing tables or Exhibit C fee schedules as clean Markdown tables.\n"
        "- Prefix each page with `[Page N]`.\n"
        "- Do NOT summarize or omit line items. Output only the transcribed text."
    )
    response = client.models.generate_content(
        model=active_model,
        contents=[
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            prompt,
        ],
        config=types.GenerateContentConfig(temperature=0.0),
    )
    if cost_tracker is not None:
        cost_tracker.record_usage(response, model_name=active_model)
    return (response.text or "").strip()


def extract_pdf_text(
    raw_bytes: bytes,
    file_name: str,
    ocr_fn: Optional[Callable[[bytes, str], str]] = None,
) -> tuple[str, str]:
    """
    Extracts text from a PDF via `pypdf`. If the PDF appears to be a scanned
    paper document (empty or very low text density), invokes `ocr_fn` (Gemini
    multimodal OCR by default).
    """
    reader = PdfReader(io.BytesIO(raw_bytes))
    page_count = len(reader.pages)
    page_chunks: list[str] = []
    non_ws_chars = 0

    for idx, page in enumerate(reader.pages, start=1):
        try:
            page_text = (page.extract_text() or "").strip()
        except Exception:
            page_text = ""
        non_ws_chars += len(re.sub(r"\s+", "", page_text))
        if page_text:
            page_chunks.append(f"[Page {idx}]\n{page_text}")

    avg_chars = (non_ws_chars / page_count) if page_count > 0 else 0.0
    is_scanned = page_count > 0 and (
        non_ws_chars < MIN_PDF_TOTAL_CHARS or avg_chars < MIN_PDF_AVG_CHARS_PER_PAGE
    )

    if is_scanned:
        logger.info(
            "Detected scanned/low-text PDF '%s' (%d pages, %d chars); running multimodal OCR.",
            file_name,
            page_count,
            non_ws_chars,
        )
        effective_ocr = ocr_fn or (lambda b, n: ocr_pdf_with_gemini(b, n))
        ocr_text = effective_ocr(raw_bytes, file_name)
        if ocr_text.strip():
            return ocr_text.strip()[:MAX_EXTRACTED_CHARS_PER_DOC], "gemini_ocr"

    combined = "\n\n".join(page_chunks).strip()
    return combined[:MAX_EXTRACTED_CHARS_PER_DOC], "pypdf"


def _format_docx_table(table: Table) -> str:
    rows_md: list[str] = []
    for r_idx, row in enumerate(table.rows):
        cells = [
            re.sub(r"\s+", " ", (cell.text or "").strip()).replace("|", "\\|")
            for cell in row.cells
        ]
        if not any(cells):
            continue
        rows_md.append("| " + " | ".join(cells) + " |")
        if r_idx == 0:
            rows_md.append("| " + " | ".join(["---"] * len(cells)) + " |")
    return "\n".join(rows_md)


def extract_docx_text(raw_bytes: bytes) -> str:
    """Extracts paragraphs and tables from a `.docx` file in exact document order."""
    doc = DocxDocument(io.BytesIO(raw_bytes))
    blocks: list[str] = []

    for child in doc.element.body.iterchildren():
        if isinstance(child, CT_P):
            para = Paragraph(child, doc)
            text = (para.text or "").strip()
            if text:
                blocks.append(text)
        elif isinstance(child, CT_Tbl):
            tbl = Table(child, doc)
            md_tbl = _format_docx_table(tbl)
            if md_tbl:
                blocks.append(md_tbl)

    return "\n\n".join(blocks).strip()[:MAX_EXTRACTED_CHARS_PER_DOC]


def extract_xlsx_text(raw_bytes: bytes, max_rows_per_sheet: int = 250) -> str:
    """Extracts sheets from an `.xlsx` workbook as Markdown tables."""
    wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
    sheet_blocks: list[str] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows_md: list[str] = []
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                if row_count >= max_rows_per_sheet:
                    rows_md.append(f"... (truncated after {max_rows_per_sheet} rows)")
                    break
                vals = [
                    re.sub(r"\s+", " ", str(v).strip()).replace("|", "\\|")
                    if v is not None
                    else ""
                    for v in row
                ]
                # Trim trailing empty cells
                while vals and not vals[-1]:
                    vals.pop()
                if not any(vals):
                    continue
                rows_md.append("| " + " | ".join(vals) + " |")
                if row_count == 0:
                    rows_md.append("| " + " | ".join(["---"] * len(vals)) + " |")
                row_count += 1
            if rows_md:
                sheet_blocks.append(f"[Sheet: {sheet_name}]\n" + "\n".join(rows_md))
    finally:
        wb.close()

    return "\n\n".join(sheet_blocks).strip()[:MAX_EXTRACTED_CHARS_PER_DOC]


def extract_legacy_doc_text(raw_bytes: bytes) -> str:
    """
    Best-effort readable text extraction for legacy binary `.doc` files
    (Word 97-2003) without requiring LibreOffice or antiword.
    """
    # Try UTF-16LE runs (common in Word binary streams) and ASCII runs
    utf16_text = raw_bytes.decode("utf-16le", errors="ignore")
    utf16_runs = re.findall(r"[A-Za-z0-9\$\.,;:\-\(\)/%&#'\" \t\r\n]{20,}", utf16_text)
    ascii_text = raw_bytes.decode("latin-1", errors="ignore")
    ascii_runs = re.findall(r"[A-Za-z0-9\$\.,;:\-\(\)/%&#'\" \t\r\n]{25,}", ascii_text)

    best_runs = utf16_runs if sum(len(r) for r in utf16_runs) >= sum(len(r) for r in ascii_runs) else ascii_runs
    cleaned = "\n".join(re.sub(r"[ \t]+", " ", r).strip() for r in best_runs if r.strip())
    return cleaned[:MAX_EXTRACTED_CHARS_PER_DOC]


def extract_document_bytes(
    raw_bytes: bytes,
    file_name: str,
    effective_mime_type: str,
    ocr_fn: Optional[Callable[[bytes, str], str]] = None,
) -> tuple[str, str]:
    """Dispatches raw document bytes to the appropriate parser."""
    mime = (effective_mime_type or "").lower()
    _, ext = os.path.splitext((file_name or "").lower())

    if mime == "application/pdf" or ext == ".pdf":
        return extract_pdf_text(raw_bytes, file_name, ocr_fn=ocr_fn)

    if (
        mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or ext == ".docx"
    ):
        return extract_docx_text(raw_bytes), "python-docx"

    if (
        mime in (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-excel.sheet.macroenabled.12",
        )
        or ext in (".xlsx", ".xlsm")
    ):
        return extract_xlsx_text(raw_bytes), "openpyxl"

    if mime == "application/msword" or ext == ".doc":
        return extract_legacy_doc_text(raw_bytes), "doc_fallback"

    return raw_bytes.decode("utf-8", errors="replace").strip()[:MAX_EXTRACTED_CHARS_PER_DOC], "text"


def hydrate_documents(
    documents: list[DriveDocumentMeta],
    drive_client: GoogleDriveContractClient,
    cache: DocumentExtractionCache,
    cost_tracker: Optional[CostTracker] = None,
    model_name: Optional[str] = None,
    max_workers: int = 6,
    ocr_fn: Optional[Callable[[bytes, str], str]] = None,
) -> list[ExtractedDocument]:
    """
    Resolves text for all `documents` in order:
      - Cache hits return immediately without touching Google Drive download API.
      - Cache misses are downloaded and extracted in parallel, then persisted to cache.
    """
    results: list[Optional[ExtractedDocument]] = [None] * len(documents)
    misses: list[tuple[int, DriveDocumentMeta]] = []

    for idx, doc in enumerate(documents):
        cached = cache.get(doc.file_id, doc.cache_version_key)
        if cached is not None:
            text_val, method_val = cached
            results[idx] = ExtractedDocument(
                meta=doc,
                text=text_val,
                extraction_method=method_val,
                from_cache=True,
            )
        else:
            misses.append((idx, doc))

    if not misses:
        return [r for r in results if r is not None]

    effective_ocr = ocr_fn or (
        lambda b, name: ocr_pdf_with_gemini(
            b, name, cost_tracker=cost_tracker, model_name=model_name
        )
    )

    def _fetch_and_extract(item: tuple[int, DriveDocumentMeta]) -> tuple[int, ExtractedDocument]:
        idx, doc = item
        try:
            raw_bytes, eff_mime = drive_client.download_file_bytes(doc)
            text_val, method_val = extract_document_bytes(
                raw_bytes=raw_bytes,
                file_name=doc.file_name,
                effective_mime_type=eff_mime,
                ocr_fn=effective_ocr,
            )
            if text_val:
                cache.put(
                    file_id=doc.file_id,
                    version_key=doc.cache_version_key,
                    file_name=doc.file_name,
                    extracted_text=text_val,
                    extraction_method=method_val,
                )
            return idx, ExtractedDocument(
                meta=doc,
                text=text_val,
                extraction_method=method_val,
                from_cache=False,
            )
        except Exception as exc:
            logger.warning("Failed to extract '%s' (%s): %s", doc.file_name, doc.file_id, exc)
            return idx, ExtractedDocument(
                meta=doc,
                text="",
                extraction_method="error",
                from_cache=False,
                error=str(exc),
            )

    worker_count = min(max_workers, len(misses))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        future_map = {pool.submit(_fetch_and_extract, m): m for m in misses}
        for future in as_completed(future_map):
            idx, extracted = future.result()
            results[idx] = extracted

    return [r for r in results if r is not None]
