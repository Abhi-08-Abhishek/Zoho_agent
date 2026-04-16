# agents/email_agent.py
"""
Email Agent - Orchestrates the full email processing pipeline:
1. Fetch unread emails
2. Classify intent
3. Generate draft reply
4. Store in review queue
"""

import json
import os
import logging
from datetime import datetime
from typing import Optional

from services.gmail_service import GmailService
from services.zoho_service import ZohoMailService
from services.freshdesk_services import FreshdeskService
from services.ai_service import AIService
from services.utils import sanitize_salutation_name
from config import Config

logger = logging.getLogger(__name__)

#  QUEUE PERSISTENCE 
_AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE_FILE = os.path.join(_AGENT_DIR, "queue.json")
STATS_FILE = os.path.join(_AGENT_DIR, "stats.json")

def _load_queue() -> dict:
    """Load queue from disk on startup."""
    if os.path.exists(QUEUE_FILE):
        try:
            with open(QUEUE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load queue.json: {e}")
    return {}

def _save_queue():
    """Persist current queue to disk."""
    try:
        with open(QUEUE_FILE, "w", encoding="utf-8") as f:
            json.dump(_email_queue, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Failed to save queue.json: {e}")

#  STATS PERSISTENCE 
def _load_stats() -> dict:
    """Load persistent stats from disk."""
    if os.path.exists(STATS_FILE):
        try:
            with open(STATS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load stats.json: {e}")
    return {"total_sent": 0}

def _save_stats(stats: dict):
    """Persist stats to disk."""
    try:
        with open(STATS_FILE, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2)
    except Exception as e:
        logger.error(f"Failed to save stats.json: {e}")

#  RESTRICTED INTERNAL DOMAINS (never process these) 
RESTRICTED_DOMAINS = Config.INTERNAL_DOMAINS

def _is_restricted_domain(sender_email: str, agent_emails: list[str] = None) -> bool:
    """Return True if the sender's domain is on the internal restricted list or matches the agent's own email."""
    if not sender_email:
        return False
        
    sender_email = sender_email.strip().lower()
    
    # Skip self-emails
    if agent_emails and sender_email in [e.lower() for e in agent_emails if e]:
        return True

    try:
        domain = sender_email.split("@")[-1]
        return domain in RESTRICTED_DOMAINS
    except Exception:
        return False

# Queue  loaded from disk, persisted after every change
_email_queue: dict[str, dict] = _load_queue()


def get_stats() -> dict:
    """Return current stats  pending from live queue + all-time sent from stats file."""
    s = _load_stats()
    pending = sum(
        1 for e in _email_queue.values()
        if not _is_restricted_domain(e.get("sender_email", ""))
    )
    return {
        "total_sent":     s.get("total_sent", 0),
        "pending_review": pending,
    }


def get_queue() -> dict:
    """Get the current email review queue"""
    return _email_queue


def get_email_from_queue(email_id: str) -> Optional[dict]:
    """Get single email from queue by ID"""
    return _email_queue.get(email_id)


def remove_from_queue(email_id: str):
    """Remove email from queue after sending"""
    if email_id in _email_queue:
        del _email_queue[email_id]


def update_draft(email_id: str, new_draft: str):
    """Update the draft text for an email"""
    if email_id in _email_queue:
        _email_queue[email_id]["draft"] = new_draft
        _email_queue[email_id]["last_updated"] = datetime.utcnow().isoformat()


class EmailAgent:
    """
    Main Email Agent that runs the full pipeline.

    Pipeline:
    Email  Read  Classify  Draft  Queue for Review
    """

    def __init__(self):
        # Initialize Gmail
        try:
            self.gmail = GmailService()
            logger.info("EmailAgent: Gmail service initialized")
        except Exception as e:
            logger.error(f"EmailAgent: Failed to initialize Gmail: {e}")
            self.gmail = None

        # Initialize Zoho (Safe fail if no credentials)
        try:
            self.zoho = ZohoMailService()
            if not self.zoho.is_configured:
                logger.warning("EmailAgent: Zoho Mail is NOT configured in .env  skipping Zoho initialization")
                self.zoho = None
            else:
                logger.info("EmailAgent: Zoho Mail service initialized")
        except Exception as e:
            logger.error(f"EmailAgent: Failed to initialize Zoho: {e}")
            self.zoho = None

        self.ai = AIService()
        
        # Initialize Freshdesk for Source of Truth synchronization
        try:
            self.freshdesk = FreshdeskService()
            logger.info("EmailAgent: Freshdesk service initialized for sync")
        except Exception as e:
            logger.error(f"EmailAgent: Failed to initialize Freshdesk: {e}")
            self.freshdesk = None

        # Collect agent's own emails to prevent self-replying
        self.agent_emails = []
        if self.gmail and hasattr(self.gmail, 'account_email'):
            self.agent_emails.append(self.gmail.account_email)
        if self.zoho and hasattr(self.zoho, 'account_email'):
            self.agent_emails.append(self.zoho.account_email)

    def run(self) -> list[dict]:
        """
        Run one cycle of the email agent pipeline for all active providers.
        Returns list of newly queued emails.
        """
        logger.info("Email Agent: Starting pipeline run...")
        newly_queued = []
        all_emails   = []

        # 1. Fetch from Gmail
        if self.gmail:
            gmail_inbox = self.gmail.get_unread_emails(
                max_results=Config.MAX_EMAILS_PER_POLL
            )
            all_emails.extend(gmail_inbox)

        # 2. Fetch from Zoho
        if self.zoho:
            zoho_inbox = self.zoho.get_unread_emails(
                max_results=Config.MAX_EMAILS_PER_POLL
            )
            all_emails.extend(zoho_inbox)

        if not all_emails:
            logger.info("No new emails to process from any provider")
            return []

        # Sort combined list by internal timestamp / received time
        all_emails.sort(key=lambda x: x.get("received_at", ""), reverse=True)

        for email in all_emails:
            try:
                if _is_restricted_domain(email.get("sender_email", ""), agent_emails=self.agent_emails):
                    logger.info(f"Skipping restricted domain or self: {email.get('sender_email')}")
                    continue

                if email["id"] in _email_queue:
                    logger.info(f"Already queued, skipping: {email.get('subject','')[:50]}")
                    continue

                #  Freshdesk Source of Truth Check 
                sender_email = email.get("sender_email", "")
                if self.freshdesk and sender_email:
                    if self.freshdesk.has_active_ticket(sender_email):
                        logger.info(
                            f"[Sync] Skipping email - Active Freshdesk ticket "
                            f"found for {sender_email}"
                        )
                        continue

                result = self._process_email(email)
                if result:
                    newly_queued.append(result)
            except Exception as e:
                logger.error(f"Error processing email {email['id']}: {e}")

        logger.info(f"Email Agent: Queued {len(newly_queued)} new emails for review")
        return newly_queued

    def _process_email(self, email: dict) -> Optional[dict]:
        """
        Process a single email through the full pipeline.
        Returns queued item dict or None on failure.
        """
        email_id = email["id"]

        if email_id in _email_queue:
            return None

        logger.info(f"Processing email: {email['subject'][:50]}")

        #  Pre-process sender name (Salutation Guard) 
        # Centralized professional name validator
        sender_name = sanitize_salutation_name(email.get("sender"))

        # ONE Claude call: classify + draft together (saves API tokens + latency)
        result = self.ai.classify_and_draft_email(
            sender_name=sender_name,
            sender_email=email.get("sender_email", ""),
            subject=email["subject"],
            body=email["body"],
            conversation_history=email.get("conversation_history"),
        )

        queue_item = {
            "id":               email_id,
            "thread_id":        email["thread_id"],
            "subject":          email["subject"],
            "sender":           email["sender"],
            "sender_email":     email["sender_email"],
            "original_body":    email["body"],
            "snippet":          email["snippet"],
            "received_at":      email["received_at"],
            "date":             email["date"],
            "intent":           result["intent"],
            "intent_confidence": result["confidence"],
            "intent_summary":   result["summary"],
            "urgency_score":    result["urgency_score"],   # NEW: for dashboard prioritization
            "urgency_label":    result["urgency_label"],   # NEW: low/medium/urgent
            "draft":            result["draft"],
            "status":           "pending_review",
            "queued_at":        datetime.utcnow().isoformat(),
            "last_updated":     datetime.utcnow().isoformat(),
            "sent_at":          None,
        }

        _email_queue[email_id] = queue_item
        _save_queue()
        logger.info(
            f"Queued email: {email['subject'][:50]} | Intent: {result['intent']}"
        )
        return queue_item

    def send_reply(
        self,
        email_id: str,
        draft_text: str = None,
        attachments: list = None,
    ) -> tuple:
        """
        Send the approved draft reply via the original source provider (Gmail or Zoho).
        Returns (success: bool, message: str)
        """
        queue_item = get_email_from_queue(email_id)
        if not queue_item:
            return False, "Email not found in queue"

        source = queue_item.get("source", "gmail")
        body   = draft_text or queue_item.get("draft", "")

        if source == "zoho":
            if not self.zoho:
                return False, "Zoho Mail service not available"
            result = self.zoho.send_reply(
                to=queue_item["sender_email"],
                subject=queue_item["subject"],
                body=body,
                thread_id=queue_item["thread_id"],
                attachments=attachments or [],
            )
        else:
            # Default to Gmail
            if not self.gmail:
                return False, "Gmail service not available"
            result = self.gmail.send_reply(
                to=queue_item["sender_email"],
                subject=queue_item["subject"],
                body=body,
                thread_id=queue_item["thread_id"],
                attachments=attachments or [],
            )

        if result["success"]:
            # Mark as read on original provider
            if source == "zoho" and self.zoho:
                self.zoho.mark_as_read(email_id)
            elif source == "gmail" and self.gmail:
                self.gmail.mark_as_read(email_id)

            del _email_queue[email_id]
            _save_queue()
            stats = _load_stats()
            stats["total_sent"] = stats.get("total_sent", 0) + 1
            _save_stats(stats)
            logger.info(f"Email {email_id} ({source}) sent, marked read, removed from queue")
            return True, "Reply sent successfully"
        else:
            return False, result.get("error", "Unknown error")

    # 
    # DASHBOARD HELPER METHODS (used by app.py)
    # 

    def get_unread_emails_with_drafts(self) -> list:
        """Return all queue items sorted newest first, excluding restricted domains."""
        items = [
            e for e in _email_queue.values()
            if not _is_restricted_domain(e.get("sender_email", ""), agent_emails=self.agent_emails)
        ]
        items.sort(
            key=lambda x: x.get("internal_ts", 0) or x.get("received_at", ""),
            reverse=True,
        )
        return items

    def get_email_by_id(self, email_id: str) -> Optional[dict]:
        """Fetch queue item by ID."""
        return _email_queue.get(email_id)

    def update_draft(self, email_id: str, new_body: str, attachments=None):
        """Update the stored draft text (attachments saved by path if provided)."""
        if email_id in _email_queue:
            _email_queue[email_id]["draft"]        = new_body
            _email_queue[email_id]["last_updated"] = datetime.utcnow().isoformat()
            if attachments:
                saved      = []
                upload_dir = "uploads"
                os.makedirs(upload_dir, exist_ok=True)
                for f in attachments:
                    if f and f.filename:
                        path = os.path.join(upload_dir, f.filename)
                        f.save(path)
                        saved.append(path)
                _email_queue[email_id]["attachments"] = saved
            _save_queue()

    def regenerate_draft(self, email_id: str) -> str:
        """
        Regenerate draft using stored intent (no extra classify call).
        Uses classify_and_draft_email for ONE Claude call.
        """
        queue_item = _email_queue.get(email_id)
        if not queue_item:
            return ""

        result = self.ai.classify_and_draft_email(
            sender_name=queue_item["sender"],
            sender_email=queue_item.get("sender_email", ""),
            subject=queue_item["subject"],
            body=queue_item["original_body"],
            conversation_history=queue_item.get("conversation_history"),
        )
        new_draft = result["draft"]
        _email_queue[email_id]["draft"]          = new_draft
        _email_queue[email_id]["intent"]         = result["intent"]
        _email_queue[email_id]["urgency_score"]  = result["urgency_score"]
        _email_queue[email_id]["urgency_label"]  = result["urgency_label"]
        _email_queue[email_id]["last_updated"]   = datetime.utcnow().isoformat()
        _save_queue()
        return new_draft

    def fetch_and_process_new_emails(self) -> int:
        """Fetch new emails, process them, return count of newly queued."""
        newly_queued = self.run()
        return len(newly_queued)

    # 
    # F1 + F4  PRODUCT RECOMMENDATIONS
    # 

    def get_recommendations(self, email_id: str) -> list[dict]:
        """
        Feature 1 + Feature 4 (UI button endpoint):
        UI-facing method that calls the unified AIService product recommendations.
        """
        queue_item = _email_queue.get(email_id)
        if not queue_item:
            logger.warning(f"[F1/F4] Email {email_id} not in queue")
            return []

        sender_email = (queue_item.get("sender_email") or "").strip().lower()
        full_text    = (
            (queue_item.get("subject") or "")
            + " "
            + (queue_item.get("original_body") or "")
        )

        return self.ai.get_recommendations_for_email(full_text, sender_email=sender_email)