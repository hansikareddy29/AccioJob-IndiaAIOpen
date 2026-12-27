# Discovery Note: Dellivery NDR Rescue Pilot

**Author:** Forward Deployed Engineer (5-Day Placement)  
**Client:** Dellivery (Ritu Malhotra, Head of Last-Mile Operations; Fatima, NDR Desk Lead; Karan, TMS Engineering)  

---

## 1. Problem Statement & Business Context
Dellivery ships for ~2,000 D2C brands across India. Roughly **18% of Cash-on-Delivery (COD) shipments** fail on the first delivery attempt, generating a Non-Delivery Report (**NDR**). Every unresolved NDR that becomes a Return-to-Origin (**RTO**) costs the brand **₹150–₹200** in two-way freight. Pilot brands currently experience a **31% RTO rate**, causing churn risk.

---

## 2. Users & Stakeholders
| User | Role in Workflow | Key Need |
| :--- | :--- | :--- |
| **D2C End-Customers** | Recipients of failed COD orders | Fast, frictionless chat resolution in their own language (**English, Hinglish, Hindi script, Tamil**). |
| **Gurugram NDR Ops Desk (40 agents)** | Currently call customers manually from spreadsheets | Live visibility into AI chats, shipment timelines, and one-click **human takeover** for escalations/non-responders. |
| **Head of Last-Mile Ops (Ritu)** | Pilot sponsor | Track RTO reduction, re-attempt success, median resolution time, and **₹ cost per rescued shipment (< ₹10)**. |
| **Couriers / Delivery Partners** | Execute next-day delivery runs | Accurate, single (non-duplicated) TMS updates for new slots, verified addresses, or prepaid conversion. |
| **D2C Brands (10 pilot / 2,000 total)** | Pay for shipping & own customer experience | Lower RTO losses with strict brand guardrails (no unauthorized discounts, refunds, or free-delivery promises). |

---

## 3. Today's Process & Bottlenecks
1. Courier marks first attempt failed in the TMS (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `FUTURE_DELIVERY_REQUESTED`, `CUSTOMER_REFUSED`, `COD_NOT_READY`).
2. Ops desk exports NDRs into a spreadsheet and manually dials customers.
3. **Bottleneck:** The desk reaches only **~35%** of customers—often *after* the courier has already initiated RTO—and struggles with regional language coverage and high manual cost.

---

## 4. Success Metrics (4-Week Pilot Targets)
* **RTO Rate (Pilot Brands):** Reduce from **31% → < 24%**.
* **Re-attempt Delivery Success:** **> 70%** of rescheduled attempts delivered.
* **First Contact SLA:** Reach customer **within 30 minutes** of NDR event.
* **Median Time to Resolve:** **< 2 hours**.
* **Unit Economics:** AI + orchestration cost **< ₹10 per rescued shipment** (vs. ₹150–₹200 saved).
* **Ops Console Visibility:** Real-time tracking of *Contacted*, *Resolved*, *Rescued %*, and *Time to Resolve*.

---

## 5. Scope & Non-Scope
### In Scope (5-Day Pilot Build)
* **TMS Integration:** Paginated polling of `/v1/ndr` (50/page), rate-limited to **30 req/min**, exponential backoff on `5xx`/`429`, and **idempotent write-backs** (`Idempotency-Key` header) for re-attempts, address updates, prepaid switch, RTO, and opt-outs.
* **Multilingual Chat Agent:** Tailored outreach per NDR `reason_code` in **English, Hinglish, Hindi (Devanagari), and Tamil**; collects & confirms structured outcomes:
  * *Re-attempt:* Today to +3 days (IST), **no Sundays**, slots `morning` / `afternoon` / `evening`.
  * *Address update:* House/flat (`line1`), `landmark`, and 6-digit `pincode` validated via `GET /v1/pincodes/{pincode}` before write-back.
  * *Prepaid switch:* Triggers TMS payment-link flow (`POST /v1/shipments/{awb}/payment-mode`).
  * *RTO:* Confirmed refusal / "never ordered" without arguing.
* **Lifecycle & Guardrails:** Exactly **1 reminder** on silence before handing to ops; polite close on abuse (no write-back); immediate `STOP` opt-out; PII masking in LLM prompts/logs; zero refund/discount promises.
* **Ops Console & Timeline:** Live shipment list with filters, WhatsApp-style chat view, per-shipment event timeline, human takeover, and metrics.
* **Eval Harness:** Automated evaluation on 300 sample conversations + ₹ cost/rescued shipment calculation.

### Non-Scope
* Replacing Dellivery's core TMS or courier mobile app.
* Direct payment gateway checkout (handled by TMS payment link).
* Issuing refunds, discounts, or promotional credits.
* Outbound voice calls (future phase / bonus only).

---

## 6. Risks & Mitigations
| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| **TMS drops write responses / 5xx** | Retrying without deduplication double-books couriers (penalties). | Always attach deterministic `Idempotency-Key` headers; verify shipment state on ambiguous failures. |
| **TMS 30 req/min limit & dropped webhooks** | Missed NDRs or `429` throttling. | Poll `/v1/ndr` with token-bucket rate limiting and honor `Retry-After`. |
| **PII leakage to 3rd-party LLMs** | Legal/compliance violation. | Mask phone numbers, street addresses, and customer names before LLM calls and in logs. |
| **Unauthorized brand promises** | Brands bill Dellivery for promised discounts/refunds. | Explicit system prompt guardrails + deterministic output/policy check blocking discount/refund commitments. |
| **Unserviceable pincodes** | Courier fails again on bad updated address. | Enforce `GET /v1/pincodes/{pincode}` check before confirming or writing address updates. |
