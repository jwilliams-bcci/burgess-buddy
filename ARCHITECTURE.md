# Burgess Buddy — Architecture & Skill Standards

`burgess-buddy` is the Python AI worker and skill runtime for the Burgess Buddy platform. It runs alongside the C# `BurgessApi` backend (`PortalLive2Backend` on IIS at `S:\burgess-buddy`), which owns authentication, `dbo.tblSecurityPermission` (`AI_SKILL_*`), HTTP routing (`/api/agent/...`), and SQL Server persistence.

---

## Execution Patterns

Every skill in `burgess-buddy` follows one of two execution patterns depending on latency and lifecycle:

### 1. Batch / Background Jobs (`runner.py`)
Used for long-running asynchronous workflows (e.g., `SupplyProReconciliation` + `Emailer`).

- **Invocation:** `BurgessApi` creates an execution row in `ai.AgentJobExecutions` and spawns `runner.py --job-id <id> --execution-id <id> --user-id <id>`.
- **Lifecycle:**
  1. Fetch job config via `core/api_client.py` (`GET /api/agent/jobs/{jobId}`) and enforce governance (`isActive == True`, `approvalStatus == 'Active'`).
  2. Stream progress milestones via `POST /api/agent/executions/{executionId}/logs`.
  3. Execute the resolved skill handler under `skills/`.
  4. Guarantee completion callback (`POST /api/agent/jobs/{jobId}/executions/{executionId}/complete`) with status, counts, and **token/cost telemetry**.
- **Telemetry Target:** `ai.AgentJobExecutions` (`inputTokens`, `outputTokens`, `estimatedCost`).

### 2. Interactive Chat Skills (`python -m skills.<skill_name>`)
Used for synchronous, low-latency (~2–5s) CSR/user chat turns invoked inside `POST /api/agent/chat` (e.g., `ContractReader`).

- **Invocation:** `BurgessApi` validates the user's `AI_SKILL_<SKILLNAME>` permission and spawns `S:\burgess-buddy\.venv\Scripts\python.exe -m skills.<skill_name>` directly.
- **I/O Contract:**
  - **stdin:** JSON request payload (`sessionId`, `userId`, `message`, `history`, `skill`, `context`).
  - **stdout:** Pure JSON response payload (`sessionId`, `reply`, `sources`, `inputTokens`, `outputTokens`, `estimatedCost`).
  - **stderr:** All logging and diagnostic output (never pollute `stdout`).
  - **Exit code:** `0` on valid JSON response, `1` on fatal error.
- **Telemetry Target:** `ai.AgentChatLogs` (persisted by `BurgessApi` from the `inputTokens`, `outputTokens`, and `estimatedCost` fields returned on `stdout`).

---

## Mandatory Token Usage & Cost Tracking Standard

**Every skill that calls an LLM MUST track and report token usage and estimated USD cost — no exceptions.**

1. **Use `utils/cost_tracker.py` (`CostTracker`):**
   - Pass a single `CostTracker` instance through the entire skill execution so **all** Gemini API calls are accumulated — including auxiliary calls such as scanned-PDF OCR, classification, or retries.
   - Call `cost_tracker.record_usage(response, model_name=active_model)` after every `generate_content` call.
   - Keep `MODEL_PRICING_PER_1M` in `utils/cost_tracker.py` up to date when adding new Gemini models.
2. **Always emit telemetry to the caller for DB persistence:**
   - **Batch skills (`runner.py`):** Populate `cost_tracker` (or `result.telemetry`) so `client.complete_run(...)` writes `input_tokens`, `output_tokens`, and `estimated_cost` to `ai.AgentJobExecutions`.
   - **Interactive chat skills (stdin/stdout CLI):** Always include `inputTokens` (int), `outputTokens` (int), and `estimatedCost` (float, rounded to 6 decimal places) in the `stdout` JSON response so `BurgessApi` writes them to `ai.AgentChatLogs`.

---

## Repository Layout

| Path | Purpose |
| :--- | :--- |
| `runner.py` | CLI entrypoint for batch/scheduled jobs (`ai.AgentJobExecutions` lifecycle). |
| `core/api_client.py` | Resilient HTTP client for `BurgessApi` (`/api/agent/jobs/...`, `/executions/...`). |
| `utils/cost_tracker.py` | Shared Gemini token counter & USD cost calculator (`CostTracker`). |
| `utils/daily_chat_log_review.py` | Read-only helper for daily review of `ai.AgentChatLogs` and agent rules. |
| `skills/portal_supplypro.py` | Batch skill: Playwright SupplyPro reconciliation + Gemini 4-factor audit. |
| `skills/emailer.py` | Batch helper: Reconciliation CSV generation & SMTP delivery. |
| `skills/contract_reader.py` | Interactive skill & JSON CLI: Closed-book builder contract Q&A (`AI_SKILL_CONTRACTREADER`). |
| `skills/contract_reader_drive.py` | Read-only Google Drive v3 crawler, subfolder filters (`SOW & Fees Summary`, `ARCHIVE`, `Client Paperwork`), and chronological date sorter. |
| `skills/contract_reader_cache.py` | Persistent SQLite extraction cache (`.cache/contract_reader/`) + PDF/OCR/`.docx`/`.xlsx` parsers. |
| `deploy.ps1` | Windows/IIS server deployment script (`git pull origin main`, `pip install`, `icacls`). |

---

## Credentials, Caching & Deployment

- **LLM Auth:** Vertex AI via `google-genai` (`GOOGLE_GENAI_USE_VERTEXAI=TRUE`, `GOOGLE_CLOUD_PROJECT`, `GOOGLE_CLOUD_LOCATION`, `GOOGLE_APPLICATION_CREDENTIALS`).
- **Google Drive Auth (`ContractReader`):** Read-only `drive.readonly` scope. Checks `GOOGLE_DRIVE_CREDENTIALS_PATH` first and falls back to `GOOGLE_APPLICATION_CREDENTIALS`. Linked folders must be shared with the Service Account's `client_email` as **Viewer**.
- **Local Cache:** `.cache/` is gitignored. `ContractReader` stores extracted document text in `.cache/contract_reader/doc_cache.sqlite3` keyed by `(driveFileId, md5Checksum / modifiedTime)` (overridable via `CONTRACT_READER_CACHE_DIR`).
- **Deployment (`S:\burgess-buddy`):** Run `.\deploy.ps1` on the app server to pull `main`, sync `requirements.txt` into `.venv`, and ensure `IIS AppPool\PortalLive2Backend` has Modify (`(OI)(CI)M`) permissions on `S:\burgess-buddy` (including `.cache/`).
