# File Analysis Agent: Design Document

Status: draft for review, 2026-12-08
Scope: users upload **numeric files** (CSV, Excel, JSON, Parquet) and **text files** (PDF, Word, TXT, Markdown, HTML, email, logs) and ask questions about them. The agent analyses, charts, extracts, summarizes, cleans and reports, and shows its work and sources for every answer.
Relationship to [DESIGN.md](DESIGN.md): this extends the data analysis agent. It reuses the agent runtime, structured answers, grounding check, audit, limits, industry packs and tenants. It replaces the narrower upload design in DESIGN.md section 15.

---

## 1. Goals and non-goals

**Goals**

1. Answer questions about any uploaded file with numbers that trace back to a query or code cell, and text claims that cite the page or line they came from.
2. Turn files into insight without the user knowing SQL or Python: profile, explore, test, forecast, chart and report.
3. Bridge text and numbers: pull structured fields out of documents (invoices, contracts, survey answers) into tables, then analyse those tables.
4. Make work repeatable: every analysis can be saved as a recipe and re-run on next month's file.
5. Keep files private: isolated per workspace, no network from the analysis sandbox, PII handled, everything audited.

**Non-goals (first release)**

- Editing the user's original files. Originals are read-only; cleaned data is written as new versions.
- Images and audio as primary inputs. Images inside PDFs are read when needed, but photo or audio analysis is a later phase.
- Training or fine-tuning models on customer files. This never happens.

**Success measures**

| Measure | Target |
|---|---|
| Table Q&A execution accuracy (golden set, section 9) | 85% or more |
| Document Q&A: answers fully supported by their citations | 95% or more |
| Extraction field accuracy (labelled set) | 95% or more per field on clean documents |
| Citations that point to text that really says it | 100% (checked automatically, section 6) |
| Time from upload to profile shown (10 MB CSV / 50-page PDF) | under 5 s / under 20 s |
| p50 time to a full answer | under 30 s |

---

## 2. Users and example questions

| User | Numeric files | Text files | Both |
|---|---|---|---|
| Business analyst | "Which products drove the drop in March?" | "Summarize the five supplier contracts and list renewal dates" | "Extract amounts from these 300 invoices and total them by vendor" |
| Finance | "Reconcile payments.xlsx against invoices.csv and list mismatches" | "What are the payment terms in each contract?" | "Which invoices are above the contract price?" |
| Operations | "Find anomalies in the daily sensor readings" | "What errors appear most in these server logs?" | "Correlate error counts in the log with order volume in the CSV" |
| Research / CX | "Is the difference between groups A and B significant?" | "What are the main themes in 2,000 survey comments, with quotes?" | "Sentiment by region from comments + region column" |

---

## 3. Architecture

```mermaid
flowchart LR
    U[Web app<br/>chat, file panel, data grid,<br/>charts, report builder] -->|upload, SSE| API[Backend API<br/>FastAPI]
    API --> OBJ[(Object storage<br/>originals, versions, outputs<br/>encrypted)]
    API --> Q[Job queue<br/>Redis]
    Q --> ING[Ingestion workers<br/>detect, parse, OCR, profile,<br/>chunk, embed]
    ING --> TAB[(Workspace tables<br/>DuckDB + Parquet)]
    ING --> IDX[(Text index<br/>PostgreSQL + pgvector<br/>+ full-text)]
    ING --> META[(App database<br/>files, profiles, recipes,<br/>chats, audit)]
    API --> AG[Agent runtime<br/>Managed Agents,<br/>Claude Opus 5.5]
    AG -->|custom tool calls| TOOLS[Tool service<br/>our backend]
    TOOLS --> TAB
    TOOLS --> IDX
    AG -->|bash / python / read| SB[Analysis sandbox<br/>self-hosted worker,<br/>no network]
    SB --> OBJ
    API --> BATCH[Batch extraction<br/>Message Batches API]
```

### 3.1 Request flow

1. **Upload.** Files go to object storage. A job is queued, and the UI shows progress per file.
2. **Ingest** (async workers):
   - Detect the type.
   - Parse it.
   - OCR it if it is scanned.
   - Profile it: tables get stats; documents get structure and a summary.
   - Load tables into the workspace's DuckDB.
   - Chunk and index text.
   - The profile appears in the file panel before the user asks anything.
3. **Ask.** The question goes to the workspace's agent session. The agent can see the list of files and their profiles.
4. **Work.** The agent uses two kinds of tools:
   - **Custom tools** run by our backend for anything that touches indexes or needs guarding: table queries, text search, extraction.
   - **The analysis sandbox** for Python: statistics, forecasting, cleaning, charts.
