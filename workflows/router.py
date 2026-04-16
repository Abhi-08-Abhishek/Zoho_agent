"""
workflows/router.py

Decision engine  takes classify_ticket() result and returns
exactly what the agent_runner should do next.

RULES (no hardcoded strings  all from constants below):
  - auto_send   : safe to reply automatically, no human needed
  - human_review: draft created, agent must approve before sending
  - escalate    : urgent, ping Slack immediately + human_review
  - auto_close  : system/automated email, close without reply

Called by: agent_runner.py
Uses:      output of freshdesk_ai_service.classify_ticket()
Does NOT:  call any API, touch Freshdesk, or send anything itself
"""

import logging
import re
from services.data_utils import safe_str, safe_lower, safe_split

logger = logging.getLogger(__name__)

#  Intent constants  must match ai_service INTENT_LABELS 
INTENT_BILLING          = "billing"
INTENT_REFUND           = "refund"
INTENT_SHIPPING         = "shipping"
INTENT_ORDER_STATUS     = "order_status"
INTENT_RETURN_EXCHANGE  = "return_exchange"
INTENT_PRODUCT_QUESTION = "product_question"
INTENT_SIZING           = "sizing"
INTENT_CANCELLATION     = "cancellation"
INTENT_ACCOUNT          = "account"
INTENT_BUG              = "bug"
INTENT_TECH_SUPPORT     = "technical_support"
INTENT_COMPLAINT        = "complaint"
INTENT_GENERAL_INQUIRY  = "general_inquiry"
INTENT_OTHER            = "other"

#  Actions 
ACTION_AUTO_SEND    = "auto_send"
ACTION_HUMAN_REVIEW = "human_review"
ACTION_ESCALATE     = "escalate"
ACTION_AUTO_CLOSE   = "auto_close"

#  System email detection patterns 
# These are automated/transactional emails  no human reply needed
_SYSTEM_SENDER_DOMAINS = {
    "paypal.com", "paypal.com.hk",
    "shopify.com", "shopifyemail.com", "mail.shopify.com",
    "etsy.com", "mail.etsy.com",
    "ebay.com",
    "stripe.com",
    "afterpay.com", "sezzle.com", "klarna.com", "affirm.com",
    "fedex.com", "ups.com", "usps.com", "dhl.com",
    "hubstaff.com",
    "noreply.github.com",
}

_SYSTEM_SUBJECT_PATTERNS = [
    r"^your (order|payment|receipt|invoice|shipment)",
    r"^(order|payment) (confirmed|received|processed|shipped)",
    r"^we.re making (some )?changes",
    r"^your chat data sign.in",
    r"^new (guest|customer) (request|message)",       # Freshdesk chat auto-tickets
    r"\[the dress outlet\] live chat escalation",     # Internal chat escalation copies
    r"you made a sale on etsy",
    r"^re: message from the dress outlet \d+ oos",    # Outbound copy / OOS auto-reply
]

_COMPILED_SUBJECT_PATTERNS = [
    re.compile(p, re.IGNORECASE) for p in _SYSTEM_SUBJECT_PATTERNS
]


def is_system_email(ticket: dict) -> bool:
    """
    Return True if this ticket is an automated/system email
    that does NOT need a human reply.

    Checks: sender domain + subject line patterns.
    """
    subject = safe_str(ticket.get("subject"))
    email   = safe_lower(ticket.get("requester_email"))

    # Domain check
    domain = safe_split(email, "@", 1).lstrip(".")
    if domain in _SYSTEM_SENDER_DOMAINS:
        logger.info(f"[router] system email detected  domain: {domain}")
        return True

    # Subject pattern check
    for pattern in _COMPILED_SUBJECT_PATTERNS:
        if pattern.search(subject):
            logger.info(f"[router] system email detected  subject: {subject[:60]}")
            return True

    return False


