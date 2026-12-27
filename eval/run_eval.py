"""Eval harness (G1): runs the 300 sample conversations and reports outcome accuracy & INR cost."""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.agent import NDRConversationAgent  # noqa: E402

DEFAULT_DATASET = (
    REPO_ROOT.parent.parent / "1797841775583-dellivery_pack_v1.1" / "sample_conversations.jsonl"
)


def _mock_pincode_checker(pin: str) -> dict[str, Any]:
    return {"pincode": pin, "valid": len(pin) == 6 and pin.isdigit(), "serviceable": pin != "999999"}


def evaluate(dataset_path: Path = DEFAULT_DATASET) -> dict[str, Any]:
    agent = NDRConversationAgent()
    total = 0
    passed = 0
    per_action: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [pass, total]
    per_lang: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    failures: list[dict[str, Any]] = []
    total_cost_inr = 0.0
    rescued = 0

    with dataset_path.open("r", encoding="utf-8") as f:
        for line in f:
            row = json.loads(line)
            total += 1
            gold = row["gold"]
            expected_action = gold["action"]
            lang = row["language"]

            ndr = {
                "ndr_id": f"NDR-{row['conversation_id']}",
                "awb": f"AWB-{row['conversation_id']}",
                "brand": row["brand"],
                "reason_code": row["reason_code"],
                "cod_amount": 599,
                "customer": {"name": "Test User", "phone": "9876543210", "preferred_language": lang if lang != "hinglish" else None},
                "address": {"line1": "Old Addr", "city": row["city"], "pincode": "110001"},
            }
            start = agent.start_conversation(ndr)
            conv: dict[str, Any] = {
                "awb": ndr["awb"],
                "brand": ndr["brand"],
                "reason_code": ndr["reason_code"],
                "city": row["city"],
                "cod_amount": 599,
                "status": start.new_status,
                "language": start.language,
                "pending_outcome": None,
                "reminder_count": 0,
            }

            turns = row["customer_turns"]
            last_result = start
            if not turns:
                # Simulate 1 reminder, then hand to ops
                r1 = agent.send_reminder(conv)
                conv["reminder_count"] = 1
                r2 = agent.send_reminder(conv)
                last_result = r2
            else:
                for turn in turns:
                    last_result = agent.handle_customer_message(
                        conv=conv,
                        customer_text=turn,
                        pincode_checker=_mock_pincode_checker,
                    )
                    conv["status"] = last_result.new_status
                    conv["language"] = last_result.language
                    conv["pending_outcome"] = last_result.pending_outcome
                    total_cost_inr += last_result.cost_inr

            actual_action = last_result.action_taken
            ok = actual_action == expected_action

            if ok and expected_action == "reattempt":
                po = last_result.pending_outcome or {}
                ok = po.get("slot") == gold.get("slot")
            elif ok and expected_action == "address_update":
                po = last_result.pending_outcome or {}
                ok = po.get("pincode") == gold.get("pincode")

            per_action[expected_action][1] += 1
            per_lang[lang][1] += 1
            if ok:
                passed += 1
                per_action[expected_action][0] += 1
                per_lang[lang][0] += 1
                if expected_action in ("reattempt", "address_update", "prepaid"):
                    rescued += 1
            else:
                failures.append(
                    {
                        "id": row["conversation_id"],
                        "lang": lang,
                        "expected": gold,
                        "actual_action": actual_action,
                        "pending": last_result.pending_outcome,
                    }
                )

    accuracy = (passed / total * 100.0) if total else 0.0
    cost_per_rescued = (total_cost_inr / rescued) if rescued else 0.0
    return {
        "total": total,
        "passed": passed,
        "accuracy_pct": round(accuracy, 2),
        "rescued": rescued,
        "total_cost_inr": round(total_cost_inr, 4),
        "cost_per_rescued_inr": round(cost_per_rescued, 4),
        "per_action": {k: {"passed": v[0], "total": v[1]} for k, v in sorted(per_action.items())},
        "per_language": {k: {"passed": v[0], "total": v[1]} for k, v in sorted(per_lang.items())},
        "sample_failures": failures[:5],
    }


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DATASET
    report = evaluate(path)
    print(json.dumps(report, indent=2, ensure_ascii=False))