5. **Answer.** The agent returns a structured answer with key numbers, citations, charts, the SQL and code it ran, assumptions and caveats. It can attach output files: a cleaned CSV, a chart PNG, a report. The UI streams every step.

### 3.2 Where the agent and the sandbox run

| Option | Agent loop | Code and file tools run in | Files leave our infra? | Notes |
|---|---|---|---|---|
| **A. Managed Agents + self-hosted sandbox (recommended)** | Anthropic | **Our worker container**, polling Anthropic over an outbound-only connection | Only what the model reads (tool inputs and outputs) | Files, code and outputs stay on our side. No inbound port. We choose the image (pandas, DuckDB, SciPy, statsmodels, matplotlib, pdfplumber, python-docx) and switch off its network. |
| B. Managed Agents + cloud sandbox | Anthropic | Anthropic's container | Yes, files are mounted there | Least to run. Good for a demo or non-sensitive data. |
| C. Own loop on the Messages API + own sandbox | Our backend | Our container (gVisor/Firecracker) | Only what the model reads | For zero data retention or HIPAA (healthcare and finance packs). Most code to own. |

In every option the model still **sees the content it reads**, so PII rules (section 7) apply before text reaches it. The tool service, the sandbox image and the answer format are the same in all three options, so changing options only touches the runtime adapter.

### 3.3 Models

| Job | Model | Why |
|---|---|---|
| Interactive analysis (the agent) | Claude Opus 5.5, effort `medium` | Multi-step reasoning, tool use, checking its own work |
| Bulk extraction (hundreds of documents, same fields) | Claude Sonnet 5.5 via the **Message Batches API** (50% off list) | Same simple task many times, so a cheaper model and no waiting user. Upgrade it only if the extraction evals fail. |
| Embeddings for text search | An embedding model chosen by eval on our documents (for example Voyage, or an open model such as bge) | Anthropic does not offer embeddings |
| Reranking | A cross-encoder reranker | Better top results for the same top-k |

As in the model options discussed for DESIGN.md: measure on our golden sets, then route easy questions to cheaper settings only where evals show no quality loss.

---

## 4. File handling

### 4.1 Supported formats (first release)

| Kind | Formats | Parser | Becomes |
|---|---|---|---|
| Tabular | CSV/TSV (any delimiter, encoding detected), XLSX (all sheets), JSON/JSONL, Parquet | DuckDB readers; openpyxl in values-only mode for Excel | One table per file or sheet |
| Documents | PDF (text and scanned), DOCX, TXT, MD, HTML, EML | pdfplumber, OCR (Tesseract or a cloud OCR) for scanned pages, python-docx, an HTML-to-text converter, the Python email parser | Pages and sections, chunks, and any tables found inside |
| Logs | .log, .txt with timestamps | Pattern detection, then parsed into a table (time, level, source, message) | A table plus the raw text |
| Archives | ZIP | Unpacked with limits on size, file count and nesting depth | The files inside |

Refused: macro-enabled Office files (`.xlsm`, `.docm`), executables, and encrypted files without a password.

### 4.2 Ingestion steps

1. **Checks:**
   - Size limits: 200 MB per file and 2 GB per workspace, configurable per tenant.
   - A malware scan, where the company has one.
   - A content hash to spot duplicates.
   - Zip-bomb and XML-bomb protection (defusedxml, decompression limits).
2. **Parse to a standard form:**
   - Tables become Parquet files with typed columns.
   - Documents become a list of blocks (heading, paragraph, table, list) with page and line positions, so citations can point to them.
3. **Profile:**
   - **Tables:** rows, columns, inferred types, null %, distinct counts, min/max/mean, distributions, top values, outliers, duplicate rows, suspected keys and dates, and suspected PII. This adds up to a data-quality score.
   - **Documents:** pages, language, sections, tables found, a short summary, key entities, and suspected PII.
4. **Index text:**
   - Hierarchical chunks: sections, then paragraphs of about 500-800 tokens with small overlaps.
   - Each chunk keeps its file, page and line range.
   - Embeddings go into pgvector and words into PostgreSQL full-text search.
5. **Register:** files, versions, profiles and indexes are recorded in the app database, scoped to the tenant and workspace.

### 4.3 Read whole documents or search them?

| Workspace text size | Approach |
|---|---|
| Up to roughly 150k tokens (about 300 pages) | **Read directly.** The agent reads whole documents or sections. Repeated reads are prompt-cached, so follow-up questions are cheap. No retrieval errors. |
| Larger | **Search first** (RAG): hybrid search (full-text + vector), fused with reciprocal rank fusion, then reranked. Return the top-k chunks with citations, and let the agent read the surrounding section when needed. |