def route(ticket: dict, ai_result: dict) -> dict:
    """
    Main routing function.

    Args:
        ticket:    Parsed ticket dict from FreshdeskService
        ai_result: Output of FreshdeskAIService.classify_ticket()
                   Keys: intent, urgency_score (1/2/3), urgency_label,
                         summary, suggested_reply

    Returns:
        {
            "action":  str,    auto_send | human_review | escalate | auto_close
            "reason":  str,    human-readable explanation for logging/Slack
            "intent":  str,    from ai_result
            "urgency": int,    1 / 2 / 3
            "draft":   str,    suggested reply (may be empty for auto_close)
        }
    """
    #  Input Sanitization 
    # Ensure all AI inputs are clean strings
    intent     = safe_lower(ai_result.get("intent") or INTENT_GENERAL_INQUIRY)
    urgency    = int(ai_result.get("urgency_score") or 1)
    draft      = safe_str(ai_result.get("suggested_reply"))
    summary    = safe_str(ai_result.get("summary"))
    confidence = safe_lower(ai_result.get("confidence") or "medium")

    #  Step 0: Confidence gate  low confidence  always human 
    if confidence == "low":
        return _result(
            ACTION_HUMAN_REVIEW,
            f"Low confidence AI classification  needs human review",
            intent, urgency, draft,
        )

    #  Step 1: System email check  run BEFORE any AI routing 
    if is_system_email(ticket):
        return _result(ACTION_AUTO_CLOSE, "Automated/system email  no reply needed", intent, urgency, "")

    #  Step 2: Route by intent + urgency 

    # CANCELLATION  always human — agent must verify order status before any action
    if intent == INTENT_CANCELLATION:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent cancellation  event deadline or payment issue", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Cancellation request  agent must verify order status before acting", intent, urgency, draft)

    # REFUND  always human, money involved
    if intent == INTENT_REFUND:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent refund  escalate immediately", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Refund request  requires agent approval", intent, urgency, draft)

    # BILLING / PAYMENT  always human, billing dispute
    if intent == INTENT_BILLING:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent billing failure  escalate immediately", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Billing issue  requires agent review", intent, urgency, draft)

    # COMPLAINT / ESCALATION
    if intent == INTENT_COMPLAINT:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent complaint  customer angry/threatening  escalate now", intent, urgency, draft)
        if urgency == 2:
            return _result(ACTION_HUMAN_REVIEW, "Complaint  agent must handle personally (medium urgency)", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Complaint  agent should handle personally", intent, urgency, draft)

    # RETURN / EXCHANGE  always human — eligibility decision needs agent confirmation
    if intent == INTENT_RETURN_EXCHANGE:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent return/exchange  event deadline detected", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Return/exchange  AI draft ready, awaiting human review", intent, urgency, draft)

    # SHIPPING / DELAY / DAMAGE  always human
    if intent == INTENT_SHIPPING:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Critical shipping  lost/damaged/event deadline  escalate", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Shipping  AI draft ready, awaiting human review", intent, urgency, draft)

    # SIZING  always human
    if intent == INTENT_SIZING:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Sizing urgent  event in <7 days", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Sizing  AI draft ready, awaiting human review", intent, urgency, draft)

    # ORDER STATUS  always human
    if intent == INTENT_ORDER_STATUS:
        return _result(ACTION_HUMAN_REVIEW, "Order status  AI draft ready, awaiting human review", intent, urgency, draft)

    # PRODUCT QUESTION  always human
    if intent == INTENT_PRODUCT_QUESTION:
        return _result(ACTION_HUMAN_REVIEW, "Product question  AI draft ready, awaiting human review", intent, urgency, draft)

    # GENERAL INQUIRY  always human
    if intent == INTENT_GENERAL_INQUIRY:
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent general inquiry", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "General inquiry  AI draft ready, awaiting human review", intent, urgency, draft)

    # BUG / TECH SUPPORT  human review (agent needs technical context)
    if intent in (INTENT_BUG, INTENT_TECH_SUPPORT):
        if urgency == 3:
            return _result(ACTION_ESCALATE, "Urgent technical/bug report  escalate to tech team", intent, urgency, draft)
        return _result(ACTION_HUMAN_REVIEW, "Bug/tech support  requires human technical review", intent, urgency, draft)

    #  Default: unknown intent  human review 
    return _result(ACTION_HUMAN_REVIEW, f"Unknown intent '{intent}'  defaulting to human review", intent, urgency, draft)


def _result(action: str, reason: str, intent: str, urgency: int, draft: str) -> dict:
    """Build a clean routing result dict."""
    logger.info(f"[router] {action.upper()} | intent={intent} | urgency={urgency} | {reason}")
    return {
        "action":  action,
        "reason":  reason,
        "intent":  intent,
        "urgency": urgency,
        "draft":   draft,
    }
