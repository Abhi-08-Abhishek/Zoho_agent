"""
Dashboard routes - Main UI views
Includes Gmail email queue + Freshdesk ticket views
"""

from flask import Blueprint, render_template, request, jsonify
from agents.email_agent import EmailAgent, get_queue
from services.freshdesk_services import FreshdeskService
import logging

logger = logging.getLogger(__name__)
dashboard_bp = Blueprint("dashboard", __name__)

# 
# SINGLETON INSTANCES
# 

_agent = None
_freshdesk = None


def get_agent() -> EmailAgent:
    global _agent
    if _agent is None:
        _agent = EmailAgent()
    return _agent


def get_freshdesk() -> FreshdeskService:
    global _freshdesk
    if _freshdesk is None:
        _freshdesk = FreshdeskService()
    return _freshdesk


# 
# GMAIL ROUTES (existing)
# 

@dashboard_bp.route("/")
def index():
    """Main dashboard - shows all pending review emails"""
    queue = get_queue()

    status_filter = request.args.get("status", "pending_review")
    if status_filter == "all":
        emails = list(queue.values())
    else:
        emails = [e for e in queue.values() if e["status"] == status_filter]

    emails.sort(key=lambda x: x.get("received_at", ""), reverse=True)

    all_emails = list(queue.values())
    stats = {
        "pending": sum(1 for e in all_emails if e["status"] == "pending_review"),
        "sent":    sum(1 for e in all_emails if e["status"] == "sent"),
        "total":   len(all_emails),
    }

    intent_counts = {}
    for e in all_emails:
        intent = e.get("intent", "unknown")
        intent_counts[intent] = intent_counts.get(intent, 0) + 1

    return render_template(
        "dashboard/index.html",
        emails=emails,
        stats=stats,
        intent_counts=intent_counts,
        current_filter=status_filter,
    )


@dashboard_bp.route("/email/<email_id>")
def email_detail(email_id):
    """Detail view for a single email with edit capability"""
    queue = get_queue()
    email = queue.get(email_id)

    if not email:
        return render_template("dashboard/index.html", error="Email not found"), 404

    return render_template("dashboard/email_detail.html", email=email)


@dashboard_bp.route("/refresh")
def refresh():
    """Manually trigger email agent to fetch new emails"""
    try:
        agent = get_agent()
        new_emails = agent.run()
        count = len(new_emails)
        return render_template(
            "dashboard/index.html",
            **_get_dashboard_context(),
            toast={"type": "success", "message": f"Fetched {count} new email(s)"}
        )
    except Exception as e:
        logger.error(f"Refresh error: {e}")
        return render_template(
            "dashboard/index.html",
            **_get_dashboard_context(),
            toast={"type": "error", "message": f"Error: {str(e)}"}
        )


# 
# FRESHDESK ROUTES
# 

@dashboard_bp.route("/freshdesk")
def freshdesk_index():
    """
    Freshdesk tickets dashboard.
    Supports filtering by status and pagination.
    """
    fd = get_freshdesk()

    # Query params
    status_filter = request.args.get("status", "open")   # open/pending/resolved/closed/all
    page          = int(request.args.get("page", 1))
    per_page      = int(request.args.get("per_page", 20))

    try:
        # Fetch tickets with conversations
        tickets = fd.get_tickets(
            status=status_filter,
            max_pages=page,           # fetch up to current page
            per_page=per_page,
            include_conversations=True,
        )

        # Stats across statuses (4 quick calls, cached friendly)
        stats = _get_freshdesk_stats(fd)

    except Exception as e:
        logger.error(f"Freshdesk fetch error: {e}")
        tickets = []
        stats   = {"open": 0, "pending": 0, "resolved": 0, "total": 0}

    return render_template(
        "dashboard/freshdesk_index.html",
        tickets=tickets,
        stats=stats,
        current_filter=status_filter,
        current_page=page,
        per_page=per_page,
    )


@dashboard_bp.route("/freshdesk/ticket/<int:ticket_id>")
def freshdesk_ticket_detail(ticket_id: int):
    """
    Full detail view for a single Freshdesk ticket.
    Shows ticket metadata + complete conversation thread.
    """
    fd = get_freshdesk()

    try:
        # get_full_ticket_thread returns ticket + thread_summary + conversations
        ticket = fd.get_full_ticket_thread(ticket_id)

        if not ticket:
            return render_template(
                "dashboard/freshdesk_index.html",
                error=f"Ticket #{ticket_id} not found"
            ), 404

    except Exception as e:
        logger.error(f"Error fetching ticket #{ticket_id}: {e}")
        return render_template(
            "dashboard/freshdesk_index.html",
            error=f"Error loading ticket: {str(e)}"
        ), 500

    return render_template(
        "dashboard/freshdesk_ticket_detail.html",
        ticket=ticket,
    )


