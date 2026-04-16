"""
services/duplicate_detector.py

Cross-channel duplicate ticket detection for Freshdesk.
Detects when the same customer submits tickets from multiple
platforms (email, WhatsApp/chat, Zoho Mail, portal, phone).

HOW IT WORKS:
  1. For any new/recent ticket, fetch the requester's contact from Freshdesk
  2. The contact has both email + phone (linked across channels)
  3. Search ALL open tickets for that requester_id
  4. If 2+ open tickets found -> flag as duplicate group
  5. Post structured Slack alert with merge/close suggestion

INTEGRATION:
  Called from freshdesk_unassigned_summary.py after fetching tickets.
  Also exposed as a standalone function for the digest agent.

SOURCE CODES (Freshdesk):
  1 = email
  2 = portal
  7 = chat (WhatsApp via Freshchat)
  3 = phone
  9 = feedback_widget
"""

import logging
import os
import sys
import time
import base64
import requests
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))

logger = logging.getLogger(__name__)

# Human-readable source labels
SOURCE_LABELS = {
    1:  ":email: Email",
    2:  ":desktop_computer: Portal",
    3:  ":telephone_receiver: Phone",
    7:  ":whatsapp: WhatsApp",
    9:  ":whatsapp: Widget",
    10: ":outbox_tray: Outbound",
}


