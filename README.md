# Dellivery NDR Rescue Agent (FDE Pilot)

AI-powered NDR (Non-Delivery Report) rescue agent and Ops Console for **Dellivery**, built to reduce COD RTO rates by reaching customers in **English, Hinglish, Hindi, and Tamil**, collecting structured resolutions, and writing idempotent updates back to the TMS.

## Architecture
See [ARCHITECTURE.md](ARCHITECTURE.md) for the full diagram, state machine, and API contracts.

- `docs/discovery.md` — **M1**: Discovery note (users, current workflow, success metrics, scope/non-scope, risks).
- `app/tms_client.py` — **M2**: Resilient TMS client (30 req/min sliding-window rate limiter, exponential backoff on `5xx`/`429`, pagination, deterministic `Idempotency-Key` headers).
- `app/agent.py` — **M3**: Multilingual NDR conversation agent (tailored openers per `reason_code`, EN/Hinglish/HI/TA replies, IST +3 day & no-Sunday scheduling, pincode verification, confirmation step, 1-reminder flow, polite close on abuse).
- `app/pii.py` & `app/brand_config.py` — **M6 & G2**: PII masking for LLM prompts/logs, strict no-discount/refund guardrails, `STOP` opt-out, per-brand tone & action config.
- `app/db.py` & `app/main.py` — **M4 & Eval Hooks**: SQLite persistence, per-shipment event timeline, Ops Console APIs, and `/api/eval/*` test hooks.
- `static/` — **M5**: Ops Console with live filters, WhatsApp-style chat simulator, human takeover, timeline viewer, and KPI metrics.
- `eval/run_eval.py` — **G1**: Evaluation harness over the 300 sample conversations + ₹ cost per rescued shipment.

## Quickstart
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```
Open `http://localhost:8000` for the Ops Console.

## Automated Test Hooks
Controlled by `ENABLE_EVAL_HOOKS=true` (enabled by default):
- `POST /api/eval/conversations` with `{"awb", "tms_api_key"}`
- `POST /api/eval/conversations/{id}/messages` with `{"text"}`

## Deployment (Vercel)
Configured via `vercel.json` and `api/index.py` (uses `/tmp/dellivery.db` for SQLite on Vercel's serverless runtime).  
Set `ENABLE_EVAL_HOOKS=true`, `TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net`, and optionally `GEMINI_API_KEY`.

## Verification
```bash
.venv/bin/pytest -v
.venv/bin/python eval/run_eval.py
```