@dashboard_bp.route("/freshdesk/ticket/<int:ticket_id>/thread")
def freshdesk_ticket_thread(ticket_id: int):
    """
    Returns only the conversation thread for a ticket.
    Used for HTMX/AJAX partial refresh of thread section.
    """
    fd = get_freshdesk()

    try:
        conversations = fd.get_ticket_conversations(ticket_id)
    except Exception as e:
        logger.error(f"Error fetching thread for ticket #{ticket_id}: {e}")
        return jsonify({"error": str(e)}), 500

    return render_template(
        "dashboard/partials/freshdesk_thread.html",
        conversations=conversations,
        ticket_id=ticket_id,
    )


@dashboard_bp.route("/freshdesk/refresh")
def freshdesk_refresh():
    """
    Manually refresh Freshdesk tickets list.
    Re-fetches from API and re-renders the tickets page.
    """
    fd = get_freshdesk()
    status_filter = request.args.get("status", "open")

    try:
        tickets = fd.get_tickets(
            status=status_filter,
            include_conversations=True,
        )
        stats = _get_freshdesk_stats(fd)

        return render_template(
            "dashboard/freshdesk_index.html",
            tickets=tickets,
            stats=stats,
            current_filter=status_filter,
            current_page=1,
            per_page=20,
            toast={"type": "success", "message": f"Loaded {len(tickets)} ticket(s)"}
        )

    except Exception as e:
        logger.error(f"Freshdesk refresh error: {e}")
        return render_template(
            "dashboard/freshdesk_index.html",
            tickets=[],
            stats={"open": 0, "pending": 0, "resolved": 0, "total": 0},
            current_filter=status_filter,
            current_page=1,
            per_page=20,
            toast={"type": "error", "message": f"Error: {str(e)}"}
        )


@dashboard_bp.route(
    "/freshdesk/ticket/<int:ticket_id>/reply",
    methods=["POST"]
)
def freshdesk_reply(ticket_id: int):
    """
    Send a reply to a Freshdesk ticket from the detail view.
    Accepts form POST with 'body' and optional 'cc_emails'.
    """
    fd = get_freshdesk()

    body      = request.form.get("body", "").strip()
    cc_raw    = request.form.get("cc_emails", "").strip()
    cc_emails = [e.strip() for e in cc_raw.split(",") if e.strip()] if cc_raw else []

    if not body:
        ticket = fd.get_full_ticket_thread(ticket_id)
        return render_template(
            "dashboard/freshdesk_ticket_detail.html",
            ticket=ticket,
            toast={"type": "error", "message": "Reply body cannot be empty"}
        )

    try:
        result = fd.send_reply(
            ticket_id=ticket_id,
            body=body,
            cc_emails=cc_emails,
        )

        # Reload ticket with fresh thread after reply
        ticket = fd.get_full_ticket_thread(ticket_id)

        toast = (
            {"type": "success", "message": "Reply sent successfully"}
            if result["success"]
            else {"type": "error",   "message": f"Send failed: {result['error']}"}
        )

        return render_template(
            "dashboard/freshdesk_ticket_detail.html",
            ticket=ticket,
            toast=toast,
        )

    except Exception as e:
        logger.error(f"Reply error for ticket #{ticket_id}: {e}")
        ticket = fd.get_full_ticket_thread(ticket_id)
        return render_template(
            "dashboard/freshdesk_ticket_detail.html",
            ticket=ticket,
            toast={"type": "error", "message": f"Error: {str(e)}"}
        )


# 
# HELPERS
# 

def _get_dashboard_context() -> dict:
    """Build context dict for Gmail dashboard re-renders"""
    queue      = get_queue()
    all_emails = list(queue.values())
    emails     = [e for e in all_emails if e["status"] == "pending_review"]
    emails.sort(key=lambda x: x.get("received_at", ""), reverse=True)

    return {
        "emails": emails,
        "stats": {
            "pending": sum(1 for e in all_emails if e["status"] == "pending_review"),
            "sent":    sum(1 for e in all_emails if e["status"] == "sent"),
            "total":   len(all_emails),
        },
        "intent_counts":  {},
        "current_filter": "pending_review",
    }


def _get_freshdesk_stats(fd: FreshdeskService) -> dict:
    """
    Fetch lightweight ticket counts per status for the stats bar.
    Uses per_page=1 just to get count metadata cheaply.
    Falls back to 0 on any error.
    """
    stats = {"open": 0, "pending": 0, "resolved": 0, "total": 0}

    for status in ("open", "pending", "resolved"):
        try:
            tickets = fd.get_tickets(
                status=status,
                max_pages=1,
                per_page=100,
                include_conversations=False,   # fast  no thread fetching
            )
            stats[status] = len(tickets)
            stats["total"] += len(tickets)
        except Exception as e:
            logger.warning(f"Could not get count for status={status}: {e}")

    return stats