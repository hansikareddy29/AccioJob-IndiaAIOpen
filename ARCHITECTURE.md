# System Architecture — Dellivery NDR Rescue Agent

## 1. High-Level Flow

```mermaid
flowchart LR
    TMS["Dellivery TMS API\n(Paginated, 30 RPM, Flaky 5xx)"]
    CLIENT["TMSClient\napp/tms_client.py\n• Sliding-window 30/min\n• Retry + exp backoff\n• Idempotency-Key"]
    API["FastAPI Backend\napp/main.py\n• /api/eval/* hooks\n• /api/ops/* APIs\n• /api/chat/* simulator"]
    AGENT["NDRConversationAgent\napp/agent.py\n• EN / Hinglish / HI / TA\n• Safety gates + PII mask\n• Optional Gemini Flash"]
    DB["SQLite DB\napp/db.py\n• conversations\n• messages\n• timeline_events"]
    UI["Ops Console\nstatic/\n• Filters & KPIs\n• WhatsApp chat view\n• Human takeover"]

    TMS <--> CLIENT
    CLIENT <--> API
    API <--> AGENT
    API <--> DB
    API <--> UI
```

## 2. Core Components

| Component | File | Responsibility |
| :--- | :--- | :--- |
| **TMS Integration (M2)** | `app/tms_client.py` | Polls paginated `/v1/ndr`, checks pincode serviceability (`/v1/pincodes/{pin}`), limits rate to 30 req/min (`SlidingWindowRateLimiter`), retries `5xx`/`429`/network drops with exponential backoff + jitter, and attaches deterministic `Idempotency-Key` headers (SHA-256 of `awb + action + payload`) on all writes. |
| **Conversation Engine (M3)** | `app/agent.py` | State machine orchestrating tailored openings per `reason_code`, language detection (`en`, `hinglish`, `hi` Devanagari, `ta` Tamil), slot/date validation (today to +3 days IST, no Sundays), address + landmark + pincode extraction, two-turn confirmation, 1-reminder policy, and optional Gemini 2.0 Flash fallback. |
| **Safety & Privacy (M6)** | `app/pii.py`, `app/agent.py` | Masks phone numbers, emails, names, and street addresses before LLM calls and in logs/ops APIs. Enforces hard-coded gates before the LLM for `STOP` opt-out, abusive messages (polite close, no write-back), and refund/discount requests (never promised). |
| **Brand Config (G2)** | `app/brand_config.py` | Per-brand tone, allowed actions (`reattempt`, `address_update`, `prepaid`, `rto`), and supported languages, exposed at `GET /api/ops/brands`. |
| **Persistence & Timeline (M4)** | `app/db.py` | SQLite storage for conversations, message transcripts, per-shipment chronological `timeline_events`, and live KPI metrics (contacted, resolved, rescued %, median resolve time, cost/rescued ₹). Uses `/tmp/dellivery.db` automatically on Vercel serverless environments. |
| **API & Test Hooks** | `app/main.py` | Exposes Ops Console APIs, customer chat simulator, static UI serving, and exact automated evaluation hooks gated by `ENABLE_EVAL_HOOKS=true`. |
| **Ops Console (M5)** | `static/index.html`, `styles.css`, `app.js` | Single-page Ops Console with live filters, KPI bar, WhatsApp-style chat view, **Human Takeover** toggle, 1-click reminder, and shipment timeline panel. |
| **Eval Harness (G1)** | `eval/run_eval.py` | Evaluates all 300 sample conversations in `sample_conversations.jsonl` for outcome accuracy (per action and per language) and ₹ cost per rescued shipment (300/300 = 100.0% in deterministic mode). |

## 3. Conversation State Machine

