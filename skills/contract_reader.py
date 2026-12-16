"""
ContractReader Skill & JSON CLI Entrypoint for Burgess Buddy.

Allows CSRs to ask Burgess Buddy closed-book questions about a builder's
contracts stored in Google Drive directly from the portal's inspection screens.

CLI Usage (invoked by C# BurgessApi):
    python -m skills.contract_reader < request.json
    # or:
    python skills/contract_reader.py < request.json

Reads request JSON from stdin and writes response JSON (`sessionId`, `reply`,
`sources`, `inputTokens`, `outputTokens`, `estimatedCost`) to stdout.
All logs are written strictly to stderr so stdout remains pure JSON.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, Optional

# Ensure repo root is on sys.path when invoked as `python skills/contract_reader.py`
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, ConfigDict, Field

from skills.contract_reader_cache import (
    DocumentExtractionCache,
    ExtractedDocument,
    hydrate_documents,
)
from skills.contract_reader_drive import (
    DriveDocumentMeta,
    DriveFolderSpec,
    FolderCategory,
    GoogleDriveContractClient,
    QueryIntents,
    detect_query_intents,
    extract_drive_folder_id,
)
from utils.cost_tracker import CostTracker, DEFAULT_GEMINI_MODEL

load_dotenv(override=True)

logger = logging.getLogger(__name__)

NOT_FOUND_PHRASE = "Not found in the linked contract folder(s)"
MAX_TOTAL_PROMPT_CHARS = 600_000
GEMINI_MAX_ATTEMPTS = 3
GEMINI_INITIAL_BACKOFF_SECONDS = 1.5


# ---------------------------------------------------------------------------
# Request / Response Pydantic Schemas
# ---------------------------------------------------------------------------


class ContractFolderInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    builder_contract_folder_id: Optional[int] = Field(
        default=None, alias="builderContractFolderId"
    )
    scope_type: str = Field(default="Division", alias="scopeType")
    folder_label: str = Field(default="", alias="folderLabel")
    drive_folder_url: str = Field(default="", alias="driveFolderUrl")
    drive_folder_id: Optional[str] = Field(default=None, alias="driveFolderId")


class ContractContextInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    builder_id: Optional[int] = Field(default=None, alias="builderId")
    builder_name: Optional[str] = Field(default=None, alias="builderName")
    division_name: Optional[str] = Field(default=None, alias="divisionName")
    community_name: Optional[str] = Field(default=None, alias="communityName")
    inspection_type_name: Optional[str] = Field(default=None, alias="inspectionTypeName")
    inspection_id: Optional[int] = Field(default=None, alias="inspectionId")
    folders: list[ContractFolderInput] = Field(default_factory=list)


class ChatHistoryTurn(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    role: str = "user"
    content: str = ""


class ContractReaderRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    session_id: Optional[str] = Field(default=None, alias="sessionId")
    user_id: Optional[int] = Field(default=None, alias="userId")
    message: str
    history: list[ChatHistoryTurn] = Field(default_factory=list)
    skill: Optional[str] = "ContractReader"
    context: ContractContextInput = Field(default_factory=ContractContextInput)
    model_name: Optional[str] = Field(default=None, alias="modelName")


class ContractSource(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    file_name: str = Field(alias="fileName")
    web_view_link: str = Field(alias="webViewLink")
    doc_date: Optional[str] = Field(default=None, alias="docDate")
    scope_type: str = Field(alias="scopeType")
    excerpt: str


class ContractReaderResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    session_id: Optional[str] = Field(default=None, alias="sessionId")
    reply: str
    sources: list[ContractSource] = Field(default_factory=list)
    input_tokens: int = Field(default=0, alias="inputTokens")
    output_tokens: int = Field(default=0, alias="outputTokens")
    estimated_cost: float = Field(default=0.0, alias="estimatedCost")


# Internal structured output schema requested from Gemini
class _GeminiCitedSource(BaseModel):
    doc_id: str = Field(
        description="The exact DOC-N identifier from the provided document header (e.g. 'DOC-1')."
    )
    file_name: str = Field(description="Exact fileName of the cited document.")
    excerpt: str = Field(
        description="Short verbatim quote (1-3 sentences or table row) from the document supporting the claim."
    )


class _GeminiContractAnswer(BaseModel):
    found: bool = Field(
        description="True if the linked contract documents contain the answer; False if not found."
    )
    reply: str = Field(
        description=(
            "Clear, concise answer for the CSR grounded strictly in the provided documents. "
            "Cite exact fileName, docDate, and scopeType for every factual claim. "
            "If not found, explicitly state 'Not found in the linked contract folder(s)'."
        )
    )
    sources: list[_GeminiCitedSource] = Field(
        default_factory=list,
        description="List of documents and short verbatim excerpts supporting the reply.",
    )


# ---------------------------------------------------------------------------
# Prompt Construction & Source Verification
# ---------------------------------------------------------------------------

SYSTEM_INSTRUCTION = """\
You are Burgess Buddy's ContractReader assistant for Burgess Construction Consultants CSRs.
You answer questions about a builder's contracts, fees, inspection types, scopes of work,
addenda, and change orders strictly from the Google Drive documents provided below.