class DuplicateDetector:
    """
    Detects duplicate/cross-channel tickets for the same customer.

    Usage:
        detector = DuplicateDetector()
        groups = detector.find_duplicate_groups(tickets)
        # groups = list of lists - each inner list = same customer, multiple tickets
    """

    def __init__(self):
        domain = os.getenv("FRESHDESK_DOMAIN")
        api_key = os.getenv("FRESHDESK_API_KEY")
        if not domain or not api_key:
            raise EnvironmentError("FRESHDESK_DOMAIN and FRESHDESK_API_KEY must be set in .env")

        credentials = base64.b64encode(f"{api_key}:X".encode()).decode()
        self.base_url = f"https://{domain}/api/v2"
        self.domain = domain
        self.headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/json",
        }
        self.session = requests.Session()

    # 
    # PUBLIC: Find all duplicate groups in a ticket list
    # 

    def find_duplicate_groups(self, tickets: list[dict]) -> list[list[dict]]:
        """
        Given a list of tickets, find groups where the same customer
        has multiple open tickets (across any channel).

        Returns:
            List of duplicate groups. Each group is a list of 2+ ticket dicts
            with an added 'source_label' key.

        Example:
            [
                [ticket_53999_email, ticket_54001_whatsapp],  # same customer
                [ticket_54010_email, ticket_54012_email],     # another customer
            ]
        """
        # Group tickets by requester_id
        by_requester: dict[int, list[dict]] = {}
        for t in tickets:
            rid = t.get("requester_id")
            if not rid:
                continue

            # Ensure source_label - works for both parsed (string source)
            # and raw normalized (int source_code) ticket formats
            if not t.get("source_label"):
                src_code = t.get("source_code") or self._source_code(t.get("source", ""))
                t["source_label"] = SOURCE_LABELS.get(src_code, f":white_check_mark: {t.get('source', 'unknown')}")

            # Ensure 'link' - freshdesk_services tickets don't include it
            if not t.get("link"):
                t["link"] = f"https://{self.domain}/a/tickets/{t.get('id')}"

            # Ensure display fields have safe defaults
            t.setdefault("requester_name", "Unknown")
            t.setdefault("requester_email", "")
            t.setdefault("requester_phone", "")

            by_requester.setdefault(rid, []).append(t)

        # Only keep requesters with 2+ tickets (duplicates)
        duplicates = [group for group in by_requester.values() if len(group) >= 2]

        logger.info(f"Duplicate scan: {len(tickets)} tickets -> {len(duplicates)} duplicate group(s) found")
        return duplicates

    def find_duplicates_for_ticket(self, ticket: dict) -> list[dict]:
        """
        For a single new ticket, check if this customer already has
        other open tickets from any channel.

        Returns list of OTHER open tickets for same customer (empty = no duplicate).
        """
        requester_id = ticket.get("requester_id")
        ticket_id = ticket.get("id")
        if not requester_id:
            return []

        open_tickets = self._fetch_open_tickets_for_requester(requester_id)

        # Exclude the ticket itself
        others = [t for t in open_tickets if str(t.get("id")) != str(ticket_id)]

        for t in others:
            src = t.get("source", 0)
            t["source_label"] = SOURCE_LABELS.get(src, f"source:{src}")

        return others

    # 
    # FRESHDESK API: Fetch open tickets for a requester
    # 

    def _fetch_open_tickets_for_requester(self, requester_id: int) -> list[dict]:
        """
        Fetch all open/pending tickets for a specific requester_id.
        Uses Freshdesk search API: requester_id:{id} AND status:2
        """
        try:
            # Search for open + pending tickets for this contact
            query = f'requester_id:{requester_id} AND (status:2 OR status:3)'
            url = f"{self.base_url}/search/tickets"
            params = {"query": f'"{query}"', "page": 1}

            resp = self.session.get(url, headers=self.headers, params=params, timeout=15)

            if resp.status_code == 429:
                retry = int(resp.headers.get("Retry-After", 30))
                logger.warning(f"Rate limited - waiting {retry}s")
                time.sleep(retry)
                resp = self.session.get(url, headers=self.headers, params=params, timeout=15)

            if resp.status_code != 200:
                logger.warning(f"Search failed for requester {requester_id}: {resp.status_code}")
                return []

            data = resp.json()
            tickets = data.get("results", [])

            return [self._normalize(t) for t in tickets]

        except Exception as e:
            logger.error(f"Error fetching tickets for requester {requester_id}: {e}")
            return []

    def _normalize(self, raw: dict) -> dict:
        """Normalize a raw Freshdesk ticket to a flat dict."""
        status_map = {2: "open", 3: "pending", 4: "resolved", 5: "closed"}
        src = raw.get("source", 0)
        return {
            "id": raw.get("id"),
            "subject": raw.get("subject", "(No Subject)"),
            "status": status_map.get(raw.get("status"), "unknown"),
            "status_code": raw.get("status"),
            "source_code": src,
            "source_label": SOURCE_LABELS.get(src, f"source:{src}"),
            "requester_id": raw.get("requester_id"),
            "requester_name": raw.get("requester", {}).get("name", "Unknown") if raw.get("requester") else "Unknown",
            "requester_email": raw.get("requester", {}).get("email", "") if raw.get("requester") else "",
            "requester_phone": raw.get("requester", {}).get("phone", "") if raw.get("requester") else "",
            "created_at": raw.get("created_at", ""),
            "agent_id": raw.get("responder_id"),
            "link": f"https://{self.domain}/a/tickets/{raw.get('id')}",
        }

    def _source_code(self, source_str: str) -> int:
        reverse = {"email": 1, "portal": 2, "phone": 3, "chat": 7, "feedback_widget": 9, "outbound_email": 10}
        return reverse.get(source_str, 0)

    # 
    # SLACK: Build duplicate alert message
    # 

    # 
    # AI DUPLICATE MANAGEMENT
    # 

    def handle_duplicate_group(self, group: list[dict], fd_service) -> list[dict]:
        """
        AI-driven duplicate management for a group of tickets from
        the same customer.

        Flow:
          1. Sort group oldest -> newest
          2. For each pair (oldest vs each newer): ask AI to classify
          3. AI returns: auto_close / keep_both / link_only
          4. Act on decision:
             - auto_close  -> close ticket, add private note, notify customer
             - keep_both   -> add cross-link notes on both tickets
             - link_only   -> add soft note on both tickets
          5. Return list of action results for Slack summary

        Args:
            group:      list of ticket dicts (same customer, 2+ tickets)
            fd_service: FreshdeskService instance for API actions

        Returns:
            list of result dicts:
            {
              "ticket_a": int, "ticket_b": int,
              "action": str, "reason": str, "done": bool
            }
        """
        import sys, os
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from services.ai_service import AIService

        ai      = AIService()
        results = []

        # Sort: oldest first = the ticket to keep
        sorted_group = sorted(group, key=lambda t: t.get("created_at", ""))
        anchor = sorted_group[0]   # oldest = primary ticket

        for newer in sorted_group[1:]:
            a_id = anchor.get("id")
            b_id = newer.get("id")

            logger.info(f"AI classifying duplicate pair: #{a_id} vs #{b_id}")

            try:
                # Fetch full ticket data for better AI context
                ticket_a = fd_service.get_ticket_by_id(a_id, include_conversations=False) or anchor
                ticket_b = fd_service.get_ticket_by_id(b_id, include_conversations=False) or newer

                decision = ai.classify_duplicate_pair(ticket_a, ticket_b)
                action   = decision["action"]
                reason   = decision["reason"]
                note_msg = decision["customer_note"]

                if action == "auto_close":
                    close_id = decision.get("close_id") or b_id
                    keep_id  = decision.get("keep_id")  or a_id

                    # 1. Add private note on ticket being closed
                    fd_service.add_private_note(
                        close_id,
                        f"[AI Duplicate Manager]\n"
                        f"Closed as duplicate of #{keep_id}.\n"
                        f"Reason: {reason}"
                    )

                    # 2. Close the duplicate ticket
                    fd_service.close_ticket(close_id)
                    fd_service.update_ticket_tags(close_id, ["ai-duplicate-closed"])

                    # 3. Add note on kept ticket linking to closed one
                    fd_service.add_private_note(
                        keep_id,
                        f"[AI Duplicate Manager]\n"
                        f"Duplicate ticket #{close_id} was automatically closed.\n"
                        f"Reason: {reason}"
                    )
                    fd_service.update_ticket_tags(keep_id, ["ai-duplicate-kept"])

                    # 4. Notify customer on the kept ticket (if note provided)
                    if note_msg:
                        fd_service.send_reply(
                            ticket_id=keep_id,
                            body=note_msg,
                        )

                    logger.info(f"Duplicate auto-closed: #{close_id} -> kept #{keep_id}")
                    results.append({
                        "ticket_a": keep_id,  "ticket_b": close_id,
                        "action":   "auto_close",
                        "reason":   reason,
                        "done":     True,
                    })

                elif action == "keep_both":
                    # Cross-link both tickets with private notes
                    fd_service.add_private_note(
                        a_id,
                        f"[AI Duplicate Manager]\n"
                        f"Related ticket: #{b_id} (different issue, keeping both).\n"
                        f"Reason: {reason}"
                    )
                    fd_service.add_private_note(
                        b_id,
                        f"[AI Duplicate Manager]\n"
                        f"Related ticket: #{a_id} (different issue, keeping both).\n"
                        f"Reason: {reason}"
                    )
                    fd_service.update_ticket_tags(a_id, ["ai-duplicate-related"])
                    fd_service.update_ticket_tags(b_id, ["ai-duplicate-related"])

                    logger.info(f"Duplicate kept both: #{a_id} and #{b_id}")
                    results.append({
                        "ticket_a": a_id, "ticket_b": b_id,
                        "action":   "keep_both",
                        "reason":   reason,
                        "done":     True,
                    })

                else:  # link_only
                    fd_service.add_private_note(
                        a_id,
                        f"[AI Duplicate Manager]\n"
                        f"Possibly related to #{b_id}.\n"
                        f"Reason: {reason}\nMonitor manually."
                    )
                    fd_service.add_private_note(
                        b_id,
                        f"[AI Duplicate Manager]\n"
                        f"Possibly related to #{a_id}.\n"
                        f"Reason: {reason}\nMonitor manually."
                    )
                    fd_service.update_ticket_tags(a_id, ["ai-duplicate-monitor"])
                    fd_service.update_ticket_tags(b_id, ["ai-duplicate-monitor"])

                    logger.info(f"Duplicate link_only: #{a_id} and #{b_id}")
                    results.append({
                        "ticket_a": a_id, "ticket_b": b_id,
                        "action":   "link_only",
                        "reason":   reason,
                        "done":     True,
                    })

            except Exception as e:
                logger.error(f"handle_duplicate_group failed for #{a_id}/#{b_id}: {e}")
                results.append({
                    "ticket_a": a_id, "ticket_b": b_id,
                    "action":   "error",
                    "reason":   str(e),
                    "done":     False,
                })

        return results

    def build_slack_alert(self, duplicate_groups: list[list[dict]]) -> str:
        """
        Build a Slack message for all duplicate groups found.
        """
        if not duplicate_groups:
            return ""

        lines = [f":warning: *Cross-Channel Duplicate Tickets - {len(duplicate_groups)} Group(s)*\n"]

        for i, group in enumerate(duplicate_groups, 1):
            customer_name = group[0].get("requester_name", "Unknown")
            customer_email = group[0].get("requester_email", "")
            customer_phone = group[0].get("requester_phone", "")

            contact_info = customer_email or customer_phone or f"ID {group[0].get('requester_id')}"

            lines.append(f"*Group {i} - {customer_name}* ({contact_info})")
            lines.append("")

            for t in sorted(group, key=lambda x: x.get("created_at", "")):
                age = self._ticket_age(t.get("created_at", ""))
                lines.append(
                    f"  {t['source_label']}  "
                    f"<{t['link']}|#{t['id']}> - "
                    f"_{t['subject'][:55]}_\n"
                    f"  Status: *{t['status'].upper()}*  |  Created: {age}"
                )

            # Suggest action
            sorted_group = sorted(group, key=lambda x: x.get("created_at", ""))
            oldest = sorted_group[0]
            newest = sorted_group[-1]
            lines.append(
                f"\n  :bulb: *Suggested action:* Keep <{oldest['link']}|#{oldest['id']}> "
                f"({oldest['source_label']}), "
                f"close <{newest['link']}|#{newest['id']}> ({newest['source_label']}) "
                f"as duplicate."
            )
            lines.append("")

        lines.append("_Merge or close duplicates to avoid confusing the customer with multiple replies._")
        return "\n".join(lines)

    @staticmethod
    def _ticket_age(created_at_str: str) -> str:
        """Return human-readable age like '2h ago' or '3d ago'."""
        if not created_at_str:
            return "unknown"
        try:
            ts = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
            delta = datetime.now(timezone.utc) - ts
            if delta.days >= 1:
                return f"{delta.days}d ago"
            hours = delta.seconds // 3600
            if hours >= 1:
                return f"{hours}h ago"
            mins = delta.seconds // 60
            return f"{mins}m ago"
        except Exception:
            return "unknown"