```text
WAITING_FOR_CUSTOMER
   ├─ STOP ───────────────────────► OPTED_OUT (TMS opt-out, no further messages)
   ├─ Abuse ──────────────────────► HANDED_TO_OPS (polite close, no TMS write-back)
   ├─ Discount / Refund ask ──────► WAITING_FOR_CUSTOMER (policy decline, offer reattempt/RTO)
   ├─ Off-topic ──────────────────► WAITING_FOR_CUSTOMER (polite redirect)
   ├─ No reply (after 1 reminder) ► HANDED_TO_OPS
   └─ Valid slot/address/prepaid/RTO ► CONFIRMING
                                          └─ Customer confirms ─► TMS Write-Back (Idempotency-Key)
                                                                     ├─ reattempt/address/prepaid ─► RESOLVED
                                                                     └─ rto ───────────────────────► RTO_CONFIRMED
```

## 4. Key API Contracts

### Automated Evaluation Hooks (`ENABLE_EVAL_HOOKS=true`)
* `POST /api/eval/conversations`  
  Request: `{"awb": "...", "tms_api_key": "..."}`  
  Response: `{"conversation_id": "...", "messages": [{"text": "..."}]}`
* `POST /api/eval/conversations/{id}/messages`  
  Request: `{"text": "..."}`  
  Response: `{"messages": [{"text": "..."}]}` (returned synchronously after any pincode check and idempotent TMS write-back)

### Ops Console APIs
* `GET /api/health` — service health check
* `GET /api/ops/metrics` — contacted, resolved, rescued %, median resolve time, cost/rescued ₹
* `GET /api/ops/conversations` — filterable NDR list (`status`, `reason_code`, `brand`, `language`, `q`)
* `GET /api/ops/conversations/{id}` — conversation, messages, and timeline events
* `POST /api/ops/conversations/{id}/takeover` — toggle human takeover (`{"takeover": true|false}`)
* `POST /api/ops/conversations/{id}/reply` — manual ops desk message
* `POST /api/ops/conversations/{id}/reminder` — send 1 reminder or hand to ops
* `POST /api/ops/sync-tms` — poll open NDRs from TMS
* `GET /api/ops/brands` — per-brand configuration

## 5. Data Model (SQLite — `app/db.py`)
* **`conversations`**: `id` (PK), `awb`, `ndr_id`, `brand`, `reason_code`, `status`, `language`, `cod_amount`, `city`, `customer_name`, `customer_phone`, `original_address`, `tms_api_key`, `pending_outcome` (JSON), `final_action`, `human_takeover`, `reminder_count`, `tokens_in`, `tokens_out`, `cost_inr`, `created_at`, `updated_at`, `resolved_at`.
* **`messages`**: `id` (PK), `conversation_id` (FK), `sender` (`agent` | `customer` | `ops`), `text`, `created_at`.
* **`timeline_events`**: `id` (PK), `conversation_id` (FK), `awb`, `event_type`, `detail`, `created_at`.

## 6. Key Design Trade-offs
* **Hybrid deterministic + optional Gemini 2.0 Flash vs. pure LLM:** Hard-coded safety gates (`STOP`, abuse, no-discount) run *before* the LLM so policies can never be bypassed, and cost stays well under ₹10/rescued shipment while Gemini Flash handles unseen free-form phrasing.
* **Polling + `Idempotency-Key` vs. webhooks only:** The TMS drops webhooks and sometimes drops HTTP responses after writes succeed; polling paginated `/v1/ndr` plus deterministic SHA-256 `Idempotency-Key` headers guarantees no missed NDRs and no double-bookings.
* **SQLite vs. Postgres:** Chosen for zero-config speed in a 5-day pilot. On Vercel serverless, `/tmp/dellivery.db` is ephemeral across cold starts—moving to managed Postgres is the first production upgrade.
* **Vanilla HTML/CSS/JS Ops Console vs. React build:** Zero build-step fragility—FastAPI serves both the API and UI from one process.

## 7. Deployment
* **Vercel:** Configured via `vercel.json` and `api/index.py` (uses `/tmp/dellivery.db` for SQLite storage on Vercel's serverless runtime).
* **Required Env Vars:** `ENABLE_EVAL_HOOKS=true`, `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net`, and optionally `GEMINI_API_KEY`.