CRITICAL RULES (MUST FOLLOW WITHOUT EXCEPTION):
1. STRICT CLOSED-BOOK GROUNDING:
   - Use ONLY facts explicitly stated in the provided documents.
   - NEVER guess, extrapolate, or use outside knowledge.
   - Every factual claim in `reply` MUST cite the exact document (`fileName`, `docDate`, `scopeType`).
   - If the provided documents do not contain the answer, set `found` to `false` and explicitly
     include the exact phrase: "Not found in the linked contract folder(s)".

2. PRIORITIZATION OF SOW & FEES SUMMARY:
   - Documents tagged `category=sow_fees_summary` come from the `*** SOW & Fees Summary ***`
     folder. Prioritize them first for fee and inspection-type questions, while cross-checking
     against active root-level Change Orders / Addenda if a newer executed Change Order updates
     a fee.

3. PARTIAL CHANGE-ORDER SUPERSESSION RULE (CRITICAL):
   - All root-level documents (`category=root_active`) are ACTIVE.
   - Documents are listed in chronological order (oldest to newest) using filename dates
     (`MM.DD.YY`) and Drive `modifiedTime`. Also check effective/signature dates INSIDE the text.
   - Fully replaced change orders are moved to ARCHIVE; a change order remains in the root
     folder if ANY item in it is still valid.
   - Therefore, when two active documents conflict on the SAME fee, inspection type, or rule,
     the NEWER Change Order or Addendum supersedes the older document FOR THAT SPECIFIC ITEM ONLY.
   - Untouched items in older active root documents REMAIN VALID.
   - When supersession applies, explicitly tell the CSR which newer document supersedes which
     older document for that item, and confirm if other items from the older contract still apply.

4. MULTI-FOLDER PRECEDENCE (Division vs. Regional vs. National):
   - Clearly note which folder (`scopeType` and `folderLabel`) each rule or fee came from.
   - If a local `Division` document overrides or modifies a `Regional` or `National` contract,
     explicitly flag the Division override for the CSR.

5. RESPONSE STYLE & CITATIONS:
   - Be concise, direct, and actionable for a CSR looking at an inspection screen.
   - Put the direct answer (e.g. exact fee, effective date, inspection type conditions) first.
   - In `sources`, return ONLY documents you actually relied on, using their exact `doc_id`
     (`DOC-1`, `DOC-2`, ...) and a short verbatim `excerpt` from that document.
