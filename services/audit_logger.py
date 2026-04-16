# services/audit_logger.py
"""
Centralized audit logger for all AI agent actions.

Writes to data/audit_log.jsonl (JSON Lines  one entry per line).
Used by BOTH agent_runner.py (Freshdesk) and email_agent.py (Gmail).

Features:
  - Log every auto-send, human-review, escalation, auto-close
  - Track sanitizer warnings
  - Weekly rotation (configurable via Config)
  - Thread-safe file writes
"""

import json
import os
import logging
import threading
from datetime import datetime, timezone, timedelta

from config import Config

logger = logging.getLogger(__name__)

# Config-driven paths and rotation
_DATA_DIR       = os.path.join(os.path.dirname(__file__), "..", "data")
AUDIT_FILE      = os.path.join(_DATA_DIR, "audit_log.jsonl")
ROTATION_DAYS   = getattr(Config, "AUDIT_LOG_ROTATION_DAYS", 7)

_write_lock = threading.Lock()


def log_action(
    ticket_id: int | str,
    action: str,
    intent: str = "",
    urgency: int = 0,
    draft: str = "",
    warnings: list[str] = None,
    channel: str = "freshdesk",
    extra: dict = None,
):
    """
    Log an agent action to the audit trail.

    Args:
        ticket_id: Freshdesk ticket ID or Gmail email ID
        action:    auto_send | human_review | escalate | auto_close | manual_send
        intent:    Classified intent label
        urgency:   1/2/3 urgency score
        draft:     The draft text (first 300 chars stored)
        warnings:  Any sanitizer warnings
        channel:   "freshdesk" or "email"
        extra:     Any additional metadata
    """
    entry = {
        "timestamp":     datetime.now(timezone.utc).isoformat(),
        "channel":       channel,
        "ticket_id":     str(ticket_id),
        "action":        action,
        "intent":        intent,
        "urgency":       urgency,
        "draft_length":  len(draft or ""),
        "draft_preview": (draft or "")[:300],
        "warnings":      warnings or [],
        "warning_count": len(warnings or []),
        "blocked":       any(
            w.startswith("BLOCKED:") for w in (warnings or [])
        ),
    }

    if extra:
        entry["extra"] = extra

    try:
        os.makedirs(_DATA_DIR, exist_ok=True)

        # Weekly rotation check
        _maybe_rotate()

        with _write_lock:
            with open(AUDIT_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    except Exception as e:
        # Audit logging should never break the main flow
        logger.error(f"[audit] Failed to write audit log: {e}")


def _maybe_rotate():
    """
    Rotate the audit log file if it's older than ROTATION_DAYS.
    Renames current file to audit_log_YYYYMMDD.jsonl and starts fresh.
    """
    if not os.path.exists(AUDIT_FILE):
        return

    try:
        stat = os.stat(AUDIT_FILE)
        file_age = datetime.now(timezone.utc) - datetime.fromtimestamp(
            stat.st_mtime, tz=timezone.utc
        )

        if file_age > timedelta(days=ROTATION_DAYS):
            date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
            rotated  = os.path.join(
                _DATA_DIR, f"audit_log_{date_str}.jsonl"
            )
            os.rename(AUDIT_FILE, rotated)
            logger.info(f"[audit] Rotated audit log  {rotated}")
    except Exception as e:
        logger.debug(f"[audit] Rotation check failed: {e}")


def get_recent_entries(limit: int = 50) -> list[dict]:
    """
    Read the most recent N entries from the audit log.
    Used by dashboard to display recent agent actions.
    """
    if not os.path.exists(AUDIT_FILE):
        return []

    try:
        with open(AUDIT_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()

        entries = []
        for line in lines[-limit:]:
            try:
                entries.append(json.loads(line.strip()))
            except json.JSONDecodeError:
                continue

        return list(reversed(entries))  # newest first
    except Exception as e:
        logger.error(f"[audit] Failed to read audit log: {e}")
        return []
