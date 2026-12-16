"""
Read-only Google Drive v3 client, subfolder filter, and chronological sorter
for the ContractReader skill.

Security & Scoping Guarantees:
  - Uses read-only `https://www.googleapis.com/auth/drive.readonly` scope.
  - Strictly scoped to the `driveFolderId`s passed in `context.folders`.
  - Checks `GOOGLE_DRIVE_CREDENTIALS_PATH` first, falling back to
    `GOOGLE_APPLICATION_CREDENTIALS`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
import json
import logging
import os
import re
import threading
from typing import Any, Iterable, Optional

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account
import httpx

logger = logging.getLogger(__name__)

DRIVE_READONLY_SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SHORTCUT_MIME_TYPE = "application/vnd.google-apps.shortcut"
GDOC_MIME_TYPE = "application/vnd.google-apps.document"
GSHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"
GSLIDE_MIME_TYPE = "application/vnd.google-apps.presentation"

EXPORT_MIME_MAP: dict[str, tuple[str, str]] = {
    GDOC_MIME_TYPE: (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx",
    ),
    GSHEET_MIME_TYPE: (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    GSLIDE_MIME_TYPE: ("text/plain", ".txt"),
}

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".docx",
    ".doc",
    ".xlsx",
    ".xlsm",
    ".txt",
    ".csv",
    ".md",
}

SUPPORTED_MIME_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.ms-excel.sheet.macroenabled.12",
    "text/plain",
    "text/csv",
    "text/markdown",
    GDOC_MIME_TYPE,
    GSHEET_MIME_TYPE,
    GSLIDE_MIME_TYPE,
}

# Max file size to download (35 MB safety cap)
DEFAULT_MAX_FILE_BYTES = 35 * 1024 * 1024


class DriveConfigurationError(RuntimeError):
    """Raised when Google Drive service account credentials are missing or invalid."""


class DriveAccessError(RuntimeError):
    """Raised when a Google Drive API call fails."""


class FolderCategory(str, Enum):
    SOW_FEES_SUMMARY = "sow_fees_summary"
    ROOT_ACTIVE = "root_active"
    ACTIVE_SUBFOLDER = "active_subfolder"
    ARCHIVE = "archive"
    CLIENT_PAPERWORK = "client_paperwork"


@dataclass(frozen=True)
class QueryIntents:
    """User query flags controlling optional subfolder inclusion and prioritization."""

    include_archive: bool = False
    include_client_paperwork: bool = False
    prioritize_sow_summary: bool = True


@dataclass(frozen=True)
class DriveFolderSpec:
    """Folder entry provided in `context.folders[]`."""

    drive_folder_id: str
    scope_type: str = "Division"
    folder_label: str = ""
    drive_folder_url: str = ""
    builder_contract_folder_id: Optional[int] = None


@dataclass
class DriveDocumentMeta:
    """Metadata for a single contract document discovered in Google Drive."""

    file_id: str
    file_name: str
    mime_type: str
    web_view_link: str
    modified_time: str
    md5_checksum: Optional[str]
    size_bytes: Optional[int]
    scope_type: str
    folder_label: str
    root_folder_id: str
    category: FolderCategory
    relative_path: str
    doc_date: Optional[str]
    doc_date_source: str  # "filename" | "modifiedTime" | "unknown"
    is_priority_summary: bool = False

    @property
    def cache_version_key(self) -> str:
        """Stable version key that invalidates when file content or metadata changes."""
        if self.md5_checksum:
            return f"md5:{self.md5_checksum}"
        if self.modified_time:
            return f"mtime:{self.modified_time}"
        return "unversioned"


@dataclass
class FolderCrawlSummary:
    """Diagnostics for a crawl across all linked folders."""

    documents: list[DriveDocumentMeta] = field(default_factory=list)
    excluded_archive_count: int = 0
    excluded_paperwork_count: int = 0
    skipped_unsupported_count: int = 0
    folder_errors: list[str] = field(default_factory=list)


_DRIVE_FOLDER_URL_PATTERNS = (
    re.compile(r"/folders/([a-zA-Z0-9_-]{10,})"),
    re.compile(r"[?&]id=([a-zA-Z0-9_-]{10,})"),
)


def extract_drive_folder_id(
    drive_folder_id: Optional[str] = None,
    drive_folder_url: Optional[str] = None,
) -> Optional[str]:
    """Returns a clean Drive folder ID from explicit ID or Drive folder URL."""
    if drive_folder_id and str(drive_folder_id).strip():
        candidate = str(drive_folder_id).strip()
        if "/" not in candidate and "?" not in candidate:
            return candidate
        drive_folder_url = candidate

    if drive_folder_url:
        url = str(drive_folder_url).strip()
        for pat in _DRIVE_FOLDER_URL_PATTERNS:
            m = pat.search(url)
            if m:
                return m.group(1)
    return None


def classify_subfolder(folder_name: str) -> FolderCategory:
    """
    Classifies a subfolder inside a builder contract folder according to Burgess rules:
      - `*** SOW & Fees Summary ***` -> SOW_FEES_SUMMARY (prioritized)
      - `ARCHIVE` (case-insensitive) -> ARCHIVE (excluded by default)
      - `Client Paperwork and Information` -> CLIENT_PAPERWORK (excluded by default)
      - Any other subfolder -> ACTIVE_SUBFOLDER
    """
    raw = (folder_name or "").strip()
    norm = re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()

    # 1. ARCHIVE (case-insensitive)
    if norm in ("archive", "archives", "archived") or re.search(r"\barchiv(e|ed|es)\b", norm):
        return FolderCategory.ARCHIVE

    # 2. Client Paperwork and Information
    if (
        "client paperwork" in norm
        or "paperwork and information" in norm
        or ("client" in norm and "paperwork" in norm)
        or norm in ("paperwork", "client info", "client information", "w9", "w 9", "w9s")
    ):
        return FolderCategory.CLIENT_PAPERWORK

    # 3. *** SOW & Fees Summary ***
    if (
        ("sow" in norm and ("fee" in norm or "fees" in norm or "summary" in norm))
        or "fees summary" in norm
        or "fee summary" in norm
        or "sow summary" in norm
    ):
        return FolderCategory.SOW_FEES_SUMMARY

    return FolderCategory.ACTIVE_SUBFOLDER


_ARCHIVE_INTENT_RE = re.compile(
    r"\b(archiv(e|ed|es)|historical|history|superseded|replaced|previous\s+contract|"
    r"old\s+contract|prior\s+contract|prior\s+pricing|old\s+pricing|past\s+pricing|"
    r"used\s+to\s+charge|previously\s+charged)\b",
    re.IGNORECASE,
)

_CLIENT_PAPERWORK_INTENT_RE = re.compile(
    r"\b(w[\s-]?9s?|paperwork|vehicle|contact\s+sheet|trade\s+partner\s+contact|"
    r"client\s+contact|billing\s+contact|accounts\s+payable|ap\s+contact|"
    r"certificate\s+of\s+insurance|\bcoi\b|tax\s+id|\bein\b|vendor\s+packet|"
    r"client\s+admin|admin\s+paperwork|insurance\s+cert)\b",
    re.IGNORECASE,
)

_FEE_SCOPE_INTENT_RE = re.compile(
    r"\b(fee|fees|price|pricing|charge|charging|rate|rates|cost|billing|invoice|"
    r"sow|scope|inspection|reinspect|re-inspect|exhibit\s+c|change\s+order|"
    r"addendum|trip\s+charge|not\s+ready|cancel|cancellation|frame|foundation|"
    r"predrywall|pre-drywall|final|rough|slab|shear|waterproof|energy|hers)\b",
    re.IGNORECASE,
)


def detect_query_intents(
    message: str,
    history: Optional[Iterable[dict[str, Any]]] = None,
) -> QueryIntents:
    """
    Determines whether the CSR's question explicitly requests ARCHIVE or
    Client Paperwork documents, and whether SOW & Fees Summary should be prioritized.
    """
    text_parts = [message or ""]
    # Also check the last user message in history for follow-ups like "what about the other one?"
    if history:
        user_turns = [
            str(item.get("content") or "")
            for item in history
            if isinstance(item, dict) and str(item.get("role", "")).lower() == "user"
        ]
        if user_turns:
            text_parts.append(user_turns[-1])

    combined = "\n".join(text_parts)
    include_archive = bool(_ARCHIVE_INTENT_RE.search(combined))
    include_client_paperwork = bool(_CLIENT_PAPERWORK_INTENT_RE.search(combined))
    prioritize_sow = bool(_FEE_SCOPE_INTENT_RE.search(combined)) or not include_client_paperwork

    return QueryIntents(
        include_archive=include_archive,
        include_client_paperwork=include_client_paperwork,
        prioritize_sow_summary=prioritize_sow,
    )


# Filename date regexes (ordered from most explicit to shortest)
_ISO_DATE_RE = re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-._](\d{1,2})[-._](\d{1,2})(?!\d)")
_US_FULL_YEAR_RE = re.compile(r"(?<!\d)(\d{1,2})[-._](\d{1,2})[-._](20\d{2}|19\d{2})(?!\d)")
_US_SHORT_YEAR_RE = re.compile(r"(?<!\d)(\d{1,2})[-._](\d{1,2})[-._](\d{2})(?!\d)")
_MONTH_NAME_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[\s._-]+(\d{1,2})(?:st|nd|rd|th)?(?:,)?[\s._-]+(20\d{2}|19\d{2}|\d{2})\b",
    re.IGNORECASE,
)

_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _safe_iso_date(year: int, month: int, day: int) -> Optional[str]:
    if year < 100:
        year = 2000 + year if year <= 69 else 1900 + year
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def parse_doc_date(
    file_name: str,
    modified_time: Optional[str] = None,
) -> tuple[Optional[str], str]:
    """
    Extracts a document date (`YYYY-MM-DD`) from the filename (e.g. `03.30.23` -> `2023-03-30`),
    falling back to Drive `modifiedTime` when no valid date is found in the filename.
    If multiple dates exist in the filename, selects the latest valid date.
    """
    name = file_name or ""
    candidates: list[str] = []

    for m in _ISO_DATE_RE.finditer(name):
        parsed = _safe_iso_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if parsed:
            candidates.append(parsed)

    for m in _US_FULL_YEAR_RE.finditer(name):
        parsed = _safe_iso_date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        if parsed:
            candidates.append(parsed)

    if not candidates:
        for m in _US_SHORT_YEAR_RE.finditer(name):
            parsed = _safe_iso_date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            if parsed:
                candidates.append(parsed)

    if not candidates:
        for m in _MONTH_NAME_RE.finditer(name):
            month_num = _MONTH_MAP.get(m.group(1)[:3].lower())
            if month_num:
                parsed = _safe_iso_date(int(m.group(3)), month_num, int(m.group(2)))
                if parsed:
                    candidates.append(parsed)

    if candidates:
        return max(candidates), "filename"

    if modified_time and len(modified_time) >= 10:
        iso_prefix = modified_time[:10]
        if re.match(r"^\d{4}-\d{2}-\d{2}$", iso_prefix):
            return iso_prefix, "modifiedTime"

    return None, "unknown"


def is_supported_contract_file(file_name: str, mime_type: str) -> bool:
    """Returns True for supported contract/summary/paperwork file types, ignoring temp/hidden files."""
    name = (file_name or "").strip()
    if not name or name.startswith("~$") or name.startswith(".") or name.lower() == "thumbs.db":
        return False

    mime_lower = (mime_type or "").lower()
    if mime_lower in SUPPORTED_MIME_TYPES:
        return True

    _, ext = os.path.splitext(name.lower())
    return ext in SUPPORTED_EXTENSIONS


def resolve_drive_credentials_path() -> Optional[str]:
    """
    Checks `GOOGLE_DRIVE_CREDENTIALS_PATH` first, then falls back to
    `GOOGLE_APPLICATION_CREDENTIALS`.
    """
    for env_var in ("GOOGLE_DRIVE_CREDENTIALS_PATH", "GOOGLE_APPLICATION_CREDENTIALS"):
        val = (os.getenv(env_var) or "").strip()
        if val:
            return val
    return None


def _load_service_account_credentials() -> service_account.Credentials:
    """Loads read-only Google Drive service account credentials."""
    inline_json = (os.getenv("GOOGLE_DRIVE_CREDENTIALS_JSON") or "").strip()
    if inline_json:
        try:
            info = json.loads(inline_json)
            return service_account.Credentials.from_service_account_info(
                info,
                scopes=DRIVE_READONLY_SCOPES,
            )
        except Exception as exc:
            raise DriveConfigurationError(
                f"Invalid GOOGLE_DRIVE_CREDENTIALS_JSON: {exc}"
            ) from exc

    cred_path = resolve_drive_credentials_path()
    if not cred_path:
        raise DriveConfigurationError(
            "Google Drive credentials not configured. Set GOOGLE_DRIVE_CREDENTIALS_PATH "
            "(or GOOGLE_APPLICATION_CREDENTIALS) to a Service Account JSON key file."
        )
    if not os.path.isfile(cred_path):
        raise DriveConfigurationError(
            f"Google Drive credentials file not found at: {cred_path}"
        )

    try:
        return service_account.Credentials.from_service_account_file(
            cred_path,
            scopes=DRIVE_READONLY_SCOPES,
        )
    except Exception as exc:
        raise DriveConfigurationError(
            f"Failed to load Google Drive Service Account credentials from {cred_path}: {exc}"
        ) from exc


class GoogleDriveContractClient:
    """
    Lightweight, thread-safe, read-only Google Drive v3 HTTP client using
    `google-auth` + `httpx` (no extra Google API client dependency required).
    """

    def __init__(
        self,
        credentials: Optional[service_account.Credentials] = None,
        timeout: float = 30.0,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self._credentials = credentials
        self._cred_lock = threading.Lock()
        self._auth_request = GoogleAuthRequest()
        self.max_file_bytes = max_file_bytes
        self._client = httpx.Client(
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GoogleDriveContractClient":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def _get_auth_headers(self) -> dict[str, str]:
        with self._cred_lock:
            if self._credentials is None:
                self._credentials = _load_service_account_credentials()
            if not self._credentials.valid or self._credentials.expired:
                self._credentials.refresh(self._auth_request)
            token = self._credentials.token
        return {"Authorization": f"Bearer {token}"}

    def list_children(self, folder_id: str) -> list[dict[str, Any]]:
        """Lists all non-trashed direct children of a single Drive folder."""
        items: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        safe_folder_id = folder_id.replace("'", "\\'")

        while True:
            params: dict[str, Any] = {
                "q": f"'{safe_folder_id}' in parents and trashed = false",
                "fields": (
                    "nextPageToken, "
                    "files(id, name, mimeType, modifiedTime, md5Checksum, size, "
                    "webViewLink, shortcutDetails(targetId, targetMimeType))"
                ),
                "pageSize": 200,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token

            resp = self._client.get(
                f"{DRIVE_API_BASE}/files",
                params=params,
                headers=self._get_auth_headers(),
            )
            if resp.status_code >= 400:
                raise DriveAccessError(
                    f"Google Drive API error listing folder {folder_id} "
                    f"(HTTP {resp.status_code}): {resp.text[:400]}"
                )
            payload = resp.json()
            items.extend(payload.get("files") or [])
            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        return items

    def get_file_metadata(self, file_id: str) -> dict[str, Any]:
        """Fetches metadata for a single file (used to resolve file shortcuts)."""
        resp = self._client.get(
            f"{DRIVE_API_BASE}/files/{file_id}",
            params={
                "fields": "id, name, mimeType, modifiedTime, md5Checksum, size, webViewLink",
                "supportsAllDrives": "true",
            },
            headers=self._get_auth_headers(),
        )
        if resp.status_code >= 400:
            raise DriveAccessError(
                f"Google Drive API error reading file metadata {file_id} "
                f"(HTTP {resp.status_code}): {resp.text[:400]}"
            )
        return resp.json()

    def download_file_bytes(self, doc: DriveDocumentMeta) -> tuple[bytes, str]:
        """
        Downloads a regular Drive file or exports a Google Workspace document.
        Returns `(raw_bytes, effective_mime_type)`.
        """
        if doc.size_bytes and doc.size_bytes > self.max_file_bytes:
            raise DriveAccessError(
                f"File '{doc.file_name}' ({doc.size_bytes} bytes) exceeds "
                f"max allowed size ({self.max_file_bytes} bytes)."
            )

        headers = self._get_auth_headers()
        if doc.mime_type in EXPORT_MIME_MAP:
            export_mime, _ = EXPORT_MIME_MAP[doc.mime_type]
            resp = self._client.get(
                f"{DRIVE_API_BASE}/files/{doc.file_id}/export",
                params={"mimeType": export_mime},
                headers=headers,
            )
            if resp.status_code >= 400:
                raise DriveAccessError(
                    f"Failed to export Google Workspace file '{doc.file_name}' "
                    f"({doc.file_id}): HTTP {resp.status_code}"
                )
            return resp.content, export_mime

        resp = self._client.get(
            f"{DRIVE_API_BASE}/files/{doc.file_id}",
            params={"alt": "media", "supportsAllDrives": "true"},
            headers=headers,
        )
        if resp.status_code >= 400:
            raise DriveAccessError(
                f"Failed to download file '{doc.file_name}' "
                f"({doc.file_id}): HTTP {resp.status_code}"
            )
        return resp.content, doc.mime_type

    def crawl_folders(
        self,
        folders: list[DriveFolderSpec],
        intents: QueryIntents,
        max_depth: int = 4,
    ) -> FolderCrawlSummary:
        """
        Recursively crawls ONLY the specified `folders`, applying Burgess subfolder
        filtering rules and returning documents sorted chronologically per category.
        """
        summary = FolderCrawlSummary()
        seen_file_ids: set[str] = set()

        for folder_spec in folders:
            visited_folder_ids: set[str] = set()
            try:
                self._crawl_recursive(
                    folder_id=folder_spec.drive_folder_id,
                    folder_spec=folder_spec,
                    intents=intents,
                    current_category=FolderCategory.ROOT_ACTIVE,
                    relative_path="",
                    depth=0,
                    max_depth=max_depth,
                    visited_folder_ids=visited_folder_ids,
                    seen_file_ids=seen_file_ids,
                    summary=summary,
                )
            except Exception as exc:
                msg = (
                    f"Failed to read folder '{folder_spec.folder_label or folder_spec.drive_folder_id}' "
                    f"({folder_spec.scope_type}): {exc}"
                )
                logger.warning(msg)
                summary.folder_errors.append(msg)

        # Sort chronologically within each priority tier:
        # 1. SOW & Fees Summary (when prioritized) -> newest first or chronological
        # 2. Active root & active subfolders -> chronological ascending (oldest -> newest)
        #    so newer Change Orders clearly appear after older Base Contracts.
        # 3. Optional Archive / Client Paperwork -> chronological ascending.
        category_rank = {
            FolderCategory.SOW_FEES_SUMMARY: 0 if intents.prioritize_sow_summary else 1,
            FolderCategory.ROOT_ACTIVE: 1,
            FolderCategory.ACTIVE_SUBFOLDER: 2,
            FolderCategory.CLIENT_PAPERWORK: 3,
            FolderCategory.ARCHIVE: 4,
        }
        summary.documents.sort(
            key=lambda d: (
                category_rank.get(d.category, 5),
                d.scope_type.lower(),
                d.doc_date or "0000-00-00",
                d.modified_time or "",
                d.file_name.lower(),
            )
        )
        return summary

    def _crawl_recursive(
        self,
        *,
        folder_id: str,
        folder_spec: DriveFolderSpec,
        intents: QueryIntents,
        current_category: FolderCategory,
        relative_path: str,
        depth: int,
        max_depth: int,
        visited_folder_ids: set[str],
        seen_file_ids: set[str],
        summary: FolderCrawlSummary,
    ) -> None:
        if depth > max_depth or folder_id in visited_folder_ids:
            return
        visited_folder_ids.add(folder_id)

        children = self.list_children(folder_id)
        for item in children:
            item_id = str(item.get("id") or "").strip()
            item_name = str(item.get("name") or "").strip()
            mime_type = str(item.get("mimeType") or "").strip()
            if not item_id or not item_name:
                continue

            # Handle subfolders
            if mime_type == FOLDER_MIME_TYPE:
                sub_category = classify_subfolder(item_name)
                # Inherit restrictive parent category if already inside Archive / Paperwork
                if current_category in (FolderCategory.ARCHIVE, FolderCategory.CLIENT_PAPERWORK):
                    sub_category = current_category

                if sub_category == FolderCategory.ARCHIVE and not intents.include_archive:
                    summary.excluded_archive_count += 1
                    continue
                if (
                    sub_category == FolderCategory.CLIENT_PAPERWORK
                    and not intents.include_client_paperwork
                ):
                    summary.excluded_paperwork_count += 1
                    continue

                sub_path = f"{relative_path}/{item_name}" if relative_path else item_name
                self._crawl_recursive(
                    folder_id=item_id,
                    folder_spec=folder_spec,
                    intents=intents,
                    current_category=sub_category,
                    relative_path=sub_path,
                    depth=depth + 1,
                    max_depth=max_depth,
                    visited_folder_ids=visited_folder_ids,
                    seen_file_ids=seen_file_ids,
                    summary=summary,
                )
                continue

            # Resolve file shortcuts safely (do not follow folder shortcuts outside scope)
            if mime_type == SHORTCUT_MIME_TYPE:
                shortcut = item.get("shortcutDetails") or {}
                target_id = str(shortcut.get("targetId") or "").strip()
                target_mime = str(shortcut.get("targetMimeType") or "").strip()
                if not target_id or target_mime == FOLDER_MIME_TYPE:
                    continue
                try:
                    item = self.get_file_metadata(target_id)
                    item_id = str(item.get("id") or target_id)
                    item_name = str(item.get("name") or item_name)
                    mime_type = str(item.get("mimeType") or target_mime)
                except Exception as exc:
                    logger.warning("Skipping unresolvable Drive shortcut %s: %s", item_name, exc)
                    continue

            if item_id in seen_file_ids:
                continue

            if not is_supported_contract_file(item_name, mime_type):
                summary.skipped_unsupported_count += 1
                continue

            seen_file_ids.add(item_id)
            modified_time = str(item.get("modifiedTime") or "")
            doc_date, doc_date_source = parse_doc_date(item_name, modified_time)
            raw_size = item.get("size")
            size_bytes = int(raw_size) if raw_size is not None and str(raw_size).isdigit() else None
            web_view_link = (
                str(item.get("webViewLink") or "").strip()
                or f"https://drive.google.com/file/d/{item_id}/view"
            )

            summary.documents.append(
                DriveDocumentMeta(
                    file_id=item_id,
                    file_name=item_name,
                    mime_type=mime_type,
                    web_view_link=web_view_link,
                    modified_time=modified_time,
                    md5_checksum=item.get("md5Checksum"),
                    size_bytes=size_bytes,
                    scope_type=folder_spec.scope_type,
                    folder_label=folder_spec.folder_label,
                    root_folder_id=folder_spec.drive_folder_id,
                    category=current_category,
                    relative_path=relative_path,
                    doc_date=doc_date,
                    doc_date_source=doc_date_source,
                    is_priority_summary=(current_category == FolderCategory.SOW_FEES_SUMMARY),
                )
            )
