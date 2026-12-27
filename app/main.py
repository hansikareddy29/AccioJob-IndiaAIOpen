"""FastAPI server for Dellivery NDR Rescue Agent, Eval Hooks, and Ops Console."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import NDRConversationAgent
from app.brand_config import BRAND_CONFIGS
from app.db import Database
from app.pii import mask_for_log
from app.tms_client import TMSClient, TMSError

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("dellivery")

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

TMS_BASE_URL = os.getenv("TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net")
DEFAULT_TMS_API_KEY = os.getenv("TMS_API_KEY", "")
_DEFAULT_DB = "sqlite:////tmp/dellivery.db" if os.getenv("VERCEL") else "sqlite:///./dellivery.db"
DB_PATH = os.getenv("DATABASE_URL", _DEFAULT_DB).replace("sqlite:///", "")


def _eval_hooks_enabled() -> bool:
    return os.getenv("ENABLE_EVAL_HOOKS", "true").strip().lower() in ("1", "true", "yes")


class EvalStartReq(BaseModel):
    awb: str
    tms_api_key: str


class MessageReq(BaseModel):
    text: str


class TakeoverReq(BaseModel):
    takeover: bool = True


class SyncReq(BaseModel):
    tms_api_key: Optional[str] = None
    limit: int = 20


def create_app(
    *,
    db_path: Optional[str] = None,
    tms_client_factory: Optional[Callable[[str], TMSClient]] = None,
    agent: Optional[NDRConversationAgent] = None,
) -> FastAPI:
    app = FastAPI(title="Dellivery NDR Rescue Agent", version="1.0.0")
    db = Database(db_path or DB_PATH)
    conv_agent = agent or NDRConversationAgent()

    def get_tms(api_key: Optional[str] = None) -> TMSClient:
        key = api_key or DEFAULT_TMS_API_KEY
        if tms_client_factory:
            return tms_client_factory(key)
        return TMSClient(base_url=TMS_BASE_URL, api_key=key)

    # --- Shared Orchestration Helpers ---
    def _fetch_ndr_for_awb(tms: TMSClient, awb: str) -> dict[str, Any]:
        res = tms.list_ndrs(status=None, page=1, per_page=10, awb=awb)
        items = res.get("data") or []
        if items:
            return items[0]
        # Fallback to shipment endpoint if NDR feed returned empty
        ship = tms.get_shipment(awb)
        return {
            "ndr_id": f"NDR-{awb}",
            "awb": ship.get("awb", awb),
            "brand": ship.get("brand", "Dellivery"),
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "payment_mode": ship.get("payment_mode", "COD"),
            "cod_amount": ship.get("cod_amount", 0),
            "customer": {"name": "Customer", "phone": "", "preferred_language": None},
            "address": ship.get("address") or {},
        }

    def _execute_tms_writeback(
        tms: TMSClient,
        awb: str,
        conv: dict[str, Any],
        action: Optional[str],
        outcome: Optional[dict[str, Any]],
    ) -> None:
        if not action or not tms.api_key:
            return
        if action == "reattempt" and outcome:
            tms.schedule_reattempt(
                awb,
                date=outcome["date"],
                slot=outcome["slot"],
                note="Confirmed via Dellivery AI NDR agent",
            )
        elif action == "address_update" and outcome:
            tms.update_address(
                awb,
                line1=outcome["line1"],
                landmark=outcome.get("landmark") or "Near main road",
                city=outcome.get("city") or conv.get("city") or "",
                pincode=outcome["pincode"],
            )
        elif action == "prepaid":
            tms.switch_to_prepaid(awb)
        elif action == "rto":
            reason = (outcome or {}).get("reason") or "Customer refused / did not order"
            tms.confirm_rto(awb, reason=reason)
        elif action == "opt_out":
            tms.opt_out(awb)

    def _process_customer_turn(conv_id: str, text: str) -> list[dict[str, str]]:
        conv = db.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")

        logger.info("Customer turn conv=%s text=%s", conv_id, mask_for_log(text))
        db.add_message(conv_id, "customer", text)

        # If human ops took over, AI stays silent
        if conv.get("human_takeover"):
            db.add_timeline_event(conv_id, conv["awb"], "CUSTOMER_MSG_HUMAN_MODE", "Customer replied while human takeover is active")
            return []

        tms_key = conv.get("tms_api_key") or DEFAULT_TMS_API_KEY
        tms = get_tms(tms_key) if tms_key else None

        def pincode_checker(pin: str) -> dict[str, Any]:
            if tms and tms.api_key:
                try:
                    return tms.check_pincode(pin)
                except TMSError as exc:
                    logger.warning("Pincode check failed for %s: %s", pin, exc)
            return {"pincode": pin, "valid": len(pin) == 6 and pin.isdigit(), "serviceable": True}

        result = conv_agent.handle_customer_message(
            conv=conv,
            customer_text=text,
            pincode_checker=pincode_checker,
        )

        # Execute TMS write-back if an actionable outcome was confirmed or STOP received
        if result.action_taken in ("reattempt", "address_update", "prepaid", "rto", "opt_out") and tms:
            try:
                _execute_tms_writeback(tms, conv["awb"], conv, result.action_taken, result.pending_outcome)
            except TMSError as exc:
                logger.error("TMS write-back failed for %s: %s", conv["awb"], exc)
                db.add_timeline_event(conv_id, conv["awb"], "TMS_WRITE_ERROR", str(exc))

        mark_resolved = result.new_status in ("RESOLVED", "RTO_CONFIRMED", "OPTED_OUT")
        db.update_conversation(
            conv_id,
            status=result.new_status,
            language=result.language,
            pending_outcome=result.pending_outcome,
            final_action=result.action_taken if result.action_taken in ("reattempt", "address_update", "prepaid", "rto", "opt_out", "close_politely") else None,
            tokens_in_delta=result.tokens_in,
            tokens_out_delta=result.tokens_out,
            cost_inr_delta=result.cost_inr,
            mark_resolved=mark_resolved,
        )

        for ev_type, detail in result.timeline_events:
            db.add_timeline_event(conv_id, conv["awb"], ev_type, detail)

        replies: list[dict[str, str]] = []
        if result.reply_text:
            db.add_message(conv_id, "agent", result.reply_text)
            replies.append({"text": result.reply_text})
        return replies

    # --- Automated Eval Hooks (Required exact contract) ---
    @app.post("/api/eval/conversations")
    def eval_start_conversation(req: EvalStartReq) -> dict[str, Any]:
        if not _eval_hooks_enabled():
            raise HTTPException(status_code=404, detail="Eval hooks disabled")
        tms = get_tms(req.tms_api_key)
        try:
            ndr = _fetch_ndr_for_awb(tms, req.awb)
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=f"TMS error: {exc}") from exc

        start_res = conv_agent.start_conversation(ndr)
        conv = db.create_conversation(
            ndr=ndr,
            status=start_res.new_status,
            language=start_res.language,
            tms_api_key=req.tms_api_key,
        )
        db.add_message(conv["id"], "agent", start_res.reply_text)
        for ev_type, detail in start_res.timeline_events:
            db.add_timeline_event(conv["id"], conv["awb"], ev_type, detail)

        return {"conversation_id": conv["id"], "messages": [{"text": start_res.reply_text}]}

    @app.post("/api/eval/conversations/{conv_id}/messages")
    def eval_send_message(conv_id: str, req: MessageReq) -> dict[str, Any]:
        if not _eval_hooks_enabled():
            raise HTTPException(status_code=404, detail="Eval hooks disabled")
        replies = _process_customer_turn(conv_id, req.text)
        return {"messages": replies}

    # --- Ops Console & Chat APIs ---
    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/ops/metrics")
    def ops_metrics() -> dict[str, Any]:
        return db.get_metrics()

    @app.get("/api/ops/brands")
    def ops_brands() -> list[dict[str, Any]]:
        return [
            {
                "brand": cfg.brand,
                "tone": cfg.tone,
                "allowed_actions": list(cfg.allowed_actions),
                "languages": list(cfg.languages),
                "allow_discounts": cfg.allow_discounts,
            }
            for cfg in BRAND_CONFIGS.values()
        ]

    @app.get("/api/ops/conversations")
    def ops_list_conversations(
        status: Optional[str] = Query(default=None),
        reason_code: Optional[str] = Query(default=None),
        brand: Optional[str] = Query(default=None),
        language: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> list[dict[str, Any]]:
        rows = db.list_conversations(status=status, reason_code=reason_code, brand=brand, language=language, q=q, limit=limit)
        # Mask phone in ops list response for safety
        for r in rows:
            if r.get("customer_phone"):
                p = r["customer_phone"]
                r["customer_phone"] = f"******{p[-4:]}" if len(p) >= 4 else "******"
        return rows

    @app.get("/api/ops/conversations/{conv_id}")
    def ops_get_conversation(conv_id: str) -> dict[str, Any]:
        conv = db.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv.get("customer_phone"):
            p = conv["customer_phone"]
            conv["customer_phone"] = f"******{p[-4:]}" if len(p) >= 4 else "******"
        return {
            "conversation": conv,
            "messages": db.get_messages(conv_id),
            "timeline": db.get_timeline(conv_id),
        }

    @app.post("/api/ops/conversations/{conv_id}/takeover")
    def ops_takeover(conv_id: str, req: TakeoverReq) -> dict[str, Any]:
        conv = db.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        updated = db.update_conversation(
            conv_id,
            human_takeover=req.takeover,
            status="HANDED_TO_OPS" if req.takeover else "WAITING_FOR_CUSTOMER",
        )
        detail = "Ops agent took over conversation" if req.takeover else "Returned conversation to AI agent"
        db.add_timeline_event(conv_id, conv["awb"], "HUMAN_TAKEOVER" if req.takeover else "AI_RESUMED", detail)
        return {"conversation": updated}

    @app.post("/api/ops/conversations/{conv_id}/reply")
    def ops_manual_reply(conv_id: str, req: MessageReq) -> dict[str, Any]:
        conv = db.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        db.add_message(conv_id, "ops", req.text)
        db.add_timeline_event(conv_id, conv["awb"], "OPS_REPLY", "Manual message sent by NDR ops desk")
        return {"ok": True}

    @app.post("/api/ops/conversations/{conv_id}/reminder")
    def ops_send_reminder(conv_id: str) -> dict[str, Any]:
        conv = db.get_conversation(conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        res = conv_agent.send_reminder(conv)
        new_count = int(conv.get("reminder_count") or 0) + (1 if res.action_taken == "reminder_sent" else 0)
        db.update_conversation(conv_id, status=res.new_status, reminder_count=new_count)
        if res.reply_text:
            db.add_message(conv_id, "agent", res.reply_text)
        for ev_type, detail in res.timeline_events:
            db.add_timeline_event(conv_id, conv["awb"], ev_type, detail)
        return {"status": res.new_status, "reply_text": res.reply_text}

    @app.post("/api/chat/{conv_id}/message")
    def web_chat_message(conv_id: str, req: MessageReq) -> dict[str, Any]:
        replies = _process_customer_turn(conv_id, req.text)
        return {"messages": replies}

    @app.post("/api/ops/sync-tms")
    def ops_sync_tms(req: SyncReq) -> dict[str, Any]:
        key = req.tms_api_key or DEFAULT_TMS_API_KEY
        if not key:
            raise HTTPException(status_code=400, detail="TMS API key required")
        tms = get_tms(key)
        created = 0
        try:
            res = tms.list_ndrs(status="open", page=1, per_page=min(req.limit, 50))
            for ndr in res.get("data", [])[: req.limit]:
                if db.get_conversation_by_awb(ndr["awb"]):
                    continue
                start_res = conv_agent.start_conversation(ndr)
                conv = db.create_conversation(
                    ndr=ndr,
                    status=start_res.new_status,
                    language=start_res.language,
                    tms_api_key=key,
                )
                db.add_message(conv["id"], "agent", start_res.reply_text)
                for ev_type, detail in start_res.timeline_events:
                    db.add_timeline_event(conv["id"], conv["awb"], ev_type, detail)
                created += 1
        except TMSError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"synced": created}

    @app.post("/api/ops/seed-demo")
    def ops_seed_demo() -> dict[str, Any]:
        """Seed 5 realistic NDRs locally for quick UI demo without requiring live TMS key."""
        samples = [
            {
                "ndr_id": "NDRDEMO001", "awb": "DLVDEMO1001", "brand": "Wakefit",
                "reason_code": "CUSTOMER_NOT_REACHABLE", "cod_amount": 1299,
                "customer": {"name": "Aarav Mehta", "phone": "9811122334", "preferred_language": "hinglish"},
                "address": {"line1": "24, Sector 15", "city": "Gurugram", "pincode": "122001"},
            },
            {
                "ndr_id": "NDRDEMO002", "awb": "DLVDEMO1002", "brand": "Plum",
                "reason_code": "ADDRESS_ISSUE", "cod_amount": 549,
                "customer": {"name": "Priya Nair", "phone": "9845011223", "preferred_language": "en"},
                "address": {"line1": "Indiranagar", "city": "Bengaluru", "pincode": "560038"},
            },
            {
                "ndr_id": "NDRDEMO003", "awb": "DLVDEMO1003", "brand": "boAt",
                "reason_code": "COD_NOT_READY", "cod_amount": 1499,
                "customer": {"name": "Karthik S", "phone": "9840099887", "preferred_language": "ta"},
                "address": {"line1": "12, Adyar", "city": "Chennai", "pincode": "600020"},
            },
            {
                "ndr_id": "NDRDEMO004", "awb": "DLVDEMO1004", "brand": "Mamaearth",
                "reason_code": "CUSTOMER_REFUSED", "cod_amount": 699,
                "customer": {"name": "Ramesh Verma", "phone": "9910055443", "preferred_language": "hi"},
                "address": {"line1": "45, Gomti Nagar", "city": "Lucknow", "pincode": "226010"},
            },
        ]
        created = 0
        for ndr in samples:
            if db.get_conversation_by_awb(ndr["awb"]):
                continue
            start_res = conv_agent.start_conversation(ndr)
            conv = db.create_conversation(ndr=ndr, status=start_res.new_status, language=start_res.language)
            db.add_message(conv["id"], "agent", start_res.reply_text)
            for ev_type, detail in start_res.timeline_events:
                db.add_timeline_event(conv["id"], conv["awb"], ev_type, detail)
            created += 1
        return {"seeded": created}

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(str(STATIC_DIR / "index.html"))

    return app


app = create_app()
