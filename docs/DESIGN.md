# Data Analysis Agent: Design Document

Status: draft for review, 2026-12-08 (sections 14-16 on multi-industry customization and uploads added the same day)
Scope: an enterprise web chat where employees ask business questions in plain language and an AI agent answers them by writing and running read-only SQL against the company data warehouse.

---

## 1. Goals and non-goals

**Goals**

1. Answer data questions ("What was net revenue by region last quarter, and why did EMEA drop?") with numbers that are correct, traceable and reproducible.
2. Show the SQL, the tables used, the assumptions and a chart for every answer, so users can verify it.
3. Enforce the same data access rules a user has in the warehouse (no one sees data through the agent that they couldn't query directly).
4. Meet enterprise needs: single sign-on, audit trail, cost controls, monitoring, evals in CI, safe failure.

**Non-goals (first release)**

- Writing to the warehouse (no INSERT/UPDATE/DELETE/DDL, ever, in v1).
- Document search over PDFs and other unstructured files. (CSV and Excel uploads were added later; see section 15.)
- Replacing BI dashboards. Known, recurring metrics stay in BI; the agent handles ad-hoc questions.

**Success measures**

| Measure | Target for pilot |
|---|---|
| Execution accuracy on the golden set (result matches the reference query) | 85% or more, measured on at least 300 questions |
| Answers that show SQL, tables and assumptions | 100% |
| Access-control violations in red-team tests | 0 |
| p50 / p95 time to first visible progress | under 2 s / under 5 s |
| p50 time to a full answer | under 30 s |
| Model cost per answered question | measured in the pilot; budget alert at a set ceiling |

---

## 2. Users and example questions

- **Business users** (sales, finance, operations): "Top 10 customers by revenue this year", "Churn rate by plan, last 6 months".
- **Analysts**: start an analysis fast, then copy the SQL into their own tools.
- **Admins/data team**: manage the metric catalog, permissions, budgets, and review flagged answers.

---

## 3. Architecture

```mermaid
flowchart LR
    U[User browser<br/>Web chat] -->|SSO login, SSE stream| API[Backend API<br/>FastAPI]
    API --> AUTH[Identity provider<br/>OIDC / SAML]
    API --> AG[Agent runtime<br/>Claude Opus 5.5]
    AG -->|tool calls| TOOLS[Tool service]
    TOOLS --> CAT[Metric & schema catalog]
    TOOLS --> GUARD[SQL guard<br/>parse, validate, limit]
    GUARD --> WH[(Data warehouse<br/>read-only role, row-level security)]
    TOOLS --> CHART[Chart builder]
    API --> DB[(App database<br/>chats, audit log, feedback)]
    API --> OBS[Tracing & cost metrics<br/>OpenTelemetry]
```

**Request flow**

1. The user signs in through the company identity provider. The backend maps the user to their warehouse role and data permissions.
2. The question goes to the agent runtime together with a stable system prompt, the tool definitions and a short, relevant slice of the metric catalog.
3. The agent plans and calls tools: find the right tables and metric definitions, look at the schema, write SQL, run it through the SQL guard, check the result, and build a chart.
4. Progress (tool steps) and the final answer stream to the browser over server-sent events.
5. Every step, query, row count, cost and the final answer are written to the audit log and traces.

---

## 4. Components

### 4.1 Web app (TypeScript, Next.js)
- Chat with streaming text, a step list ("Looking up tables...", "Running query..."), result tables, charts, and a "Show SQL" panel.
- Stop button (cancels the request), copy SQL, download CSV (subject to row limits and permissions), thumbs up/down with a comment.
- A visible "data as of" time and the list of tables used.

### 4.2 Backend API (Python, FastAPI)
- Auth middleware (OIDC), per-user and per-team rate limits, session and chat history storage.
- Streams agent events to the browser; enforces timeouts and the per-question cost ceiling.
- Writes the audit log in the same transaction as chat records.

### 4.3 Agent runtime
Two options. This is an open decision (section 12).

| | Option A: Managed Agents (recommended default) | Option B: self-hosted loop on the Messages API |
|---|---|---|
| Who runs the agent loop | Anthropic hosts the loop and a per-session sandbox | Our backend (SDK tool runner or our own loop) |
| Our tools (SQL, catalog) | Custom tools; our backend executes them, so warehouse credentials never leave our network | Same |
| Code we own | Less: no loop, state or context management code | More: loop, limits, context management |
| Caveats | Beta; session runtime billed on top of tokens; session history kept until deleted; not currently eligible for zero data retention or HIPAA BAA | Fully under our control; works with zero data retention where the org has it |

Recommendation: start with Option A unless the company requires zero data retention or HIPAA coverage, in which case use Option B. Both use the same tool service, so switching later is contained.

### 4.4 Tools the agent can call

All tools use strict JSON schemas (`strict: true`) and are executed by our tool service, never by the model.

| Tool | Purpose | Key safeguards |
|---|---|---|
| `search_catalog(query)` | Find metric definitions, tables and business terms relevant to the question | Returns only objects the user may see |
| `describe_table(table)` | Columns, types, descriptions, sample values, row count, freshness | Column-level masking applied to samples |
| `run_sql(sql, purpose)` | Run a read-only query and return a preview plus summary stats | SQL guard (4.5), timeout, row and byte limits |
| `make_chart(spec)` | Build a chart from the last result (bar, line, table) | Spec validated; rendered by our code |
| `final_answer(...)` | Return the structured answer (see 4.6) | Schema-validated before display |

### 4.5 SQL guard (the most important safety layer)
The model's SQL is a proposal. Before it runs:

1. **Parse** with a SQL parser (sqlglot) for the warehouse dialect. Reject anything that is not a single `SELECT` / `WITH ... SELECT`; reject multiple statements, DDL, DML, `COPY`, `INTO`, external functions and system tables.
2. **Allowlist** schemas and tables the user's role can read.
3. **Add a row limit** for previews and enforce a statement timeout.
4. **Cost check**: dry run / `EXPLAIN` to estimate bytes scanned; refuse or ask the user to confirm above a threshold.
5. **Run with the user's permissions**: a read-only warehouse role, plus row-level security policies tied to the user (identity passthrough where the warehouse supports it, otherwise per-role service accounts and session variables).

The guard is defence in depth. The warehouse role itself must be read-only; string checks alone are not enough.

### 4.6 Structured final answer
Every answer is returned as validated JSON and rendered by the UI:

```json
{
  "answer": "EMEA net revenue fell 8.2% quarter on quarter ...",
  "key_numbers": [{"label": "EMEA net revenue Q3", "value": 4120000, "unit": "USD"}],
  "sql": ["SELECT ..."],
  "tables_used": ["finance.fct_orders", "finance.dim_region"],
  "assumptions": ["Net revenue = gross - refunds - discounts, per catalog metric 'net_revenue'"],
  "caveats": ["Data is complete up to 2026-12-07 23:00 UTC"],
  "chart": {"type": "bar", "x": "region", "y": "net_revenue"},
  "confidence": "high | medium | low",
  "follow_ups": ["Break down EMEA by country?"]
}
```

Numbers in `answer` must come from query results, not from the model's own arithmetic. The tool service computes derived numbers (percent changes, totals) where possible.

### 4.7 Metric and schema catalog
- Source of truth for business definitions (from dbt models/semantic layer where available, plus a curated YAML catalog).
- For large warehouses, table and column descriptions are embedded and searched (hybrid keyword + vector search, then rerank) so the agent sees only the relevant 5-15 tables.
- Known, high-traffic questions map to certified metric queries instead of free-form SQL (cheaper, deterministic and already reviewed).

---

## 5. Agent behaviour and limits

- **Steps:** at most 15 tool calls per question; at most 3 attempts to fix a failing query.
- **Cost ceiling** per question (all model calls counted, not only tool calls); stop and explain when reached.
- **Wall-clock timeout** per question (for example 120 s) and per query (for example 60 s).
- **Self-checks before answering:** row counts make sense, no unexpected NULL/duplicate fan-out from joins, time range matches the question, units and currency stated.
- **Ambiguity:** if a term is undefined (for example "active customer"), use the catalog definition and state it, or ask one clarifying question.
- **Refuse safely** when the data or permissions don't support an answer; never guess numbers.

---

## 6. Claude API settings

| Setting | Value | Why |
|---|---|---|
| Model | `claude-opus-5-5` | Current default Opus model; strongest at multi-step tool use and SQL reasoning |
| Thinking | adaptive (always on for this model) | The model decides how much to reason per step |
| Effort | set explicitly (start at `medium`, tune per route with evals) | The default for this model is `medium`; raise only where evals show a gain |
| Streaming | on, `max_tokens` around 64,000 | Long multi-step turns without HTTP timeouts; live progress in the UI |
| Tools | strict schemas, `tool_choice: auto` | Forced tool choice is not supported on this model |
| Prompt caching | cache the system prompt, tool definitions and catalog header | They repeat on every call; keep them byte-identical and put the question last |
| Refusals | handle `stop_reason: "refusal"`; enable server-side fallbacks | Safety classifiers can decline; the UI must show a clear message |
| Retries | rely on the SDK's built-in retries (default 2); no extra retry layer | Stacked retries multiply load during outages |
| Data location | `inference_geo` if residency rules require it | Keeps inference in the required region |

Exact parameter names will be checked against the current SDK documentation when we write the code.

---

## 7. Security and compliance

- **Identity:** SSO (OIDC/SAML); no local passwords. Sessions in secure, HttpOnly, SameSite cookies.
- **Authorization:** the agent can never see more than the user can. Warehouse row-level security and column masking are the enforcement point; the catalog and tools filter too.
- **Prompt injection:** data values, column comments and catalog text are untrusted. They are passed as data, never as instructions; tools are read-only; there is no outbound channel (no web access, no email tool, no rendering of remote images in answers).
- **PII:** sensitive columns are masked by warehouse policy; previews sent to the model are limited in rows; PII-tagged columns are excluded unless the user's role allows them.
- **Secrets:** API keys and warehouse credentials in a secrets manager; short-lived credentials where possible.
- **Audit:** who asked what, which SQL ran, rows returned, cost, and the answer; append-only and retained per company policy.
- **Data retention:** chats and traces have a retention period and a delete path (right to erasure).
- **Reviews:** security review and red-team test (injection, privilege escalation, data exfiltration) before the pilot.

---

## 8. Evaluation

| Layer | What it checks | When |
|---|---|---|
| Golden set | 300+ real questions with reference SQL and expected results; compare result sets (execution accuracy), not SQL text | Every pull request and nightly |
| Rule checks | Valid answer JSON, SQL passes guard, tables in allowlist, numbers in the answer appear in results | Every run |
| LLM judge | Explanation quality and stated assumptions, calibrated against human labels (Cohen's kappa) | Nightly on a sample |
| Permission tests | Users with different roles must get different (or refused) answers | Every pull request |
| Production monitoring | Thumbs-down rate, refusal rate, failed queries, cost per question, latency | Continuous, with alerts |

Statistics: run each golden question several times, because outputs vary between runs. With 300 questions at about 85% accuracy the 95% confidence interval is about +/-4 points, so the CI gate blocks only drops larger than that (or uses a paired comparison on the same questions). Every production failure that users flag becomes a new golden-set case after review.

---

## 9. Observability and cost control

- OpenTelemetry traces: one trace per question; spans for each model call and tool call, with tokens (including cached), latency, time to first token, cost, stop reason and prompt version.
- Cost attribution by user, team and feature; daily budget per team with soft alerts and a hard stop.
- Dashboards: questions per day, accuracy signals, p50/p95 latency, cost per question, cache hit rate, top failing tables.

**Rough cost estimate (to be measured in the pilot)**

Assumptions: 500 users x 10 questions a day = 5,000 questions a day; about 6 model calls per question; per call about 10,000 cached input tokens, 2,000 uncached input tokens and 500 output tokens (thinking included).

| Item per call | Calculation | Cost |
|---|---|---|
| Uncached input | 2,000 x $4 / 1M | $0.0080 |
| Cached input reads | 10,000 x $0.20 / 1M | $0.0020 |
| Output | 500 x $20 / 1M | $0.0100 |
| **Per call** | | **about $0.020** |
| Per question (6 calls) | | about $0.12 |
| Per day (5,000 questions) | | about $600 |
| Per month (30 days) | | about $18,000 |

Cache write charges, Managed Agents session runtime (Option A) and warehouse compute come on top. Prices are from the current Claude price list and must be re-checked before budgeting. The main levers are effort level, fewer steps (better catalog search), certified queries for common questions, and caching.

---

## 10. Reliability

- Timeouts on every external call; the SDK handles transient API errors.
- Circuit breaker around the warehouse; when it is down, the UI says so instead of retrying endlessly.
- Graceful degradation: if the model service is unavailable, users can still open certified metric queries and past answers.
- Idempotent request IDs so a browser retry does not run the same question twice.

---

## 11. Technology and repository layout

- **Backend:** Python 3.12, FastAPI, Anthropic Python SDK, sqlglot, SQLAlchemy, Pydantic v2, OpenTelemetry.
- **Frontend:** TypeScript, Next.js, a charting library (for example Vega-Lite).
- **App database:** PostgreSQL. **Cache/rate limits:** Redis.
- **Deployment:** containers on the company cloud (Kubernetes or a managed container service), infrastructure as code, CI with tests and evals.

```
data-analysis-agent/
  docs/DESIGN.md
  backend/
    app/            # API, auth, streaming
    agent/          # prompts, tool definitions, runtime adapter (Option A or B)
    tools/          # catalog search, SQL guard, query runner, charts
    evals/          # golden set, runners, judge
    tests/
  frontend/
  infra/
```

---

## 12. Decisions needed from you

1. **Warehouse:** which one (PostgreSQL, Snowflake, BigQuery, Redshift, Databricks, other)? This sets the SQL dialect, permission model and cost checks.
2. **Agent runtime:** Option A (Managed Agents) or Option B (self-hosted loop)? Choose B if the company needs zero data retention or HIPAA coverage.
3. **Identity provider:** Okta, Microsoft Entra ID, Google, other?
4. **Hosting cloud and data residency** requirements.
5. **Backend language:** Python is proposed; say if your team prefers another.

---

## 13. Delivery plan

Phases 0 and 1 are done (the MVP, 2026-12-08). The later phases are replaced by the multi-industry plan in section 16.

| Phase | Outcome |
|---|---|
| 0. Setup | Repository, CI, a local sample warehouse (PostgreSQL with demo sales data), first 50 golden questions |
| 1. MVP | Agent with catalog, describe, guarded `run_sql` and structured answers; streaming web chat; runs locally |
| 2. Enterprise basics | SSO, permission passthrough, audit log, cost ceilings, 300-question golden set gating CI |
| 3. Quality and scale | Catalog search with reranking, certified metric queries, charts, caching, dashboards |
| 4. Pilot | Security review and red-team, load test, pilot with one department, weekly accuracy review |

---

## 14. Multi-industry customization (industry packs and tenants)

Added 2026-12-08. Goal: one agent engine that any company in any industry can use, customized by configuration rather than code. The first ready-made industry is **retail / e-commerce**. Customization starts as **config files**; an **admin web UI** is added later on top of the same model.

### 14.1 Three layers

| Layer | What it is | Who changes it | Example |
|---|---|---|---|
| **Core engine** | Agent runtime, tools, SQL guard, limits, audit, UI | Our engineers, through releases | The `run_sql` guard rules |
| **Industry pack** | A versioned template for one industry: data model, metrics, glossary, policies, prompt add-on, example and eval questions | Us or partners, as a pack release | `retail@1.0`: GMV, sell-through, 4-5-4 fiscal calendar |
| **Tenant** | One customer company: picks a pack, connects its own database, adds or renames metrics, sets users, limits and branding | The customer's admin | "Acme Stores" on `retail@1.0`, its own Postgres, its own "net sales" definition |

Settings merge in that order: core, then pack, then tenant. **A tenant can only tighten safety, never loosen it.** It can add PII columns, block tables, lower limits or a budget. It cannot remove a pack's PII rule, allow writes, or switch off the SQL guard. The merge code enforces this, and tests check it.

### 14.2 What a pack contains

```
packs/retail/
  pack.yaml        # id, version, name, description, compatible engine version, default limits
  catalog.yaml     # tables, columns, certified metrics (with SQL), glossary
  prompt.md        # industry add-on to the core system prompt: vocabulary, usual pitfalls
  policies.yaml    # PII columns, the row-level-security dimension (region, store, ...), blocked tables
  examples.yaml    # starter questions shown in the chat
  golden.yaml      # eval questions with reference SQL, scored by execution accuracy (section 8)
  ui.yaml          # default currency, locale, number formats, fiscal calendar, theme
  demo/            # schema.sql + deterministic seed, so the pack can be tried and evaluated without customer data
```

The core system prompt stays generic: how to work, verify and answer. The pack adds only domain knowledge. This keeps the engine's tested behaviour the same in every industry.

### 14.3 What a tenant config contains

```yaml
# tenants/acme-stores.yaml
tenant: acme-stores
pack: retail@1.0
display_name: Acme Stores
database:
  dialect: postgres                     # postgres first; snowflake, bigquery, mysql later
  url_secret: ACME_WAREHOUSE_URL        # name of a secret, never the secret itself
  readonly_role: acme_analyst_ro
  schema_map: {sales: acme_dw}          # pack table names -> the tenant's real schema/tables
access:
  rls_setting: app.allowed_stores       # the session variable the tenant's RLS policies read
  roles:                                # until SSO (Phase 2): role -> RLS value
    head_office: "*"
    region_manager_north: "1,2,3"
catalog_overrides:
  metrics:
    net_sales: {synonyms: [revenue], sql: "...", certified: true}   # add or replace a definition
  glossary:
    comp sales: "Stores open 13+ months; same fiscal weeks last year."
policies:
  extra_pii_columns: [customers.phone]
limits: {max_tool_calls: 12, session_budget_usd: 2.00, monthly_budget_usd: 500}
ui: {currency: GBP, locale: en-GB, logo: acme.svg}
```

The tenant maps the pack's standard tables to its own schema. When its tables differ more than renames can cover, the tenant supplies its own `catalog.yaml` and keeps only the pack's metrics and prompt. When nothing fits, a "blank" pack gives the engine with an empty catalog. An onboarding helper can then draft the catalog from `information_schema` for a human to review.

### 14.4 How the agent picks up a pack

- **One Managed Agents agent per tenant.** It is built from the merged core + pack + tenant config by the setup command (`setup_agent --tenant acme-stores`), and its ID is stored per tenant. A config change updates that agent and bumps its version. Running chats keep their version and new chats get the new one, so every answer can be traced to the exact config that produced it.
- Alternative: one agent per pack, with per-session overrides for tenant details. There are fewer agents, but a tenant's exact config is no longer a versioned object, so audit is harder. Not recommended.
- The tool executor is built per tenant: its database connection, catalog, guard allowlist, PII list and RLS setting all come from the merged config.

### 14.5 Isolation between tenants

- The tenant is resolved from the sign-in (or subdomain) on every request, never from the request body.
- Each tenant has its own database connection, catalog, agent, chats, audit log, budget and rate limits. Nothing is cached across tenants.
- Tests: a user of tenant A cannot reach tenant B's chats, results, uploads or agent, whatever IDs they send.

### 14.6 Validation (the same checks run in CI and before the admin UI publishes)

`packs validate <pack|tenant>`:
1. Schema-check every YAML file (Pydantic models; unknown keys are errors).
2. Check the merge rules: no loosened safety settings.
3. Run every certified metric's SQL through the SQL guard, and against the demo or tenant database (read-only).
4. Run the golden set's reference SQL: every query must run, and return rows unless marked otherwise.
5. Optionally, with approval because it costs money: run the golden set through the agent. Block publishing if accuracy drops more than the CI margin (section 8).

### 14.7 Admin web UI (after config files work)

- Edits the same model the YAML files describe, stored in the app database with full version history: draft, validate (14.6), publish, roll back.
- Screens: metrics and glossary, table and column descriptions, PII and access roles, starter questions, limits and budget, branding. It also shows the answers users flagged as wrong, linked to the metric they used.
- Packs and tenant configs can be exported and imported as YAML, so engineers can keep using files and review changes.
- Only tenant admins can publish. Every change is audited (who, what, before and after).

### 14.8 The retail / e-commerce pack (first pack)

Extends the current demo data into a fuller retail model:

| Area | Tables |
|---|---|
| Sales | orders, order_items, returns, promotions, order_promotions |
| Products and stock | products, categories, inventory_snapshots (daily stock per store/product), suppliers |
| Customers and channels | customers, stores (with open date, region, format), channels, web_sessions (for conversion) |
| Planning | monthly_targets, fiscal_calendar (4-5-4 retail calendar) |

Certified metrics: net sales, GMV, gross margin and margin %, AOV, units per transaction, conversion rate, return rate, discount rate, sell-through, inventory turnover, weeks of cover, stockout rate, repeat-purchase rate, comparable (like-for-like) store sales, and target attainment.

Glossary and pitfalls go in the prompt add-on:
- GMV vs net sales.
- Returns are booked in the return month, not the sale month.
- Comparable stores means open 13 months or more.
- Fiscal weeks follow the 4-5-4 calendar.
- Inventory is a snapshot, so it must never be summed across days.

Golden set: at least 100 retail questions before the pack is called 1.0.

---

## 15. File uploads (CSV and Excel)

> Superseded by [FILE-ANALYSIS-DESIGN.md](FILE-ANALYSIS-DESIGN.md), which covers text and numeric files, an analysis sandbox and many more features. That design stores uploaded tables in DuckDB per workspace, and joins with the warehouse go through the guarded `run_sql`. The section below is kept for history.

Added 2026-12-08. Users can upload a spreadsheet and ask questions about it, alone or together with warehouse data ("compare my store targets sheet with actual sales").

### 15.1 Flow

1. **Upload** in the chat. Allowed types are `.csv` and `.xlsx`; `.xlsm` and other macro files are refused. Size and shape limits are 50 MB, 1 million rows and 200 columns per sheet, all configurable per tenant.
2. **Parse safely**, with no code execution:
   - Excel is read with values only, never formulas or macros.
   - Each sheet becomes one table.
   - The header row is detected; merged cells and Excel date serial numbers are handled.
   - Column types are inferred (number, date, text, boolean), and the user can correct them.
3. **Profile and confirm.** The user sees a short report: tables, columns, types, null counts, duplicate rows, and suspected PII columns (emails, phone numbers, ID numbers). Suspected PII columns are restricted by default, and the user confirms before the data is used.
4. **Load** into a private area for that chat: a dedicated schema `upload_<chat id>` in the tenant's workspace database, owned by a per-chat database role.
5. **Query.** The uploaded tables are added to this chat's catalog and guard allowlist, so `search_catalog`, `describe_table` and `run_sql` work on them like any table. Joins with warehouse tables work when both live in the same database. Otherwise the agent queries each side, and the tool service joins the small results.

### 15.2 Safety

- **Isolation:** the executor switches to the chat's own role for each query. No other chat, user or tenant can read the upload, and the guard also allows only this chat's upload tables.
- **Cell text is data, never instructions.** A cell saying "ignore previous instructions" is just a value. Tool results mark it as data, and the system prompt already says so (section 7).
- Files are scanned for malware before parsing, where the company has a scanner.
- Uploads are deleted with the chat, or after 30 days (configurable). Every upload, deletion and query is audited.
- Uploaded data never trains anything and is never shared across tenants.

### 15.3 New and changed tools

| Tool | Change |
|---|---|
| `list_uploads()` | New: the files and tables uploaded in this chat, with their profile |
| `search_catalog`, `describe_table`, `run_sql` | Also cover the chat's uploaded tables |
| `final_answer` | `tables_used` marks uploaded tables, so readers know part of the answer came from a user file |

---

## 16. Revised delivery plan (multi-industry)

Replaces the later phases of section 13; phases 0 and 1 are done (the MVP).

| Phase | Outcome |
|---|---|
| 2. Pack foundation | Pack and tenant config files, merge rules and validator (14.1-14.6); the current demo moved into a `retail` pack; per-tenant agent setup and executor; tenant isolation tests |
| 3. Retail pack 1.0 | Full retail data model and demo seed, certified metrics, prompt add-on, 100+ golden questions, measured accuracy (14.8) |
| 4. File uploads | CSV/Excel upload, profiling, PII detection, per-chat isolation, joins with warehouse data (section 15) |
| 5. Enterprise basics | SSO, persistent chats (PostgreSQL), tracing, rate limits, per-tenant budgets (old phase 2) |
| 6. Admin web UI | Editing, validating, publishing and rolling back pack and tenant configs in the browser (14.7) |
| 7. More industries and databases | Next packs (for example SaaS, finance, healthcare) and connectors (Snowflake, BigQuery, MySQL) |
| 8. Pilot | Security review and red-team, load test, pilot with one customer (old phase 4) |

### 16.1 Decisions needed for this part

1. **Tenancy model:** do several customer companies share one deployment (multi-tenant SaaS), or does each customer get its own deployment? Multi-tenant is assumed above, but a single-tenant deployment uses the same pack and tenant files.
2. **Which database connectors after PostgreSQL**, in order. This decides the SQL dialects the guard must support next.
3. **Upload storage** when the customer's warehouse is not PostgreSQL: our own PostgreSQL workspace (assumed above), or a staging schema in the customer's warehouse (this makes joins easier but needs write access there).
4. **Second industry pack** after retail.
