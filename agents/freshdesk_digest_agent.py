"""
freshdesk_digest_agent.py
Orchestrates the full Freshdesk Ticket Digest workflow.

Triggered by: /freshdesk-ticket <date YY-MM-DD> [limit]

Workflow:
  1. Parse date + limit
  2. Fetch tickets from Freshdesk filtered by date
  3. Classify each ticket with AI (intent, urgency, summary, draft reply)
  4. Load enriched tickets into Flask dashboard via API
  5. Post structured Slack summary with urgent highlights
"""

import json
import logging
import os
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Optional

from services.freshdesk_services import FreshdeskService
from services.ai_service import AIService
from workflows.router import is_system_email as _is_system_email_fn

logger = logging.getLogger(__name__)


class FreshdeskDigestAgent:
    """
    Orchestrates the full ticket digest pipeline.

    Usage:
        agent = FreshdeskDigestAgent(slack_post_fn, slack_channel, slack_thread_ts)
        agent.run(date_str="2024-03-26", limit=30)
    """

    def __init__(self, slack_post_fn, slack_channel: str, slack_thread_ts: str):
        """
        Args:
            slack_post_fn:   Callable(text, channel, thread_ts)  None
            slack_channel:   Slack channel ID to post results to
            slack_thread_ts: Thread timestamp for threaded replies
        """
        self.slack_post    = slack_post_fn
        self.slack_channel = slack_channel
        self.thread_ts     = slack_thread_ts

        self.fd    = FreshdeskService()
        self.fd_ai = AIService()

        # Dashboard API base URL
        self.dashboard_url = os.getenv("DASHBOARD_BASE_URL", "http://localhost:5000")

    # 
    # MAIN ENTRY
    # 

    def run(self, date_str: str, limit: int | None = 20, status_filter: str | None = None) -> dict:
        """
        Run full digest for a given date.

        Args:
            date_str:      ISO date string "YYYY-MM-DD"
            limit:         Max tickets to process; None = fetch all
            status_filter: "open" | "pending" | "resolved" | "closed" | None (all)

        Returns:
            Summary dict with counts and ticket list
        """
        logger.info(f"FreshdeskDigestAgent.run date={date_str} limit={limit} status={status_filter}")

        #  Step 1: Fetch tickets for date 
        if limit is None:
            scope_label = f"ALL {status_filter.upper()}" if status_filter else "ALL"
        else:
            scope_label = f"up to *{limit}*"

        self.slack_post(
            f" Fetching {scope_label} tickets from *{date_str}*...",
            self.slack_channel,
            self.thread_ts,
        )

        tickets = self._fetch_tickets_for_date(date_str, limit, status_filter)

        if not tickets:
            self.slack_post(
                f" No tickets found for *{date_str}*. Nothing to process.",
                self.slack_channel,
                self.thread_ts,
            )
            return {"total": 0, "tickets": []}

        self.slack_post(
            f" Found *{len(tickets)}* inbound ticket(s). Running AI classification...",
            self.slack_channel,
            self.thread_ts,
        )

        #  Step 2: AI classify each ticket 
        enriched = []
        failed   = 0

        for ticket in tickets:
            try:
                ai_result = self.fd_ai.classify_ticket(ticket)
                ticket.update({
                    "ai_intent":          ai_result["intent"],
                    "ai_urgency_score":   ai_result["urgency_score"],
                    "ai_urgency_label":   ai_result["urgency_label"],
                    "ai_summary":         ai_result["summary"],
                    "ai_suggested_reply": ai_result["suggested_reply"],
                    "digest_date":        date_str,
                })
                enriched.append(ticket)
                logger.info(
                    f"Ticket #{ticket['id']}  "
                    f"{ai_result['intent']} | urgency={ai_result['urgency_score']}"
                )
            except Exception as e:
                logger.warning(f"AI failed for ticket #{ticket.get('id')}: {e}")
                failed += 1

            time.sleep(0.3)   # be gentle with Claude API

        #  Step 3: Load into dashboard 
        # Pre-check: warn immediately if Flask app is not reachable
        if not self._dashboard_reachable():
            self.slack_post(
                f" *Dashboard offline*  could not reach `{self.dashboard_url}`.\n"
                f"Start the Flask app (`python app.py`) then re-run the command to load tickets.\n"
                f"_AI classification finished ({len(enriched)} tickets classified) but results were not saved to dashboard._",
                self.slack_channel,
                self.thread_ts,
            )
            return {
                "total":       len(enriched),
                "loaded":      0,
                "failed_ai":   failed,
                "load_errors": len(enriched),
                "tickets":     enriched,
            }

        loaded, load_errors = self._load_into_dashboard(enriched, date_str)

        #  Step 4: Post Slack summary 
        self._post_slack_summary(enriched, date_str, failed, load_errors, status_filter)

        return {
            "total":       len(enriched),
            "loaded":      loaded,
            "failed_ai":   failed,
            "load_errors": load_errors,
            "tickets":     enriched,
        }

    # 
    # STEP 1: FETCH TICKETS
    # 

    def _fetch_tickets_for_date(
        self,
        date_str: str,
        limit: int | None,
        status_filter: str | None = None,
    ) -> list[dict]:
        """
        Fetch tickets created on a specific date from Freshdesk.

        Args:
            date_str:      "YYYY-MM-DD"
            limit:         Max inbound tickets to return; None = fetch all (up to 300)
            status_filter: "open" | "pending" | "resolved" | "closed" | None

        Returns:
            List of parsed ticket dicts with conversations
        """
        import base64
        import requests
        from datetime import datetime, timedelta

        domain  = self.fd.domain
        api_key = self.fd.api_key

        credentials = base64.b64encode(f"{api_key}:X".encode()).decode()
        headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/json",
        }

        # Build the next day for the upper bound
        dt_start = datetime.strptime(date_str, "%Y-%m-%d")
        dt_end   = dt_start + timedelta(days=1)
        date_end = dt_end.strftime("%Y-%m-%d")

        # Base date range query
        query = f"created_at:>'{date_str}' AND created_at:<'{date_end}'"

        # Append status filter if requested
        status_code_map = {"open": 2, "pending": 3, "resolved": 4, "closed": 5}
        if status_filter and status_filter in status_code_map:
            query += f" AND status:{status_code_map[status_filter]}"
            logger.info(f"Status filter: {status_filter} (code {status_code_map[status_filter]})")

        # Effective limit  None means fetch all (API hard cap = 300)
        effective_limit = limit if limit is not None else 300

        inbound     = []   # inbound tickets collected
        tickets_raw = []   # all raw (for logging)
        page        = 1
        MAX_PAGES   = 10   # Freshdesk search API: max 10 pages  30 = 300

        while len(inbound) < effective_limit and page <= MAX_PAGES:
            try:
                url    = f"https://{domain}/api/v2/search/tickets"
                params = {"query": f'"{query}"', "page": page}
                resp   = requests.get(url, headers=headers, params=params, timeout=30)

                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", 60))
                    logger.warning(f"Rate limited  waiting {retry_after}s")
                    time.sleep(retry_after)
                    continue

                if resp.status_code == 400:
                    logger.warning(f"Search API failed ({resp.status_code})  falling back to list API")
                    return self._fetch_tickets_fallback(date_str, effective_limit)

                resp.raise_for_status()
                data = resp.json()

                batch = data.get("results", [])
                if not batch:
                    break

                tickets_raw.extend(batch)

                # Filter outbound + system emails from this page
                page_inbound = [t for t in batch if t.get("source") != 10
                                and not self._is_system_email(t)]
                inbound.extend(page_inbound)

                logger.debug(
                    f"Page {page}: {len(batch)} raw, "
                    f"{len(page_inbound)} inbound, "
                    f"running total inbound={len(inbound)}"
                )

                # Stop if we've exhausted all results for this date
                total = data.get("total", 0)
                if len(tickets_raw) >= total:
                    break

                page += 1
                time.sleep(0.4)

            except Exception as e:
                logger.error(f"Error fetching tickets page {page}: {e}")
                break

        skipped = len(tickets_raw) - len(inbound)
        if skipped:
            logger.info(f"Filtered out {skipped} outbound/system ticket(s) for {date_str}")

        inbound = inbound[:effective_limit]
        logger.info(
            f"Fetched {len(inbound)} inbound ticket(s) for {date_str} "
            f"[status={status_filter or 'all'}] "
            f"(searched {len(tickets_raw)} total across {page} page(s))"
        )

        # Enrich with conversations
        result = []
        for raw in inbound[:limit]:
            try:
                ticket = self.fd._parse_ticket(raw)
                ticket["conversations"] = self.fd.get_ticket_conversations(ticket["id"])
                ticket["conversation_count"] = len(ticket["conversations"])
                result.append(ticket)
            except Exception as e:
                logger.warning(f"Error enriching ticket {raw.get('id')}: {e}")

        return result

    @staticmethod
    def _is_system_email(ticket: dict) -> bool:
        """Delegate to router's system email detection."""
        try:
            return _is_system_email_fn(ticket)
        except Exception:
            return False

    def _fetch_tickets_fallback(self, date_str: str, limit: int) -> list[dict]:
        """
        Fallback: use the updated_since list API and filter by created_at date.
        Used when the search API is unavailable.
        """
        import base64
        import requests

        domain  = self.fd.domain
        api_key = self.fd.api_key

        credentials = base64.b64encode(f"{api_key}:X".encode()).decode()
        headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/json",
        }

        tickets_raw = []
        page = 1

        while len(tickets_raw) < limit:
            params = {
                "updated_since": f"{date_str}T00:00:00Z",
                "order_by":      "created_at",
                "order_type":    "asc",
                "per_page":      min(limit * 3, 100),   # fetch more, filter down
                "page":          page,
            }

            try:
                url  = f"https://{domain}/api/v2/tickets"
                resp = requests.get(url, headers=headers, params=params, timeout=30)

                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", 60))
                    time.sleep(retry_after)
                    continue

                resp.raise_for_status()
                batch = resp.json()

                if not batch:
                    break

                for t in batch:
                    if t.get("created_at", "").startswith(date_str):
                        tickets_raw.append(t)
                    elif t.get("created_at", "") > f"{date_str}T23:59:59Z":
                        # Past the target date  stop
                        logger.debug("Past target date, stopping pagination")
                        break

                if len(batch) < params["per_page"]:
                    break

                page += 1
                time.sleep(0.5)

            except Exception as e:
                logger.error(f"Fallback fetch error page {page}: {e}")
                break

        # Filter out outbound tickets
        inbound  = [t for t in tickets_raw if t.get("source") != 10]
        skipped  = len(tickets_raw) - len(inbound)
        if skipped:
            logger.info(f"Filtered out {skipped} outbound ticket(s) (fallback) for {date_str}")

        logger.info(f"Fallback: {len(inbound)} inbound ticket(s) for {date_str}")

        # Enrich with conversations
        result = []
        for raw in inbound[:limit]:
            try:
                ticket = self.fd._parse_ticket(raw)
                ticket["conversations"] = self.fd.get_ticket_conversations(ticket["id"])
                ticket["conversation_count"] = len(ticket["conversations"])
                result.append(ticket)
            except Exception as e:
                logger.warning(f"Error enriching ticket {raw.get('id')}: {e}")

        return result

    # 
    # STEP 3: LOAD INTO DASHBOARD
    # 

    def _dashboard_reachable(self) -> bool:
        """Quick connectivity check  returns True if Flask app is up."""
        try:
            req = urllib.request.Request(self.dashboard_url, method="HEAD")
            with urllib.request.urlopen(req, timeout=5):
                return True
        except Exception:
            return False

    def _load_into_dashboard(
        self, tickets: list[dict], date_str: str
    ) -> tuple[int, int]:
        """
        POST enriched tickets to the Flask dashboard API.

        The Flask app exposes POST /api/freshdesk/digest
        which accepts a list of enriched ticket dicts and caches them by date.

        Returns:
            (loaded_count, error_count)
        """
        loaded = 0
        errors = 0

        for ticket in tickets:
            try:
                payload = json.dumps({
                    "date":   date_str,
                    "ticket": ticket,
                }).encode("utf-8")

                req = urllib.request.Request(
                    f"{self.dashboard_url}/api/freshdesk/digest",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )

                with urllib.request.urlopen(req, timeout=10) as resp:
                    result = json.loads(resp.read())
                    if result.get("ok"):
                        loaded += 1
                    else:
                        errors += 1
                        logger.warning(
                            f"Dashboard load failed for ticket #{ticket.get('id')}: "
                            f"{result.get('error')}"
                        )

            except Exception as e:
                errors += 1
                logger.error(f"Could not load ticket #{ticket.get('id')} to dashboard: {e}")

        logger.info(f"Dashboard load: {loaded} OK, {errors} errors")
        return loaded, errors

    # 
    # STEP 4: SLACK SUMMARY
    # 

    def _post_slack_summary(
        self,
        tickets: list[dict],
        date_str: str,
        failed_ai: int,
        load_errors: int,
        status_filter: str | None = None,
    ):
        """
        Build and post the structured Slack summary with urgent highlights.
        """
        total   = len(tickets)
        urgent  = [t for t in tickets if t.get("ai_urgency_score") == 3]
        medium  = [t for t in tickets if t.get("ai_urgency_score") == 2]
        low     = [t for t in tickets if t.get("ai_urgency_score") == 1]

        # Dashboard link
        dashboard_link = (
            f"{self.dashboard_url}/freshdesk/digest?date={date_str}"
        )

        # Urgent ticket highlights (top 3)
        top_urgent_lines = []
        for t in urgent[:3]:
            top_urgent_lines.append(
                f"*#{t['id']}* | {t.get('subject', '(no subject)')[:60]}\n"
                f" _{t.get('ai_intent', '')}_  urgent  "
                f"{t.get('conversation_count', 0)} replies"
            )

        urgent_block = (
            "\n\n"
            + "\n\n".join(top_urgent_lines)
            + "\n"
        ) if top_urgent_lines else ""

        # Footer note
        footer_parts = []
        if failed_ai:
            footer_parts.append(f" {failed_ai} ticket(s) skipped (AI error)")
        if load_errors:
            footer_parts.append(f" {load_errors} ticket(s) failed to load to dashboard")

        footer = "\n" + "\n".join(footer_parts) if footer_parts else ""

        filter_label = f" [{status_filter.upper()} TICKETS]" if status_filter else ""

        summary = (
            f":white_check_mark: *Freshdesk Digest Ready - {date_str}{filter_label}*\n\n"
            f":ticket: Tickets Loaded: *{total}*\n"
            f":red_circle: Urgent (3): *{len(urgent)}*\n"
            f":yellow_circle: Medium (2): *{len(medium)}*\n"
            f":green_circle: Low (1): *{len(low)}*"
            f"{urgent_block}"
            f"\n\n:link: View all tickets + drafts:\n{dashboard_link}"
            f"{footer}"
        )

        self.slack_post(summary, self.slack_channel, self.thread_ts)
        logger.info("Slack digest summary posted")