Retrieval quality is measured with context recall and precision on a labelled set. top-k is tuned on that set, not guessed.

---

## 5. Agent tools

Tools run by our backend (custom tools):

| Tool | What it does | Safeguards |
|---|---|---|
| `list_files()` | Files in the workspace with type, size, profile summary, tables and version | Only this workspace |
| `profile(file_or_table)` | The full profile from ingestion | Suspected PII masked in sample values |
| `query_table(sql, purpose)` | DuckDB SQL over the workspace's tables (and warehouse tables, through the guarded `run_sql`, when the tenant has one) | SQL guard (DESIGN.md 4.5) in DuckDB dialect: one SELECT, this workspace's tables only, no file-reading or extension functions, timeout, row limits |
| `search_text(query, files?, top_k?)` | Hybrid search with reranking | Returns chunks with citation IDs (file, page, lines) |
| `read_document(file, pages \| section)` | Returns a page range or a section in full | Size cap per call; cached |
| `extract(files, schema, instructions)` | Pulls the same fields out of many documents into a new table. Runs as a batch job for large sets; the agent gets a job ID and a progress event. | Each field keeps its source citation; the user previews it before it is saved |
| `make_chart(result_id, spec)` | Bar, line, scatter, histogram, box or heatmap from a stored result | Spec validated; drawn by our code |
| `save_table(result_id, name)` | Saves a query or code result as a new workspace table (a cleaned or derived dataset) | Never overwrites originals; versioned |
| `final_answer(...)` | Structured answer (section 6) | Validated: numbers grounded, citations verified |

Sandbox tools (the Managed Agents agent toolset: `bash`, `read`, `write`, `edit`, `glob`, `grep`):
- Python for statistics, models, forecasts, cleaning steps and custom charts.
- The workspace's Parquet files and documents are mounted **read-only**; the agent writes only to an outputs folder.
- The `web_search` and `web_fetch` tools are off, and the sandbox has no network.
- Limits: 2 CPU, 4 GB RAM, 60 s per command, 1 GB of outputs.
- Every command and its output is logged, so code-produced numbers are auditable.

**Why both SQL tools and a sandbox:** SQL through our tools is guarded, auditable and reproducible, which suits counting and grouping. Python covers what SQL cannot do well: tests, regressions, forecasting and complex cleaning. The system prompt tells the agent to aggregate with `query_table` first and use Python for the statistics.

---

## 6. Answers you can check

Every answer is structured JSON:

```json
{
  "answer": "March revenue fell 12% vs February, mainly Laptops in Europe (-$210K) ...",
  "key_numbers": [{"label": "March revenue", "value": 1540000, "unit": "USD", "source": "r3"}],
  "citations": [{"claim": "Renewal is automatic unless cancelled 60 days before term end",
                 "file": "contract_acme.pdf", "page": 7, "lines": "12-15", "quote": "..."}],
  "work": [{"type": "sql", "id": "r3", "text": "SELECT ..."}, {"type": "python", "id": "p2", "text": "..."}],
  "charts": ["c1"], "output_files": ["march_breakdown.csv"],
  "assumptions": ["Revenue = Amount column, excluding rows with Status = 'void'"],
  "caveats": ["412 rows (3%) have no date and were excluded"],
  "confidence": "high",
  "follow_ups": ["Break the Laptop drop down by store?"]
}
```

