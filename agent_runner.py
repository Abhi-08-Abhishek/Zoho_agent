"""
agent_runner.py

Per-ticket orchestrator. Called for each new ticket  either from
the cron runner or from the /webhook/ticket-created endpoint.

Flow per ticket:
  1. Fetch full ticket from Freshdesk
  2. AI classify (intent, urgency, draft reply)
  3. Route decision (router.py)
  4. Act on the decision:
     - auto_send     send reply via Freshdesk API
     - human_review  save draft, add private note, tag ticket
     - escalate      ping Slack immediately + save for review
     - auto_close    close ticket (system email)
  5. Log action as private note on the ticket

Does NOT duplicate any logic from:
  - ai_service.py           (AI brain)
  - freshdesk_services.py   (Freshdesk API)
  - router.py               (decision logic)
  - freshdesk_unassigned_summary.py (cron notifications)
"""

import logging
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

from services.freshdesk_services import FreshdeskService
from services.ai_service import AIService
from services.response_sanitizer import sanitize_reply, draft_quality_score
from services.audit_logger import log_action
from workflows.router import route, ACTION_AUTO_SEND, ACTION_HUMAN_REVIEW, ACTION_ESCALATE, ACTION_AUTO_CLOSE

logger = logging.getLogger(__name__)

#  Slack helpers 

def _slack_post(text: str, channel: str) -> bool:
    """Post a plain message to a Slack channel."""
    import requests
    token = os.getenv("SLACK_BOT_TOKEN", "")
    if not token or not channel:
        return False
    try:
        resp = requests.post(
            "https://slack.com/api/chat.postMessage",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"channel": channel, "text": text, "mrkdwn": True},
            timeout=10,
        )
        return resp.json().get("ok", False)
    except Exception as e:
        logger.error(f"Slack post failed: {e}")
        return False


def _escalation_message(ticket: dict, routing: dict) -> str:
    """Build the urgent Slack escalation ping."""
    domain    = os.getenv("FRESHDESK_DOMAIN", "")
    ticket_id = ticket.get("id", "")
    link      = f"https://{domain}/a/tickets/{ticket_id}"
    name      = ticket.get("requester_name", "Unknown")
    subject   = ticket.get("subject", "(no subject)")
    reason    = routing.get("reason", "")
    intent    = routing.get("intent", "").replace("_", " ").title()
    urgency   = routing.get("urgency", 1)

    urgency_label = {1: "Low", 2: "Medium", 3: "URGENT"}.get(urgency, "Unknown")

    return (
        f" *ESCALATION  Action Required Now*\n"
        f"\n"
        f"*Ticket:*  <{link}|#{ticket_id}>\n"
        f"*From:*    {name}\n"
        f"*Subject:* {subject[:80]}\n"
        f"*Intent:*  {intent}  |  *Urgency:* {urgency_label}\n"
        f"*Reason:*  {reason}\n"
        f"\n"
        f"_A draft reply has been prepared. Open the ticket to review and send._"
    )


