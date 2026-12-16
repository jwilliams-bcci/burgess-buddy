"""
Unit tests for the ContractReader skill (Google Drive filtering, date sorting,
document extraction & SQLite caching, closed-book grounding, and JSON CLI).
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from docx import Document as DocxDocument
import openpyxl
from pypdf import PdfWriter

from skills.contract_reader import (
    ContractReaderRequest,
    NOT_FOUND_PHRASE,
    _GeminiCitedSource,
    _GeminiContractAnswer,
    run_contract_reader,
    verify_and_normalize_sources,
)
from skills.contract_reader_cache import (
    DocumentExtractionCache,
    extract_docx_text,
    extract_pdf_text,
    extract_xlsx_text,
    hydrate_documents,
)
from skills.contract_reader_drive import (
    DriveDocumentMeta,
    DriveFolderSpec,
    FOLDER_MIME_TYPE,
    FolderCategory,
    GoogleDriveContractClient,
    classify_subfolder,
    detect_query_intents,
    extract_drive_folder_id,
    parse_doc_date,
    resolve_drive_credentials_path,
)
from utils.cost_tracker import CostTracker


class _FakeDriveClient(GoogleDriveContractClient):
    """In-memory fake GoogleDriveContractClient for deterministic unit tests."""

    def __init__(
        self,
        folder_tree: dict[str, list[dict]],
        file_bytes: dict[str, tuple[bytes, str]],
    ) -> None:
        self._folder_tree = folder_tree
        self._file_bytes = file_bytes
        self.download_calls: list[str] = []

    def close(self) -> None:
        return None

    def list_children(self, folder_id: str) -> list[dict]:
        return list(self._folder_tree.get(folder_id, []))

    def download_file_bytes(self, doc: DriveDocumentMeta) -> tuple[bytes, str]:
        self.download_calls.append(doc.file_id)
        return self._file_bytes[doc.file_id]


def _make_blank_pdf_bytes() -> bytes:
    """Creates a valid 1-page PDF with no text layer (simulating a scanned PDF)."""
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_docx_bytes() -> bytes:
    """Creates an in-memory .docx with paragraphs and an Exhibit C fee table."""
    doc = DocxDocument()
    doc.add_paragraph("Exhibit C - Tampa Division Fee Schedule")
    table = doc.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Inspection Type"
    table.rows[0].cells[1].text = "Fee"
    table.rows[1].cells[0].text = "Frame"
    table.rows[1].cells[1].text = "$165.00"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_xlsx_bytes() -> bytes:
    """Creates an in-memory .xlsx contact sheet."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Contacts"
    ws.append(["Role", "Name", "Email"])
    ws.append(["AP Contact", "Jane Doe", "ap@builder.com"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


class TestContractReaderDriveRules(unittest.TestCase):
    def test_credentials_path_priority_and_fallback(self) -> None:
        with patch.dict(
            os.environ,
            {
                "GOOGLE_DRIVE_CREDENTIALS_PATH": "/path/drive-sa.json",
                "GOOGLE_APPLICATION_CREDENTIALS": "/path/default-sa.json",
            },
            clear=False,
        ):
            self.assertEqual(resolve_drive_credentials_path(), "/path/drive-sa.json")

        with patch.dict(
            os.environ,
            {
                "GOOGLE_DRIVE_CREDENTIALS_PATH": "",
                "GOOGLE_APPLICATION_CREDENTIALS": "/path/default-sa.json",
            },
            clear=False,
        ):
            self.assertEqual(resolve_drive_credentials_path(), "/path/default-sa.json")

    def test_extract_drive_folder_id(self) -> None:
        self.assertEqual(
            extract_drive_folder_id("1AbCdEfGhIjKlMnOpQrStUv", ""),
            "1AbCdEfGhIjKlMnOpQrStUv",
        )
        self.assertEqual(
            extract_drive_folder_id(
                None,
                "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUv?usp=sharing",
            ),
            "1AbCdEfGhIjKlMnOpQrStUv",
        )

    def test_subfolder_classification(self) -> None:
        self.assertEqual(
            classify_subfolder("*** SOW & Fees Summary ***"),
            FolderCategory.SOW_FEES_SUMMARY,
        )
        self.assertEqual(classify_subfolder("ARCHIVE"), FolderCategory.ARCHIVE)
        self.assertEqual(classify_subfolder("archive"), FolderCategory.ARCHIVE)
        self.assertEqual(
            classify_subfolder("Client Paperwork and Information"),
            FolderCategory.CLIENT_PAPERWORK,
        )
        self.assertEqual(
            classify_subfolder("2024 Executed Addenda"),
            FolderCategory.ACTIVE_SUBFOLDER,
        )

    def test_query_intent_detection(self) -> None:
        fee_intents = detect_query_intents("What should we be charging for a Frame inspection?")
        self.assertFalse(fee_intents.include_archive)
        self.assertFalse(fee_intents.include_client_paperwork)
        self.assertTrue(fee_intents.prioritize_sow_summary)

        archive_intents = detect_query_intents("What was the archived 2021 pricing for Frame?")
        self.assertTrue(archive_intents.include_archive)
        self.assertFalse(archive_intents.include_client_paperwork)

        w9_intents = detect_query_intents("Do we have their W9 and AP contact sheet?")
        self.assertFalse(w9_intents.include_archive)
        self.assertTrue(w9_intents.include_client_paperwork)

    def test_parse_doc_date(self) -> None:
        d, src = parse_doc_date(
            "BCCI - Builder Change Order - Price Increase - 03.30.23 Fully Executed.pdf",
            "2025-01-10T12:00:00Z",
        )
        self.assertEqual(d, "2023-03-30")
        self.assertEqual(src, "filename")

        d2, src2 = parse_doc_date("Master Agreement - Fully Executed.pdf", "2022-07-15T09:00:00Z")
        self.assertEqual(d2, "2022-07-15")
        self.assertEqual(src2, "modifiedTime")

    def test_crawl_filters_archive_and_paperwork_by_default_and_sorts_chronologically(self) -> None:
        tree = {
            "root_div": [
                {"id": "sub_sow", "name": "*** SOW & Fees Summary ***", "mimeType": FOLDER_MIME_TYPE},
                {"id": "sub_arch", "name": "ARCHIVE", "mimeType": FOLDER_MIME_TYPE},
                {"id": "sub_cp", "name": "Client Paperwork and Information", "mimeType": FOLDER_MIME_TYPE},
                {
                    "id": "f_co_2024",
                    "name": "BCCI - Change Order - 06.15.24 Fully Executed.pdf",
                    "mimeType": "application/pdf",
                    "modifiedTime": "2024-06-16T00:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/f_co_2024/view",
                },
                {
                    "id": "f_base_2021",
                    "name": "BCCI - Base Agreement - 02.10.21 Fully Executed.pdf",
                    "mimeType": "application/pdf",
                    "modifiedTime": "2021-02-11T00:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/f_base_2021/view",
                },
            ],
            "sub_sow": [
                {
                    "id": "f_sow",
                    "name": "Tampa SOW and Fees Summary 07.01.24.docx",
                    "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "modifiedTime": "2024-07-02T00:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/f_sow/view",
                }
            ],
            "sub_arch": [
                {
                    "id": "f_old",
                    "name": "Old Contract 01.01.19.pdf",
                    "mimeType": "application/pdf",
                    "modifiedTime": "2019-01-02T00:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/f_old/view",
                }
            ],
            "sub_cp": [
                {
                    "id": "f_w9",
                    "name": "Builder W9.pdf",
                    "mimeType": "application/pdf",
                    "modifiedTime": "2024-01-02T00:00:00Z",
                    "webViewLink": "https://drive.google.com/file/d/f_w9/view",
                }
            ],
        }
        client = _FakeDriveClient(tree, {})
        specs = [DriveFolderSpec(drive_folder_id="root_div", scope_type="Division", folder_label="Tampa")]

        # Default fee question: SOW first, then root chronological (2021 -> 2024); ARCHIVE & Client Paperwork excluded
        intents = detect_query_intents("What is the Frame inspection fee?")
        crawl = client.crawl_folders(specs, intents=intents)
        self.assertEqual([d.file_id for d in crawl.documents], ["f_sow", "f_base_2021", "f_co_2024"])
        self.assertEqual(crawl.excluded_archive_count, 1)
        self.assertEqual(crawl.excluded_paperwork_count, 1)

        # Explicit W9 question: includes Client Paperwork, still excludes ARCHIVE
        w9_crawl = client.crawl_folders(specs, intents=detect_query_intents("Where is their W9?"))
        self.assertIn("f_w9", [d.file_id for d in w9_crawl.documents])
        self.assertNotIn("f_old", [d.file_id for d in w9_crawl.documents])


class TestDocumentExtractionAndCache(unittest.TestCase):
    def test_docx_and_xlsx_extraction(self) -> None:
        docx_text = extract_docx_text(_make_docx_bytes())
        self.assertIn("Exhibit C - Tampa Division Fee Schedule", docx_text)
        self.assertIn("| Frame | $165.00 |", docx_text)

        xlsx_text = extract_xlsx_text(_make_xlsx_bytes())
        self.assertIn("[Sheet: Contacts]", xlsx_text)
        self.assertIn("ap@builder.com", xlsx_text)

    def test_scanned_pdf_triggers_ocr_and_caches_by_version(self) -> None:
        blank_pdf = _make_blank_pdf_bytes()
        ocr_calls = 0

        def fake_ocr(pdf_bytes: bytes, file_name: str) -> str:
            nonlocal ocr_calls
            ocr_calls += 1
            return "[Page 1]\nFrame Inspection Fee: $175.00 effective 03/30/2023"

        text, method = extract_pdf_text(blank_pdf, "scanned.pdf", ocr_fn=fake_ocr)
        self.assertEqual(method, "gemini_ocr")
        self.assertIn("$175.00", text)
        self.assertEqual(ocr_calls, 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DocumentExtractionCache(cache_dir=Path(tmpdir))
            meta_v1 = DriveDocumentMeta(
                file_id="file_scan_1",
                file_name="Scanned Change Order 03.30.23.pdf",
                mime_type="application/pdf",
                web_view_link="https://drive.google.com/file/d/file_scan_1/view",
                modified_time="2023-03-31T00:00:00Z",
                md5_checksum="aaa111",
                size_bytes=len(blank_pdf),
                scope_type="Division",
                folder_label="Tampa",
                root_folder_id="root_div",
                category=FolderCategory.ROOT_ACTIVE,
                relative_path="",
                doc_date="2023-03-30",
                doc_date_source="filename",
            )
            fake_drive = _FakeDriveClient({}, {"file_scan_1": (blank_pdf, "application/pdf")})

            # First hydration: cache miss -> downloads & OCRs
            res1 = hydrate_documents([meta_v1], fake_drive, cache, ocr_fn=fake_ocr)
            self.assertFalse(res1[0].from_cache)
            self.assertEqual(len(fake_drive.download_calls), 1)
            self.assertEqual(ocr_calls, 2)

            # Second hydration (same md5): cache hit -> no download, no OCR
            res2 = hydrate_documents([meta_v1], fake_drive, cache, ocr_fn=fake_ocr)
            self.assertTrue(res2[0].from_cache)
            self.assertEqual(len(fake_drive.download_calls), 1)
            self.assertEqual(ocr_calls, 2)

            # Updated file (new md5): cache miss -> refreshes automatically
            meta_v2 = DriveDocumentMeta(**{**meta_v1.__dict__, "md5_checksum": "bbb222"})
            res3 = hydrate_documents([meta_v2], fake_drive, cache, ocr_fn=fake_ocr)
            self.assertFalse(res3[0].from_cache)
            self.assertEqual(len(fake_drive.download_calls), 2)
            self.assertEqual(ocr_calls, 3)


class TestContractReaderEndToEndAndCLI(unittest.TestCase):
    def test_empty_folders_returns_closed_book_not_found(self) -> None:
        req = ContractReaderRequest.model_validate(
            {
                "sessionId": "sess-1",
                "userId": 42,
                "message": "What is the Frame fee?",
                "history": [],
                "skill": "ContractReader",
                "context": {"builderId": 412, "folders": []},
            }
        )
        resp = run_contract_reader(req)
        self.assertIn(NOT_FOUND_PHRASE, resp.reply)
        self.assertEqual(resp.sources, [])
        self.assertEqual(resp.session_id, "sess-1")

    def test_source_verification_drops_hallucinations_and_normalizes_drive_metadata(self) -> None:
        doc_map = {
            "DOC-1": DriveDocumentMeta(
                file_id="fid_1",
                file_name="BCCI - Change Order - 03.30.23 Fully Executed.pdf",
                mime_type="application/pdf",
                web_view_link="https://drive.google.com/file/d/fid_1/view",
                modified_time="2023-03-31T00:00:00Z",
                md5_checksum="abc",
                size_bytes=1024,
                scope_type="Division",
                folder_label="Tampa",
                root_folder_id="root_1",
                category=FolderCategory.ROOT_ACTIVE,
                relative_path="",
                doc_date="2023-03-30",
                doc_date_source="filename",
            )
        }
        verified = verify_and_normalize_sources(
            [
                _GeminiCitedSource(
                    doc_id="DOC-1",
                    file_name="BCCI - Change Order - 03.30.23 Fully Executed.pdf",
                    excerpt="Frame inspection fee increased to $175.00.",
                ),
                _GeminiCitedSource(
                    doc_id="DOC-99",
                    file_name="Hallucinated.pdf",
                    excerpt="Fake quote",
                ),
            ],
            doc_map,
        )
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0].web_view_link, "https://drive.google.com/file/d/fid_1/view")
        self.assertEqual(verified[0].doc_date, "2023-03-30")
        self.assertEqual(verified[0].scope_type, "Division")

    def test_end_to_end_multi_folder_and_token_telemetry(self) -> None:
        docx_bytes = _make_docx_bytes()
        tree = {
            "folder_div": [
                {
                    "id": "f_div_co",
                    "name": "BCCI - Change Order - 03.30.23 Fully Executed.docx",
                    "mimeType": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    "modifiedTime": "2023-03-31T00:00:00Z",
                    "md5Checksum": "div1",
                    "webViewLink": "https://drive.google.com/file/d/f_div_co/view",
                }
            ],
            "folder_nat": [
                {
                    "id": "f_nat_base",
                    "name": "DR Horton National Master Agreement 01.15.20.txt",
                    "mimeType": "text/plain",
                    "modifiedTime": "2020-01-16T00:00:00Z",
                    "md5Checksum": "nat1",
                    "webViewLink": "https://drive.google.com/file/d/f_nat_base/view",
                }
            ],
        }
        files = {
            "f_div_co": (
                docx_bytes,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ),
            "f_nat_base": (
                b"National Standard Frame Inspection Fee: $140.00. Reinspect Fee: $75.00.",
                "text/plain",
            ),
        }
        fake_drive = _FakeDriveClient(tree, files)
        captured_prompts: list[str] = []

        def fake_llm(prompt: str, model_name: str, cost_tracker: CostTracker) -> _GeminiContractAnswer:
            captured_prompts.append(prompt)
            cost_tracker.record_usage(
                {
                    "usage_metadata": {
                        "prompt_token_count": 2000,
                        "candidates_token_count": 150,
                    }
                },
                model_name=model_name,
            )
            return _GeminiContractAnswer(
                found=True,
                reply=(
                    "For Tampa Division, charge **$165.00** for a Frame inspection "
                    "(Division override of the National $140.00 rate per "
                    "BCCI - Change Order - 03.30.23 Fully Executed.docx, 2023-03-30, Division)."
                ),
                sources=[
                    _GeminiCitedSource(
                        doc_id="DOC-1",
                        file_name="BCCI - Change Order - 03.30.23 Fully Executed.docx",
                        excerpt="| Frame | $165.00 |",
                    )
                ],
            )

        req = ContractReaderRequest.model_validate(
            {
                "sessionId": "sess-42",
                "userId": 42,
                "message": "What should we be charging for a Frame inspection?",
                "history": [],
                "skill": "ContractReader",
                "context": {
                    "builderId": 412,
                    "builderName": "DR Horton - Florida",
                    "divisionName": "Tampa",
                    "communityName": "Oak Ridge",
                    "inspectionTypeName": "Frame",
                    "inspectionId": None,
                    "folders": [
                        {
                            "builderContractFolderId": 1,
                            "scopeType": "Division",
                            "folderLabel": "Tampa Division",
                            "driveFolderUrl": "https://drive.google.com/drive/folders/folder_div",
                            "driveFolderId": "folder_div",
                        },
                        {
                            "builderContractFolderId": 2,
                            "scopeType": "National",
                            "folderLabel": "DR Horton National",
                            "driveFolderUrl": "https://drive.google.com/drive/folders/folder_nat",
                            "driveFolderId": "folder_nat",
                        },
                    ],
                },
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            cache = DocumentExtractionCache(cache_dir=Path(tmpdir))
            resp = run_contract_reader(req, drive_client=fake_drive, cache=cache, llm_fn=fake_llm)

        self.assertEqual(resp.session_id, "sess-42")
        self.assertIn("$165.00", resp.reply)
        self.assertEqual(len(resp.sources), 1)
        self.assertEqual(resp.sources[0].scope_type, "Division")
        self.assertEqual(resp.sources[0].doc_date, "2023-03-30")
        self.assertEqual(resp.input_tokens, 2000)
        self.assertEqual(resp.output_tokens, 150)
        self.assertGreater(resp.estimated_cost, 0.0)
        # Verify both Division and National docs made it into the prompt
        self.assertIn("scopeType: Division", captured_prompts[0])
        self.assertIn("scopeType: National", captured_prompts[0])

    def test_cli_stdin_to_stdout_pure_json(self) -> None:
        payload = {
            "sessionId": "cli-test-1",
            "userId": 42,
            "message": "What is the Frame fee?",
            "history": [],
            "skill": "ContractReader",
            "context": {
                "builderId": 412,
                "builderName": "DR Horton - Florida",
                "folders": [],
            },
        }
        proc = subprocess.run(
            [sys.executable, "-m", "skills.contract_reader"],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            cwd=str(Path(__file__).resolve().parent),
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"stderr={proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertEqual(out["sessionId"], "cli-test-1")
        self.assertIn(NOT_FOUND_PHRASE, out["reply"])
        self.assertEqual(out["sources"], [])
        self.assertEqual(out["inputTokens"], 0)
        self.assertEqual(out["outputTokens"], 0)
        self.assertEqual(out["estimatedCost"], 0.0)


if __name__ == "__main__":
    unittest.main()