# 
# Standalone: run duplicate scan and post to Slack
# 

def run_duplicate_scan(hours: int = 24):
    """
    Scan all tickets created in the last N hours for cross-channel duplicates.
    Posts results to Slack if any found.
    """
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from services.freshdesk_services import FreshdeskService

    token = os.getenv("SLACK_BOT_TOKEN")
    channel = os.getenv("AUTO_NOTIFICATION_SLACK_CHANNEL")
    domain = os.getenv("FRESHDESK_DOMAIN")

    if not token or not channel:
        logger.error("SLACK_BOT_TOKEN or AUTO_NOTIFICATION_SLACK_CHANNEL not set")
        return

    logger.info(f"Running duplicate scan for last {hours} hours...")

    fd = FreshdeskService()
    detector = DuplicateDetector()

    # Fetch recent tickets
    tickets = fd.get_unassigned_recent_tickets(hours=hours)
    if not tickets:
        logger.info("No recent tickets to scan")
        return

    # Find duplicates
    groups = detector.find_duplicate_groups(tickets)
    if not groups:
        logger.info("No duplicates found")
        return

    # Build and post Slack alert
    message = detector.build_slack_alert(groups)
    if message:
        _slack_post(message, channel, token)
        logger.info(f"Posted duplicate alert: {len(groups)} group(s)")


def _slack_post(text: str, channel: str, token: str):
    url = "https://slack.com/api/chat.postMessage"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        resp = requests.post(url, json={"channel": channel, "text": text, "mrkdwn": True}, headers=headers, timeout=15)
        resp.raise_for_status()
        result = resp.json()
        if not result.get("ok"):
            logger.error(f"Slack post failed: {result.get('error')}")
    except Exception as e:
        logger.error(f"Slack post error: {e}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    run_duplicate_scan(hours=24)