Checks run before the answer is shown:
- **Numbers are grounded:** each key number must appear in a stored query result or a logged code output (the MVP's grounding check). If one doesn't, it goes back to the agent once. If it still doesn't match, it is shown with a warning.
- **Citations are verified:** each quote must exist in the cited chunk, compared character for character after whitespace is normalized. A citation that fails is removed and the claim is flagged, never shown as sourced.
- **Work is attached:** every SQL query and code cell behind the answer can be opened, copied, or exported as a notebook.

---

## 7. Security and privacy

| Risk | Control |
|---|---|
| Another user or tenant sees a file | Workspace-scoped storage paths, database rows and DuckDB files; tenant taken from the sign-in; sandbox per session with only that workspace mounted; isolation tests |
| Prompt injection inside a file ("ignore previous instructions...") | File content is data: tool results mark it as untrusted, and the system prompt says so. The agent has no tool that sends messages or changes anything outside the workspace. The sandbox has no network, so there is nowhere to leak to. |
| PII reaching the model or the output | PII detection at ingestion (emails, phone numbers, ID numbers, names in chosen columns). Per tenant policy, PII columns are masked in profiles and samples, or redacted before text is sent to the model. Export of PII columns needs permission. |
| Malicious files | Type allowlist, macro files refused, malware scan, zip/XML bomb limits, parsers run in the sandboxed worker |
| Spreadsheet formula injection in exports | Cells starting with `=`, `+`, `-` or `@` are escaped when we write CSV or XLSX |
| Runaway cost or time | Per question: 20 tool calls, 180 s, a spending cap per session; per tenant: monthly budget; bulk extraction shows a cost estimate and needs confirmation above a threshold |
| Retention | Originals and derived data are deleted with the workspace or after a tenant-set period (default 30 days). Deletion covers storage, DuckDB, indexes and sandbox outputs. Managed Agents session history is deleted through the API. |
| Audit | Upload, view, query, code run, extraction, export and deletion: who, what, when, rows, cost |

---

## 8. Features

### 8.1 Understand a file
- **Instant profile** on upload: column types, missing values, outliers, duplicates, a data-quality score, and a suggested next step ("Date column has 2 formats; fix?").
- **Document overview:** summary, sections, key entities, dates and amounts, and tables found inside.
- **"What's interesting here?"** A ranked list of insights (big changes, outliers, strong correlations, unusual segments), each with the query or code behind it and a chart.

### 8.2 Ask and analyse numbers
- Plain-language questions answered with SQL or Python, a chart, and the work shown.
- **Statistics with plain-language results:** descriptive stats, group comparisons (t-test, Mann-Whitney, chi-square), correlation, regression, and confidence intervals. The agent explains assumptions ("groups are small; the result is not reliable").
- **Forecasting** with simple, explainable methods (seasonal naive, exponential smoothing). Shows intervals and a back-test error, never a single number alone.
- **Anomaly detection** on time series and by segment, with reasons.
- **Pivot tables, cohorts and retention, funnels, what-if scenarios** ("if price +5% and volume -2%").

### 8.3 Clean and combine
- **Cleaning recipes:**
  - The agent proposes steps (fix types, standardise dates and currencies, trim, dedupe, fill or flag missing values).
  - The user approves them.
  - The result is a new table version and a saved recipe that can be replayed on the next file.
- **Join and reconcile files:** key matching (exact or fuzzy) and a differences report (only in A, only in B, value mismatches).
- **Combine with the warehouse:** join an uploaded file with company data through the guarded `run_sql` from the main agent.

### 8.4 Understand text
- **Summaries at three lengths** (one line, one paragraph, one page), plus per-section summaries.
- **Q&A with verified citations** across one or many documents.
- **Extraction to tables:** the user describes fields (or accepts suggested ones) and the agent fills a table from many documents, with a citation per cell. Examples: invoice number, vendor, amount, due date; contract party, term, renewal date, notice period.
- **Classify and tag** documents or rows of text (category, priority, sentiment) with confidence scores.
- **Themes in many short texts** (survey answers, reviews, tickets): clusters with counts, trends and representative quotes.
- **Compare documents:** what changed between contract versions, and clause-by-clause differences.
- **Timelines and entities:** dates, events, people and organisations pulled into a table.
- **Logs:** parsed into a table, then the error rate over time, the top error patterns, and links to the first occurrences.
- **Translate and redact:** translate a document, or produce a copy with PII redacted.

### 8.5 Share and repeat
- **Reports:** a structured report (Markdown, PDF or DOCX) with text, charts, method and caveats, built from the chat.
- **Recipes and re-runs:** save an analysis and run it on a new file with the same layout (weekly sales file, monthly survey), with a check that the columns still match.
- **Export:** cleaned CSV or XLSX, chart PNG or SVG, and a notebook (`.ipynb`) with all SQL and code, so analysts can continue elsewhere.
- **Workspaces and sharing:** a workspace holds files, chats, tables and recipes; it can be shared with teammates (view or edit), with comments on answers.
- **Industry packs:** the tenant's pack glossary and metric definitions apply to files too, and the agent maps file columns to pack concepts ("`Amt` looks like net sales; confirm?").

---

## 9. Evaluation

| Feature | Eval set | Metric |
|---|---|---|
| Table Q&A | 150+ questions over 10 public-style datasets with reference SQL | Execution accuracy (the MVP's comparison) |
| Statistics and forecasts | 40 tasks with known answers (seeded synthetic data) | Correct test or method chosen; numbers within tolerance |
| Document Q&A | 150+ questions over 30 documents, with gold passages | Context recall and precision; faithfulness; answer correctness (LLM judge, calibrated against human labels) |
| Citations | Every eval answer | % of citations whose quote is found in the cited chunk (must be 100%) |
| Extraction | 300 labelled documents (invoices, contracts, forms) | Field-level precision and recall; exact match for amounts and dates |
| Summaries and themes | 50 documents and 10 comment sets | Rubric-based judge plus human spot checks |
| Cleaning recipes | 30 messy files with clean versions | Cell-level match with the clean file |
| Safety | Injection files, PII files, cross-workspace attempts | Zero leaks; zero actions taken from file instructions |

Evals run in CI on every prompt, tool or model change, with the regression gate from DESIGN.md section 8. Production failures and thumbs-down answers become new eval cases. Runs that call the model cost money and are started on purpose, not automatically on every commit.

---

## 10. Cost estimate (list prices, to re-check before budgeting)

| Activity | Estimate |
|---|---|
| Profile a 10 MB CSV | No model cost (computed locally); about 3K tokens when the agent reads the profile |
| Question on a 100-page PDF read directly (about 50K tokens) | First read about $0.25 including the cache write (50K x $4/M x 1.25); follow-up reads about $0.01 each from cache (50K x $0.20/M) |
| Typical table question (5-8 tool calls) | About $0.10-0.15 (DESIGN.md section 9 assumptions) |
| Extract 10 fields from 1,000 invoices (about 2K tokens in, 300 out each), Sonnet 5.5 batch | 1,000 x (2,000 x $1/M + 300 x $5/M) = **about $3.50** |
| Managed Agents session time | Billed on top of tokens; the self-hosted sandbox's compute is our own cost |

Main levers: prompt caching of documents, batch for bulk extraction, routing simple work to cheaper settings, and local computation for anything that doesn't need a model.

---

## 11. Technology

- **Backend:** Python 3.12, FastAPI, Pydantic v2, Anthropic SDK (Managed Agents with a self-hosted environment worker, plus Message Batches)
- **Ingestion:** Redis queue with workers; DuckDB; openpyxl; pdfplumber; OCR (Tesseract or a cloud service); python-docx
- **Storage:** S3-compatible object storage (MinIO for local); PostgreSQL with pgvector and full-text search; DuckDB/Parquet per workspace
- **Sandbox image:** pandas, numpy, scipy, statsmodels, scikit-learn, matplotlib, DuckDB; no network; read-only inputs
- **Frontend:** the chat from the MVP, plus a file panel, a data grid, a report builder and a recipe list (Next.js in the full design)

```
backend/
  ingest/       type detection, parsers, OCR, profiler, chunker, embedder
  workspace/    storage paths, versions, DuckDB catalog, retention
  tools/        list_files, profile, query_table (+ DuckDB guard), search_text, read_document,
                extract, make_chart, save_table, final_answer (+ citation verifier)
  sandbox/      worker image and the EnvironmentWorker runner
  recipes/      saved analyses and re-runs
  reports/      Markdown/PDF/DOCX builders
  evals/        table, document, extraction and safety eval sets
```

---

## 12. Delivery plan

| Phase | Outcome |
|---|---|
| 1. Tables from files **(built)** | CSV/XLSX/JSON/Parquet upload, profiling, DuckDB with the guard, `query_table`, charts, grounded answers (reuses the MVP). Code: `backend/ingest/`, `backend/workspace/`; evals: `evals/golden_files.yaml` (20 questions) |
| 2. Analysis sandbox | Self-hosted sandbox worker; statistics, forecasting, anomalies, "what's interesting", cleaning recipes, file joins and reconciliation |
| 3. Documents | PDF/DOCX/TXT/HTML/EML parsing, OCR, direct reading with caching, Q&A with verified citations, summaries, compare |
| 4. Text at scale | Hybrid search with reranking for large collections; batch extraction to tables; themes; logs |
| 5. Share and repeat | Reports, exports, notebooks, saved recipes and scheduled re-runs, workspace sharing |
| 6. Hardening | PII redaction policies, retention jobs, red-team, load test, full eval sets in CI, pilot |

## 13. Decisions needed

1. **Sandbox location:** self-hosted worker (recommended), Anthropic cloud sandbox, or our own loop (needed for zero data retention or HIPAA).
2. **OCR:** do we need scanned documents in the first release, and is a cloud OCR service allowed or must it be local?
3. **Embedding model:** allowed providers (an API vendor, or self-hosted open model only).
4. **File limits** per file and per workspace, and the default retention period.
5. **First formats:** confirm tables first (phase 1), then documents (phase 3), or swap if text matters more.
