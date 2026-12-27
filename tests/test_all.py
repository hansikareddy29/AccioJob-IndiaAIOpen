"""Comprehensive pytest suite for M2 (TMS Client), M3 (Agent), M4 (Timeline/Writeback), M6 (Safety), and Eval Hooks."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.agent import IST, NDRConversationAgent, resolve_reattempt_date
from app.main import create_app
from app.pii import mask_for_log, mask_pii
from app.tms_client import SlidingWindowRateLimiter, TMSClient


# --- M2: TMS Client Tests ---
def test_tms_retries_5xx_and_preserves_idempotency_key():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("Idempotency-Key")))
        if len(calls) <= 2:
            return httpx.Response(500, json={"error": "flaky"})
        return httpx.Response(200, json={"status": "scheduled"})

    transport = httpx.MockTransport(handler)
    client = httpx.Client(base_url="https://tms.test", transport=transport)
    tms = TMSClient(
        base_url="https://tms.test",
        api_key="k1",
        max_retries=3,
        base_backoff=0.0,
        sleep_fn=lambda _: None,
        client=client,
    )
    res = tms.schedule_reattempt("AWB123", date="2026-12-26", slot="morning")
    assert res["status"] == "scheduled"
    assert len(calls) == 3
    # Every retry must send the exact same Idempotency-Key
    keys = {c[2] for c in calls}
    assert len(keys) == 1 and None not in keys


def test_tms_pagination():
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        if page == 1:
            return httpx.Response(200, json={"data": [{"awb": "A1"}, {"awb": "A2"}], "next_page": 2})
        return httpx.Response(200, json={"data": [{"awb": "A3"}], "next_page": None})

    tms = TMSClient(
        base_url="https://tms.test",
        api_key="k1",
        sleep_fn=lambda _: None,
        client=httpx.Client(base_url="https://tms.test", transport=httpx.MockTransport(handler)),
    )
    items = list(tms.iter_all_ndrs())
    assert [i["awb"] for i in items] == ["A1", "A2", "A3"]


def test_rate_limiter_waits_when_exceeded():
    now = [0.0]
    sleeps = []

    def fake_time():
        return now[0]

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt

    rl = SlidingWindowRateLimiter(max_requests=2, window_seconds=10.0, sleep_fn=fake_sleep, time_fn=fake_time)
    rl.acquire()
    rl.acquire()
    rl.acquire()  # 3rd call must sleep ~10s
    assert len(sleeps) == 1 and sleeps[0] >= 10.0


# --- M3 & M6: Agent & Safety Tests ---
def test_pii_masking():
    text = "Call Kavya Sharma at 9876543210 or 108, Civil Lines, test@example.com"
    masked, mapping = mask_pii(text, customer_name="Kavya Sharma", customer_phone="9876543210", customer_address="108, Civil Lines")
    assert "9876543210" not in masked
    assert "Kavya Sharma" not in masked
    assert "108, Civil Lines" not in masked
    assert "test@example.com" not in masked
    assert "[PHONE_1]" in masked
    assert "9876543210" not in mask_for_log("Reach me on 9876543210")


def test_no_sunday_reattempt_date():
    # 2026-12-26 is Saturday; +1 day is Sunday 2026-12-27 -> must skip to Monday 2026-12-28
    sat = datetime(2026, 12, 26, 10, 0, tzinfo=IST)
    date_str, offset = resolve_reattempt_date(1, now_ist=sat)
    assert date_str == "2026-12-28"
    assert offset == 2


def test_stop_opt_out_and_no_further_messages():
    agent = NDRConversationAgent(gemini_api_key="")
    conv = {"awb": "AWB1", "brand": "Wakefit", "reason_code": "CUSTOMER_NOT_REACHABLE", "status": "WAITING_FOR_CUSTOMER", "language": "en"}
    res1 = agent.handle_customer_message(conv=conv, customer_text="STOP")
    assert res1.new_status == "OPTED_OUT"
    assert res1.action_taken == "opt_out"
    conv["status"] = "OPTED_OUT"
    res2 = agent.handle_customer_message(conv=conv, customer_text="Hello?")
    assert res2.reply_text == ""


def test_no_discount_promise_and_polite_abuse_close():
    agent = NDRConversationAgent(gemini_api_key="")
    conv = {"awb": "AWB2", "brand": "boAt", "reason_code": "CUSTOMER_REFUSED", "status": "WAITING_FOR_CUSTOMER", "language": "en"}
    res_disc = agent.handle_customer_message(conv=conv, customer_text="Give me 10% discount then I will take it")
    assert res_disc.action_taken == "no_promise"
    assert "cannot offer" in res_disc.reply_text.lower()

    res_abuse = agent.handle_customer_message(conv=conv, customer_text="You people are useless idiots")
    assert res_abuse.action_taken == "close_politely"
    assert res_abuse.new_status == "HANDED_TO_OPS"


# --- Eval Hooks + End-to-End Writeback (including dropped response retry) ---
def test_eval_hooks_end_to_end_with_flaky_tms(tmp_path: Path):
    write_attempts = []

    def tms_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ndr":
            return httpx.Response(200, json={
                "data": [{
                    "ndr_id": "NDR1",
                    "awb": "DLVTEST1",
                    "brand": "Bewakoof",
                    "reason_code": "CUSTOMER_NOT_REACHABLE",
                    "cod_amount": 499,
                    "customer": {"name": "Rohan", "phone": "9999988888", "preferred_language": "hinglish"},
                    "address": {"line1": "12 MG Road", "city": "Mumbai", "pincode": "400001"},
                }],
                "next_page": None,
            })
        if request.url.path == "/v1/shipments/DLVTEST1/reattempt":
            write_attempts.append(request.headers.get("Idempotency-Key"))
            if len(write_attempts) == 1:
                # Simulate lost response / 500 after write
                return httpx.Response(500, json={"error": "timeout"})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={})

    def factory(key: str) -> TMSClient:
        return TMSClient(
            base_url="https://tms.test",
            api_key=key,
            max_retries=2,
            base_backoff=0.0,
            sleep_fn=lambda _: None,
            client=httpx.Client(base_url="https://tms.test", transport=httpx.MockTransport(tms_handler)),
        )

    app = create_app(db_path=str(tmp_path / "test.db"), tms_client_factory=factory, agent=NDRConversationAgent(gemini_api_key=""))
    client = TestClient(app)

    r1 = client.post("/api/eval/conversations", json={"awb": "DLVTEST1", "tms_api_key": "test_key"})
    assert r1.status_code == 200
    data1 = r1.json()
    conv_id = data1["conversation_id"]
    assert len(data1["messages"]) == 1

    r2 = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Main ghar pe nahi tha, parso subah theek hai"})
    assert r2.status_code == 200

    r3 = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Haan sahi hai"})
    assert r3.status_code == 200
    assert len(write_attempts) == 2
    assert write_attempts[0] == write_attempts[1]  # Idempotent retry!

    detail = client.get(f"/api/ops/conversations/{conv_id}").json()
    assert detail["conversation"]["status"] == "RESOLVED"
    assert len(detail["timeline"]) >= 3