"""


def _build_document_context_block(
    extracted_docs: list[ExtractedDocument],
    max_total_chars: int = MAX_TOTAL_PROMPT_CHARS,
) -> tuple[str, dict[str, DriveDocumentMeta]]:
    """
    Formats extracted documents into labeled `DOC-N` sections and returns
    `(prompt_block, doc_id_to_meta)`.
    """
    doc_map: dict[str, DriveDocumentMeta] = {}
    blocks: list[str] = []
    remaining_chars = max_total_chars

    readable_docs = [d for d in extracted_docs if d.text.strip()]
    for idx, item in enumerate(readable_docs, start=1):
        doc_id = f"DOC-{idx}"
        meta = item.meta
        doc_map[doc_id] = meta

        header = (
            f"=== {doc_id} ===\n"
            f"fileName: {meta.file_name}\n"
            f"docDate: {meta.doc_date or 'Unknown'} (source: {meta.doc_date_source})\n"
            f"scopeType: {meta.scope_type}\n"
            f"folderLabel: {meta.folder_label or 'N/A'}\n"
            f"category: {meta.category.value}\n"
            f"relativePath: {meta.relative_path or '(root)'}\n"
            f"modifiedTime: {meta.modified_time}\n"
            f"webViewLink: {meta.web_view_link}\n"
            f"--- CONTENT START ---\n"
        )
        footer = "\n--- CONTENT END ---\n"

        if remaining_chars <= 500:
            logger.warning(
                "Context char budget reached (%d chars); omitting %s (%s).",
                max_total_chars,
                doc_id,
                meta.file_name,
            )
            break

        body = item.text.strip()
        if len(body) > remaining_chars:
            body = body[:remaining_chars] + "\n...[TRUNCATED DUE TO LENGTH]..."

        blocks.append(header + body + footer)
        remaining_chars -= len(body)

    return "\n".join(blocks), doc_map


def _build_user_prompt(
    request: ContractReaderRequest,
    docs_block: str,
    intents: QueryIntents,
    excluded_archive_count: int,
    excluded_paperwork_count: int,
) -> str:
    ctx = request.context
    ctx_lines = [
        f"- Builder: {ctx.builder_name or 'N/A'} (ID: {ctx.builder_id})",
        f"- Division: {ctx.division_name or 'N/A'}",
        f"- Community: {ctx.community_name or 'N/A'}",
        f"- Inspection Type: {ctx.inspection_type_name or 'N/A'}",
        f"- Inspection ID: {ctx.inspection_id if ctx.inspection_id is not None else 'N/A'}",
        f"- Linked Folders ({len(ctx.folders)}): "
        + ", ".join(
            f"{f.scope_type} ({f.folder_label or f.drive_folder_id or 'unnamed'})"
            for f in ctx.folders
        ),
    ]

    filter_notes: list[str] = []
    if excluded_archive_count > 0 and not intents.include_archive:
        filter_notes.append(
            f"ARCHIVE subfolder(s) ({excluded_archive_count}) were excluded by default "
            "(user did not ask for archived/historical contracts)."
        )
    if excluded_paperwork_count > 0 and not intents.include_client_paperwork:
        filter_notes.append(
            f"Client Paperwork and Information subfolder(s) ({excluded_paperwork_count}) were "
            "excluded by default (user did not ask for W9s/contacts/admin paperwork)."
        )

    history_lines: list[str] = []
    for turn in request.history[-10:]:
        role = (turn.role or "user").strip().upper()
        content = (turn.content or "").strip()
        if content:
            history_lines.append(f"{role}: {content}")

    parts = [
        "INSPECTION / PORTAL CONTEXT:",
        "\n".join(ctx_lines),
    ]
    if filter_notes:
        parts.append("\nFOLDER FILTERING NOTES:\n- " + "\n- ".join(filter_notes))
    if history_lines:
        parts.append("\nCONVERSATION HISTORY:\n" + "\n".join(history_lines))

    parts.append("\nCONTRACT DOCUMENTS (ORDERED BY PRIORITY & CHRONOLOGY):\n" + docs_block)
    parts.append(f"\nCSR QUESTION:\n{request.message.strip()}")
    return "\n".join(parts)


def verify_and_normalize_sources(
    raw_sources: list[_GeminiCitedSource],
    doc_map: dict[str, DriveDocumentMeta],
) -> list[ContractSource]:
    """
    Verifies every cited source against the real Google Drive documents fetched
    during this request, preventing hallucinated filenames or Drive URLs.
    """
    name_lookup = {meta.file_name.lower(): meta for meta in doc_map.values()}
    verified: list[ContractSource] = []
    seen_keys: set[tuple[str, str]] = set()

    for item in raw_sources:
        meta = doc_map.get((item.doc_id or "").strip().upper())
        if meta is None and item.file_name:
            meta = name_lookup.get(item.file_name.strip().lower())
        if meta is None:
            logger.warning(
                "Dropping unverified citation from LLM output: doc_id=%r file_name=%r",
                item.doc_id,
                item.file_name,
            )
            continue

        excerpt = (item.excerpt or "").strip()
        if len(excerpt) > 500:
            excerpt = excerpt[:497] + "..."

        dedupe_key = (meta.file_id, excerpt.lower())
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        verified.append(
            ContractSource(
                fileName=meta.file_name,
                webViewLink=meta.web_view_link,
                docDate=meta.doc_date,
                scopeType=meta.scope_type,
                excerpt=excerpt,
            )
        )

    return verified


def _create_genai_client() -> genai.Client:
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


def _call_gemini_grounded_answer(
    user_prompt: str,
    model_name: str,
    cost_tracker: CostTracker,
    max_attempts: int = GEMINI_MAX_ATTEMPTS,
    initial_backoff_seconds: float = GEMINI_INITIAL_BACKOFF_SECONDS,
) -> _GeminiContractAnswer:
    client = _create_genai_client()
    last_exc: Optional[Exception] = None

    for attempt in range(1, max_attempts + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION,
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_schema=_GeminiContractAnswer,
                ),
            )
            cost_tracker.record_usage(response, model_name=model_name)

            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, _GeminiContractAnswer):
                return parsed
            raw_text = (response.text or "").strip()
            return _GeminiContractAnswer.model_validate_json(raw_text)
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts:
                break
            sleep_s = initial_backoff_seconds * (2 ** (attempt - 1))
            logger.warning(
                "Gemini ContractReader attempt %d/%d failed (%s); retrying in %.1fs.",
                attempt,
                max_attempts,
                exc,
                sleep_s,
            )
            time.sleep(sleep_s)

    raise RuntimeError(f"Gemini ContractReader call failed after {max_attempts} attempts: {last_exc}") from last_exc


# ---------------------------------------------------------------------------
# Main Skill Entrypoint
# ---------------------------------------------------------------------------


def run_contract_reader(
    request: ContractReaderRequest,
    *,
    drive_client: Optional[GoogleDriveContractClient] = None,
    cache: Optional[DocumentExtractionCache] = None,
    llm_fn: Optional[Callable[[str, str, CostTracker], _GeminiContractAnswer]] = None,
    ocr_fn: Optional[Callable[[bytes, str], str]] = None,
) -> ContractReaderResponse:
    """
    Executes a closed-book ContractReader query against the linked Google Drive folders
    and returns the grounded reply, verified sources, and Gemini token/cost telemetry.
    """
    active_model = (
        (
            request.model_name
            or os.getenv("CONTRACT_READER_MODEL")
            or os.getenv("GEMINI_MODEL")
            or DEFAULT_GEMINI_MODEL
        ).strip()
        or DEFAULT_GEMINI_MODEL
    )
    cost_tracker = CostTracker(model_name=active_model)

    # 1. Resolve valid linked Drive folder IDs
    folder_specs: list[DriveFolderSpec] = []
    for f in request.context.folders:
        fid = extract_drive_folder_id(f.drive_folder_id, f.drive_folder_url)
        if not fid:
            logger.warning("Skipping folder entry with no resolvable driveFolderId: %r", f)
            continue
        folder_specs.append(
            DriveFolderSpec(
                drive_folder_id=fid,
                scope_type=(f.scope_type or "Division").strip(),
                folder_label=(f.folder_label or "").strip(),
                drive_folder_url=(f.drive_folder_url or "").strip(),
                builder_contract_folder_id=f.builder_contract_folder_id,
            )
        )

    if not folder_specs:
        return ContractReaderResponse(
            sessionId=request.session_id,
            reply=(
                f"{NOT_FOUND_PHRASE}. No Google Drive contract folders are linked "
                "for this builder/division context."
            ),
            sources=[],
            inputTokens=0,
            outputTokens=0,
            estimatedCost=0.0,
        )

    # 2. Detect optional subfolder intents (ARCHIVE / Client Paperwork / SOW priority)
    history_dicts = [t.model_dump() for t in request.history]
    intents = detect_query_intents(request.message, history=history_dicts)

    # 3. Crawl linked Drive folders & hydrate text from cache / Drive
    owns_drive = drive_client is None
    active_drive = drive_client or GoogleDriveContractClient()
    active_cache = cache or DocumentExtractionCache()

    try:
        crawl = active_drive.crawl_folders(folder_specs, intents=intents)
        if not crawl.documents:
            extra_note = ""
            if crawl.folder_errors:
                extra_note = " Folder access errors: " + "; ".join(crawl.folder_errors)
            elif crawl.excluded_archive_count or crawl.excluded_paperwork_count:
                extra_note = (
                    " (Note: ARCHIVE and/or Client Paperwork subfolders were excluded by default; "
                    "ask explicitly if you want me to search archived contracts or client paperwork.)"
                )
            return ContractReaderResponse(
                sessionId=request.session_id,
                reply=f"{NOT_FOUND_PHRASE}.{extra_note}",
                sources=[],
                inputTokens=cost_tracker.total_input_tokens,
                outputTokens=cost_tracker.total_output_tokens,
                estimatedCost=round(cost_tracker.total_cost, 6),
            )

        extracted_docs = hydrate_documents(
            documents=crawl.documents,
            drive_client=active_drive,
            cache=active_cache,
            cost_tracker=cost_tracker,
            model_name=active_model,
            ocr_fn=ocr_fn,
        )
    finally:
        if owns_drive:
            active_drive.close()

    docs_block, doc_map = _build_document_context_block(extracted_docs)
    if not doc_map:
        return ContractReaderResponse(
            sessionId=request.session_id,
            reply=(
                f"{NOT_FOUND_PHRASE}. Linked contract files were discovered, "
                "but no readable text could be extracted from them."
            ),
            sources=[],
            inputTokens=cost_tracker.total_input_tokens,
            outputTokens=cost_tracker.total_output_tokens,
            estimatedCost=round(cost_tracker.total_cost, 6),
        )

    # 4. Run closed-book grounded Gemini synthesis
    user_prompt = _build_user_prompt(
        request=request,
        docs_block=docs_block,
        intents=intents,
        excluded_archive_count=crawl.excluded_archive_count,
        excluded_paperwork_count=crawl.excluded_paperwork_count,
    )

    invoke_llm = llm_fn or _call_gemini_grounded_answer
    answer = invoke_llm(user_prompt, active_model, cost_tracker)

    verified_sources = verify_and_normalize_sources(answer.sources, doc_map)
    reply_text = (answer.reply or "").strip()

    if not answer.found:
        if NOT_FOUND_PHRASE.lower() not in reply_text.lower():
            reply_text = f"{NOT_FOUND_PHRASE}." + (f" {reply_text}" if reply_text else "")
        verified_sources = []

    return ContractReaderResponse(
        sessionId=request.session_id,
        reply=reply_text,
        sources=verified_sources,
        inputTokens=cost_tracker.total_input_tokens,
        outputTokens=cost_tracker.total_output_tokens,
        estimatedCost=round(cost_tracker.total_cost, 6),
    )


# ---------------------------------------------------------------------------
# CLI Entrypoint (stdin JSON -> stdout JSON)
# ---------------------------------------------------------------------------


def _configure_stderr_logging() -> None:
    """Ensures all logging output goes to stderr so stdout stays strictly valid JSON."""
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "WARNING").upper(),
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        stream=sys.stderr,
        force=True,
    )


def main(argv: Optional[list[str]] = None) -> int:
    _configure_stderr_logging()

    parser = argparse.ArgumentParser(
        description="Burgess Buddy ContractReader CLI (reads JSON from stdin, writes JSON to stdout)."
    )
    parser.add_argument(
        "--input",
        type=str,
        default=None,
        help="Optional path to a JSON request file (defaults to reading from stdin).",
    )
    args = parser.parse_args(argv)

    try:
        if args.input:
            raw_json = Path(args.input).read_text(encoding="utf-8")
        else:
            raw_json = sys.stdin.read()

        if not raw_json or not raw_json.strip():
            raise ValueError("Empty JSON payload on stdin.")

        payload = json.loads(raw_json)
        request = ContractReaderRequest.model_validate(payload)
        response = run_contract_reader(request)

        sys.stdout.write(json.dumps(response.model_dump(by_alias=True), ensure_ascii=False))
        sys.stdout.write("\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:
        logger.exception("ContractReader CLI error: %s", exc)
        sys.stderr.write(f"ContractReader error: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()
        return 1


if __name__ == "__main__":
    sys.exit(main())