def _private_note_text(routing: dict, action_taken: str) -> str:
    """Build the private note logged on the ticket after agent_runner acts."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"[AI Agent  {now}]\n"
        f"Intent:  {routing.get('intent', '?')}\n"
        f"Urgency: {routing.get('urgency', '?')}\n"
        f"Decision: {routing.get('action', '?').upper()}\n"
        f"Reason:  {routing.get('reason', '?')}\n"
        f"Action taken: {action_taken}"
    )


#  Main entry point 

def run(ticket_id: int) -> dict:
    """
    Process a single ticket through the full agent pipeline.

    Args:
        ticket_id: Freshdesk ticket ID (int)

    Returns:
        {
            "ticket_id": int,
            "action":    str,    what was decided
            "done":      bool,   True if fully handled, False if needs human
            "error":     str | None
        }
    """
    fd    = FreshdeskService()
    fd_ai = AIService()

    ESCALATE_CHANNEL = os.getenv("AUTO_NOTIFICATION_SLACK_CHANNEL", "")

    #  Step 1: Fetch ticket 
    try:
        ticket = fd.get_full_ticket_thread(ticket_id)
        if not ticket:
            logger.warning(f"[agent_runner] Ticket #{ticket_id} not found")
            return {"ticket_id": ticket_id, "action": "not_found", "done": False, "error": "Ticket not found"}
    except Exception as e:
        logger.error(f"[agent_runner] Fetch error for #{ticket_id}: {e}")
        return {"ticket_id": ticket_id, "action": "error", "done": False, "error": str(e)}

    subject = ticket.get("subject", "")
    logger.info(f"[agent_runner] Processing ticket #{ticket_id}: {subject[:60]}")

    #  Step 2: AI classify 
    try:
        ai_result = fd_ai.classify_ticket(ticket)
    except Exception as e:
        logger.error(f"[agent_runner] AI classify error for #{ticket_id}: {e}")
        # Fail safe  if AI fails, send for human review with empty draft
        ai_result = {
            "intent": "general_inquiry",
            "urgency_score": 2,
            "urgency_label": "medium",
            "summary": "(AI classification failed)",
            "suggested_reply": "",
        }

    #  Step 3: Route 
    routing = route(ticket, ai_result)
    action  = routing["action"]
    draft   = routing["draft"]

    logger.info(f"[agent_runner] #{ticket_id}  {action.upper()} ({routing['reason']})")

    #  Step 4: Act on decision 
    action_taken = "No action taken"
    sanitizer_warnings: list[str] = []

    if action == ACTION_AUTO_CLOSE:
        # System email  close without reply
        fd.close_ticket(ticket_id)
        fd.update_ticket_tags(ticket_id, ["ai-auto-closed"])
        action_taken = "Ticket closed automatically (system/automated email)"

    elif action == ACTION_AUTO_SEND:
        # AUTO_SEND is disabled  human-in-the-loop policy requires agent to review
        # and click Send from the dashboard. Route to human review with sanitized draft.
        if draft:
            cleaned_draft, sanitizer_warnings = sanitize_reply(
                draft, ticket_id=ticket_id, context="freshdesk"
            )
            fd.update_ticket_tags(ticket_id, ["ai-human-review"])
            action_taken = "AI draft ready  awaiting human review before sending"
        else:
            fd.update_ticket_tags(ticket_id, ["ai-human-review"])
            action_taken = "No draft available  queued for human review"

    elif action == ACTION_ESCALATE:
        # Urgent  ping Slack immediately, then queue for human
        escalation_msg = _escalation_message(ticket, routing)
        _slack_post(escalation_msg, ESCALATE_CHANNEL)
        fd.update_ticket_tags(ticket_id, ["ai-escalated", "ai-human-review"])
        action_taken = "Escalation Slack alert sent  awaiting human review"

    elif action == ACTION_HUMAN_REVIEW:
        # Queue for human  just tag and add note
        fd.update_ticket_tags(ticket_id, ["ai-human-review"])
        action_taken = "Queued for human review  AI draft available in dashboard"

    #  Step 5: Log private note 
    note = _private_note_text(routing, action_taken)
    fd.add_private_note(ticket_id, note)

    #  Step 6: Draft quality score (stored for dashboard visibility) 
    quality = draft_quality_score(
        draft=draft,
        warnings=sanitizer_warnings,
        confidence=ai_result.get("confidence", "medium"),
    )
    logger.info(f"[agent_runner] #{ticket_id} draft quality={quality['score']} words={quality['word_count']}")

    #  Step 7: Audit log 
    log_action(
        ticket_id=ticket_id,
        action=action,
        intent=routing.get("intent", ""),
        urgency=routing.get("urgency", 0),
        draft=draft,
        warnings=sanitizer_warnings,
        channel="freshdesk",
    )

    return {
        "ticket_id":     ticket_id,
        "action":        action,
        "done":          action in (ACTION_AUTO_SEND, ACTION_AUTO_CLOSE),
        "draft_quality": quality,
        "error":         None,
    }


def run_batch(ticket_ids: list[int]) -> list[dict]:
    """
    Process multiple tickets. Used by cron or webhook batches.
    Each ticket is independent  one failure doesn't stop others.
    """
    results = []
    for tid in ticket_ids:
        try:
            result = run(tid)
            results.append(result)
        except Exception as e:
            logger.error(f"[agent_runner] Unexpected error for #{tid}: {e}")
            results.append({"ticket_id": tid, "action": "error", "done": False, "error": str(e)})
    return results
