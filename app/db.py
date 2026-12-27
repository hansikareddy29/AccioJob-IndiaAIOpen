"""SQLite persistence for conversations, messages, and per-shipment timelines (M4, M5)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Optional


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, db_path: str = "dellivery.db"):
        self.db_path = db_path
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    awb TEXT NOT NULL,
                    ndr_id TEXT,
                    brand TEXT,
                    reason_code TEXT,
                    status TEXT NOT NULL,
                    language TEXT NOT NULL,
                    cod_amount REAL DEFAULT 0,
                    city TEXT,
                    customer_name TEXT,
                    customer_phone TEXT,
                    original_address TEXT,
                    tms_api_key TEXT,
                    pending_outcome TEXT,
                    final_action TEXT,
                    human_takeover INTEGER DEFAULT 0,
                    reminder_count INTEGER DEFAULT 0,
                    tokens_in INTEGER DEFAULT 0,
                    tokens_out INTEGER DEFAULT 0,
                    cost_inr REAL DEFAULT 0.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_conv_awb ON conversations(awb);
                CREATE INDEX IF NOT EXISTS idx_conv_status ON conversations(status);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id);

                CREATE TABLE IF NOT EXISTS timeline_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    awb TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tl_conv ON timeline_events(conversation_id);
                """
            )

    def create_conversation(self, *, ndr: dict[str, Any], status: str, language: str, tms_api_key: Optional[str] = None) -> dict[str, Any]:
        conv_id = str(uuid.uuid4())
        now = _now_iso()
        cust = ndr.get("customer") or {}
        addr = ndr.get("address") or {}
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations (
                    id, awb, ndr_id, brand, reason_code, status, language,
                    cod_amount, city, customer_name, customer_phone, original_address,
                    tms_api_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conv_id,
                    ndr.get("awb", ""),
                    ndr.get("ndr_id", ""),
                    ndr.get("brand", "Dellivery"),
                    ndr.get("reason_code", "CUSTOMER_NOT_REACHABLE"),
                    status,
                    language,
                    float(ndr.get("cod_amount") or 0),
                    addr.get("city", ""),
                    cust.get("name", ""),
                    cust.get("phone", ""),
                    addr.get("line1", ""),
                    tms_api_key or "",
                    now,
                    now,
                ),
            )
        return self.get_conversation(conv_id)  # type: ignore[return-value]

    def get_conversation(self, conv_id: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            return dict(row) if row else None

    def get_conversation_by_awb(self, awb: str) -> Optional[dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE awb = ? ORDER BY created_at DESC LIMIT 1",
                (awb,),
            ).fetchone()
            return dict(row) if row else None

    def list_conversations(
        self,
        *,
        status: Optional[str] = None,
        reason_code: Optional[str] = None,
        brand: Optional[str] = None,
        language: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if reason_code:
            clauses.append("reason_code = ?")
            params.append(reason_code)
        if brand:
            clauses.append("brand = ?")
            params.append(brand)
        if language:
            clauses.append("language = ?")
            params.append(language)
        if q:
            clauses.append("(awb LIKE ? OR brand LIKE ? OR customer_name LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM conversations {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def update_conversation(
        self,
        conv_id: str,
        *,
        status: Optional[str] = None,
        language: Optional[str] = None,
        pending_outcome: Any = ...,
        final_action: Optional[str] = None,
        human_takeover: Optional[bool] = None,
        reminder_count: Optional[int] = None,
        tokens_in_delta: int = 0,
        tokens_out_delta: int = 0,
        cost_inr_delta: float = 0.0,
        mark_resolved: bool = False,
    ) -> Optional[dict[str, Any]]:
        now = _now_iso()
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [now]
        if status is not None:
            updates.append("status = ?")
            params.append(status)
        if language is not None:
            updates.append("language = ?")
            params.append(language)
        if pending_outcome is not ...:
            updates.append("pending_outcome = ?")
            params.append(json.dumps(pending_outcome) if pending_outcome is not None else None)
        if final_action is not None:
            updates.append("final_action = ?")
            params.append(final_action)
        if human_takeover is not None:
            updates.append("human_takeover = ?")
            params.append(1 if human_takeover else 0)
        if reminder_count is not None:
            updates.append("reminder_count = ?")
            params.append(reminder_count)
        if tokens_in_delta:
            updates.append("tokens_in = tokens_in + ?")
            params.append(tokens_in_delta)
        if tokens_out_delta:
            updates.append("tokens_out = tokens_out + ?")
            params.append(tokens_out_delta)
        if cost_inr_delta:
            updates.append("cost_inr = cost_inr + ?")
            params.append(cost_inr_delta)
        if mark_resolved:
            updates.append("resolved_at = ?")
            params.append(now)

        params.append(conv_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE conversations SET {', '.join(updates)} WHERE id = ?", params)
        return self.get_conversation(conv_id)

    def add_message(self, conversation_id: str, sender: str, text: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO messages (conversation_id, sender, text, created_at) VALUES (?, ?, ?, ?)",
                (conversation_id, sender, text, _now_iso()),
            )

    def get_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY id ASC",
                (conversation_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def add_timeline_event(self, conversation_id: str, awb: str, event_type: str, detail: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO timeline_events (conversation_id, awb, event_type, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (conversation_id, awb, event_type, detail, _now_iso()),
            )

    def get_timeline(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM timeline_events WHERE conversation_id = ? ORDER BY id ASC",
                (conversation_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_metrics(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM conversations").fetchall()]

        total = len(rows)
        resolved_statuses = {"RESOLVED", "RTO_CONFIRMED", "OPTED_OUT"}
        rescued_actions = {"reattempt", "address_update", "prepaid"}

        resolved_rows = [r for r in rows if r["status"] in resolved_statuses]
        rescued_rows = [r for r in rows if r["final_action"] in rescued_actions]

        durations_sec: list[float] = []
        for r in resolved_rows:
            if r.get("resolved_at") and r.get("created_at"):
                try:
                    t0 = datetime.fromisoformat(r["created_at"])
                    t1 = datetime.fromisoformat(r["resolved_at"])
                    durations_sec.append(max(0.0, (t1 - t0).total_seconds()))
                except Exception:
                    pass
        durations_sec.sort()
        median_sec = durations_sec[len(durations_sec) // 2] if durations_sec else 0.0
        total_cost = sum(float(r.get("cost_inr") or 0.0) for r in rows)
        cost_per_rescued = (total_cost / len(rescued_rows)) if rescued_rows else 0.0

        return {
            "contacted": total,
            "resolved": len(resolved_rows),
            "rescued": len(rescued_rows),
            "rescued_pct": round((len(rescued_rows) / total * 100.0) if total else 0.0, 1),
            "median_time_to_resolve_sec": round(median_sec, 2),
            "total_cost_inr": round(total_cost, 4),
            "cost_per_rescued_inr": round(cost_per_rescued, 4),
            "rto_confirmed": sum(1 for r in rows if r["status"] == "RTO_CONFIRMED"),
            "opted_out": sum(1 for r in rows if r["status"] == "OPTED_OUT"),
            "handed_to_ops": sum(1 for r in rows if r["status"] == "HANDED_TO_OPS"),
        }
