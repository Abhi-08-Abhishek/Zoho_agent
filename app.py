# app.py
"""
Main Flask Application
Handles Gmail email agent + Freshdesk AI ticket management
"""

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    Response,
)
from agents.email_agent import EmailAgent, get_stats
from services.freshdesk_services import FreshdeskService
from services.ai_service import AIService
from config import Config
import logging
import os

#
# APP SETUP
#

app = Flask(__name__)
app.secret_key = Config.SECRET_KEY

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

#
# SINGLETON SERVICES
#

agent = EmailAgent()

_freshdesk_service = None
_ai_service_fd = None

# Draft cache  keyed by ticket_id (int)  draft string
_draft_cache: dict[int, str] = {}

#  Ticket detail cache
# Stores full ticket+conversations in memory so clicking a ticket
# for the 2nd time (or after background prefetch) is instant.
import threading as _threading

_ticket_cache: dict[int, dict] = {}  # ticket_id  {data, ts}
_ticket_cache_lock = _threading.Lock()
_TICKET_CACHE_TTL = 300  # 5 minutes


def _ticket_cache_get(ticket_id: int) -> dict | None:
    """Return cached ticket if still fresh, else None."""
    with _ticket_cache_lock:
        entry = _ticket_cache.get(ticket_id)
    if not entry:
        return None
    import time as _t

    if _t.time() - entry["ts"] > _TICKET_CACHE_TTL:
        with _ticket_cache_lock:
            _ticket_cache.pop(ticket_id, None)
        return None
    return entry["data"]


def _ticket_cache_set(ticket_id: int, ticket: dict) -> None:
    """Store ticket in cache with current timestamp."""
    import time as _t

    with _ticket_cache_lock:
        _ticket_cache[ticket_id] = {"data": ticket, "ts": _t.time()}


def _prefetch_tickets_background(ticket_ids: list[int]) -> None:
    """
    Fire-and-forget background thread that fetches full ticket threads
    (including conversations) for a list of IDs and warms the cache.
    Skips IDs already cached.
    Called after the dashboard renders so the user sees the list instantly.
    """

    def _worker():
        fd = get_freshdesk()
        for tid in ticket_ids:
            if _ticket_cache_get(tid):
                continue  # already warm
            try:
                ticket = fd.get_full_ticket_thread(tid)
                if ticket:
                    _ticket_cache_set(tid, ticket)
                    logger.debug(f"Prefetched ticket #{tid} into cache")
            except Exception as e:
                logger.debug(f"Prefetch failed for #{tid}: {e}")

    t = _threading.Thread(target=_worker, daemon=True)
    t.start()


def get_freshdesk() -> FreshdeskService:
    global _freshdesk_service
    if _freshdesk_service is None:
        _freshdesk_service = FreshdeskService()
        logger.info("FreshdeskService initialized")
    return _freshdesk_service


def get_freshdesk_ai() -> AIService:
    global _ai_service_fd
    if _ai_service_fd is None:
        _ai_service_fd = AIService()
        logger.info("AIService initialized for Freshdesk")
    return _ai_service_fd


#
# GMAIL ROUTES
#


@app.route("/")
def dashboard():
    emails = agent.get_unread_emails_with_drafts()
    stats = get_stats()
    return render_template("dashboard.html", emails=emails, stats=stats)


@app.route("/email/<string:email_id>")
def email_detail(email_id):
    email_data = agent.get_email_by_id(email_id)
    if not email_data:
        flash("Email not found.", "error")
        return redirect(url_for("dashboard"))
    return render_template("email_detail.html", email=email_data)


@app.route("/email/<string:email_id>/edit", methods=["GET", "POST"])
def edit_reply(email_id):
    email_data = agent.get_email_by_id(email_id)
    if not email_data:
        flash("Email not found.", "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        edited_body = request.form.get("reply_body", "")
        attachments = request.files.getlist("attachments")
        agent.update_draft(
            email_id=email_id,
            new_body=edited_body,
            attachments=attachments,
        )
        flash("Draft saved successfully.", "success")
        return redirect(url_for("email_detail", email_id=email_id))

    return render_template("edit_reply.html", email=email_data)


@app.route("/email/<string:email_id>/send", methods=["POST"])
def send_reply(email_id):
    email_data = agent.get_email_by_id(email_id)
    if not email_data:
        flash("Email not found.", "error")
        return redirect(url_for("dashboard"))

    success, message = agent.send_reply(email_id)

    if success:
        flash(f"Reply sent successfully to {email_data['sender']}!", "success")
    else:
        flash(f"Failed to send reply: {message}", "error")

    return redirect(url_for("dashboard"))


@app.route("/email/<string:email_id>/regenerate", methods=["POST"])
def regenerate_draft(email_id):
    email_data = agent.get_email_by_id(email_id)
    if not email_data:
        return jsonify({"success": False, "message": "Email not found"}), 404

    new_draft = agent.regenerate_draft(email_id)
    return jsonify({"success": True, "draft": new_draft})


@app.route("/email/<string:email_id>/regenerate-verified", methods=["POST"])
def regenerate_draft_verified(email_id):
    """
    F2 Verified Regenerate  two-step ownership flow.

    When the F2 gate blocks a draft (email mismatch), the CS agent can:
      1. Confirm the customer's real account email (from their reply or lookup)
      2. POST it here as { "verified_email": "customer@example.com" }
      3. System re-checks ownership via ShipStation
      4. If verified  generates full proper draft
      5. If still mismatches  returns 403

    POST JSON:
        { "verified_email": "customer@example.com" }

    Returns:
        200 { "success": true,  "draft": "...", "verified_email": "..." }
        400 { "success": false, "error": "verified_email is required" }
        403 { "success": false, "error": "...", "reason": "mismatch" | "no_email_on_file" }
        404 { "success": false, "error": "Email not found in queue" }
    """
    from agents.email_agent import _email_queue, _save_queue
    from services.ai_service import AIService
    from services.shipstation_service import ShipStationService
    from datetime import datetime as _dt

    try:
        data = request.get_json() or {}
        verified_email = (data.get("verified_email") or "").strip().lower()

        if not verified_email:
            return jsonify(
                {"success": False, "error": "verified_email is required"}
            ), 400

        #  Pull queue item
        queue_item = _email_queue.get(email_id)
        if not queue_item:
            return jsonify({"success": False, "error": "Email not found in queue"}), 404

        full_text = (
            (queue_item.get("subject") or "")
            + " "
            + (queue_item.get("original_body") or "")
        )
        sender_name = queue_item.get("sender", "Customer")

        #  Detect order numbers
        order_numbers = AIService._detect_order_numbers(full_text)

        #  Ownership check per order
        ss = ShipStationService()
        for order_num in order_numbers:
            result = ss.check_order_ownership(
                sender_email=verified_email,
                order_number=order_num,
            )
            reason = result.get("reason", "")

            # "unverifiable" = order found in ShipStation but email unavailable (V2 limitation)
            # In the verified regenerate flow the CS agent is manually confirming the email,
            # so we allow "unverifiable" through here  it's an intentional human override.
            if result["verified"] is False and reason != "unverifiable":
                msg = {
                    "order_not_found": f"Order #{order_num} was not found in ShipStation. Cannot verify ownership.",
                }.get(
                    reason,
                    f"Could not verify ownership of order #{order_num} ({reason}).",
                )

                logger.warning(
                    f"regenerate_draft_verified: BLOCKED  "
                    f"email_id={email_id}, order=#{order_num}, "
                    f"verified_email={verified_email!r}, reason={reason}"
                )
                return jsonify({"success": False, "error": msg, "reason": reason}), 403

        #  Verified  generate full draft
        ai = AIService()
        intent_data = ai.classify_intent(
            subject=queue_item["subject"],
            body=queue_item["original_body"],
        )
        new_draft = ai.draft_reply(
            sender_name=sender_name,
            subject=queue_item["subject"],
            body=queue_item["original_body"],
            intent=intent_data["intent"],
            sender_email=verified_email,  #  verified email, not original sender
        )

        #  Save back to queue
        _email_queue[email_id]["draft"] = new_draft
        _email_queue[email_id]["last_updated"] = _dt.utcnow().isoformat()
        _email_queue[email_id]["f2_verified"] = True
        _email_queue[email_id]["verified_email"] = verified_email
        _save_queue()

        logger.info(
            f"regenerate_draft_verified: draft generated  "
            f"email_id={email_id}, verified_email={verified_email!r}, orders={order_numbers}"
        )
        return jsonify(
            {"success": True, "draft": new_draft, "verified_email": verified_email}
        )

    except Exception as e:
        logger.error(f"regenerate_draft_verified error: {e}")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/refresh", methods=["POST"])
def refresh_emails():
    count = agent.fetch_and_process_new_emails()
    flash(f"Fetched {count} new email(s).", "info")
    return redirect(url_for("dashboard"))


#
# F4  GMAIL RECOMMENDATION ROUTES
#


@app.route("/email/<string:email_id>/recommendations", methods=["POST"])
def email_recommendations(email_id):
    """
    Feature 4  Gmail: fetch product recommendations for the email.

    Flow:
      - Pull order context from queue item
      - F2 guard: verify sender email vs ShipStation order email
      - Run vendor/semantic search on verified ordered items
      - Return JSON: { success, recommendations: [{title, price, url}] }

    Called by JS fetchRecommendations() in email_detail.html.
    """
    email_data = agent.get_email_by_id(email_id)
    if not email_data:
        return jsonify({"success": False, "message": "Email not found"}), 404

    try:
        recs = agent.get_recommendations(email_id)
        return jsonify({"success": True, "recommendations": recs})
    except Exception as e:
        logger.error(f"Recommendations error for email {email_id}: {e}")
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/email/<string:email_id>/recommendations/regenerate", methods=["POST"])
def email_recommendations_regenerate(email_id):
    """
    Feature 4  Gmail: re-run recommendations from scratch (Refresh button).

    Identical logic to /recommendations  the agent always fetches fresh
    data from ShipStation and Shopify on every call (no caching on the
    server side for recommendations).

    Returns JSON: { success, recommendations: [{title, price, url}] }
    """
    email_data = agent.get_email_by_id(email_id)
    if not email_data:
        return jsonify({"success": False, "message": "Email not found"}), 404

    try:
        recs = agent.get_recommendations(email_id)
        return jsonify({"success": True, "recommendations": recs})
    except Exception as e:
        logger.error(f"Recommendations regenerate error for email {email_id}: {e}")
        return jsonify({"success": False, "message": str(e)}), 500


#
# FRESHDESK ROUTES
#


@app.route("/freshdesk")
def freshdesk_dashboard():
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    status_filter = request.args.get("status", "open")
    page = int(request.args.get("page", 1))

    try:
        tickets = fd.get_tickets(
            status=status_filter,
            max_pages=page,
            per_page=20,
            include_conversations=False,  # conversations load on ticket detail only
        )
        stats = _freshdesk_stats(fd)

    except Exception as e:
        logger.error(f"Freshdesk dashboard error: {e}")
        flash(f"Error loading tickets: {str(e)}", "error")
        tickets = []
        stats = {"open": 0, "pending": 0, "resolved": 0, "total": 0}

    #  Background prefetch: warm ticket cache while user reads the list
    # Top 10 tickets get their full thread fetched in background threads.
    # When the user clicks one, it'll be served from cache instantly.
    ticket_ids = [t["id"] for t in tickets[:10] if t.get("id")]
    _prefetch_tickets_background(ticket_ids)

    return render_template(
        "freshdesk/dashboard.html",
        tickets=tickets,
        stats=stats,
        current_filter=status_filter,
        current_page=page,
    )


@app.route("/freshdesk/ticket/<int:ticket_id>")
def freshdesk_ticket_detail(ticket_id: int):
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    try:
        #  Try cache first (populated by background prefetch)
        ticket = _ticket_cache_get(ticket_id)
        if ticket:
            logger.info(f"Ticket #{ticket_id} served from cache")
        else:
            logger.info(f"Ticket #{ticket_id} cache miss  fetching from Freshdesk")
            ticket = fd.get_full_ticket_thread(ticket_id)
            if ticket:
                _ticket_cache_set(ticket_id, ticket)

        if not ticket:
            flash(f"Ticket #{ticket_id} not found.", "error")
            return redirect(url_for("freshdesk_dashboard"))

        #  AI draft (cached separately in _draft_cache)
        if ticket_id in _draft_cache:
            ai_draft = _draft_cache[ticket_id]
        else:
            ai_result = fd_ai.classify_ticket(ticket)
            ai_draft = ai_result.get("suggested_reply", "")
            _draft_cache[ticket_id] = ai_draft

    except Exception as e:
        logger.error(f"Error loading ticket #{ticket_id}: {e}")
        flash(f"Error loading ticket: {str(e)}", "error")
        return redirect(url_for("freshdesk_dashboard"))

    return render_template(
        "freshdesk/ticket_detail.html",
        ticket=ticket,
        ai_draft=ai_draft,
    )


@app.route("/freshdesk/ticket/<int:ticket_id>/edit", methods=["GET", "POST"])
def freshdesk_edit_reply(ticket_id: int):
    fd = get_freshdesk()

    try:
        ticket = _ticket_cache_get(ticket_id) or fd.get_full_ticket_thread(ticket_id)
        if not ticket:
            flash(f"Ticket #{ticket_id} not found.", "error")
            return redirect(url_for("freshdesk_dashboard"))
    except Exception as e:
        flash(f"Error loading ticket: {str(e)}", "error")
        return redirect(url_for("freshdesk_dashboard"))

    if request.method == "POST":
        edited_body = request.form.get("reply_body", "").strip()
        _draft_cache[ticket_id] = edited_body
        flash("Draft saved successfully.", "success")
        return redirect(url_for("freshdesk_ticket_detail", ticket_id=ticket_id))

    current_draft = _draft_cache.get(ticket_id, "")
    return render_template(
        "freshdesk/edit_reply.html",
        ticket=ticket,
        draft=current_draft,
    )


@app.route("/freshdesk/ticket/<int:ticket_id>/reply", methods=["POST"])
def freshdesk_send_reply(ticket_id: int):
    fd = get_freshdesk()

    body = request.form.get("body", "").strip()
    cc_raw = request.form.get("cc_emails", "").strip()
    cc_emails = [e.strip() for e in cc_raw.split(",") if e.strip()] if cc_raw else []

    if not body:
        body = _draft_cache.get(ticket_id, "").strip()

    if not body:
        flash("Reply body cannot be empty.", "error")
        return redirect(url_for("freshdesk_ticket_detail", ticket_id=ticket_id))

    try:
        result = fd.send_reply(
            ticket_id=ticket_id,
            body=body,
            cc_emails=cc_emails,
        )
        if result["success"]:
            _draft_cache.pop(ticket_id, None)
            # Invalidate ticket cache so next view fetches fresh thread
            with _ticket_cache_lock:
                _ticket_cache.pop(ticket_id, None)
            flash("Reply sent successfully!", "success")
        else:
            flash(f"Failed to send reply: {result['error']}", "error")

    except Exception as e:
        logger.error(f"Reply error for ticket #{ticket_id}: {e}")
        flash(f"Error sending reply: {str(e)}", "error")

    return redirect(url_for("freshdesk_ticket_detail", ticket_id=ticket_id))


@app.route("/freshdesk/ticket/<int:ticket_id>/regenerate", methods=["POST"])
def freshdesk_regenerate_draft(ticket_id: int):
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    try:
        # Try cache first, fallback to live fetch
        ticket = _ticket_cache_get(ticket_id) or fd.get_full_ticket_thread(ticket_id)
        if not ticket:
            return jsonify({"success": False, "message": "Ticket not found"}), 404

        # classify_ticket returns intent + urgency + suggested_reply
        ai_result = fd_ai.classify_ticket(ticket)
        new_draft = ai_result.get("suggested_reply", "")

        if not new_draft:
            return jsonify(
                {"success": False, "message": "AI returned empty draft"}
            ), 500

        # Update both caches
        _draft_cache[ticket_id] = new_draft
        _ticket_cache_set(ticket_id, ticket)

        return jsonify({"success": True, "draft": new_draft})

    except Exception as e:
        logger.error(f"Regenerate draft error for ticket #{ticket_id}: {e}")
        return jsonify({"success": False, "message": str(e)}), 500


#
# F4  FRESHDESK STANDARD TICKET RECOMMENDATION ROUTES
#


@app.route("/freshdesk/ticket/<int:ticket_id>/recommendations", methods=["POST"])
def freshdesk_ticket_recommendations(ticket_id: int):
    """
    Feature 4  Freshdesk standard ticket: fetch product recommendations.

    Flow:
      - Fetch full ticket thread from Freshdesk
      - Delegate to FreshdeskAIService.get_recommendations(ticket)
        which handles F1 (vendor/semantic search) + F2 (email guard)
      - Return JSON: { success, recommendations: [{title, price, url}] }

    Called by JS fetchFdRecommendations() in ticket_detail.html.
    """
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    try:
        ticket = fd.get_full_ticket_thread(ticket_id)
        if not ticket:
            return jsonify({"success": False, "message": "Ticket not found"}), 404

        recs = fd_ai.get_recommendations(ticket)
        return jsonify({"success": True, "recommendations": recs})

    except Exception as e:
        logger.error(f"Freshdesk recommendations error for ticket #{ticket_id}: {e}")
        return jsonify({"success": False, "message": str(e)}), 500


@app.route(
    "/freshdesk/ticket/<int:ticket_id>/recommendations/regenerate",
    methods=["POST"],
)
def freshdesk_ticket_recommendations_regenerate(ticket_id: int):
    """
    Feature 4  Freshdesk standard ticket: re-fetch recommendations (Refresh button).

    Identical logic to /recommendations  always fetches fresh data.
    Returns JSON: { success, recommendations: [{title, price, url}] }
    """
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    try:
        ticket = fd.get_full_ticket_thread(ticket_id)
        if not ticket:
            return jsonify({"success": False, "message": "Ticket not found"}), 404

        recs = fd_ai.get_recommendations(ticket)
        return jsonify({"success": True, "recommendations": recs})

    except Exception as e:
        logger.error(
            f"Freshdesk recommendations regenerate error for ticket #{ticket_id}: {e}"
        )
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/freshdesk/refresh")
def freshdesk_refresh():
    fd = get_freshdesk()
    status_filter = request.args.get("status", "open")

    try:
        tickets = fd.get_tickets(
            status=status_filter,
            include_conversations=True,
        )
        flash(f"Loaded {len(tickets)} ticket(s).", "info")
    except Exception as e:
        logger.error(f"Freshdesk refresh error: {e}")
        flash(f"Refresh failed: {str(e)}", "error")

    return redirect(url_for("freshdesk_dashboard", status=status_filter))


#
# SHARED HELPERS
#

#  Stats cache: avoid re-fetching on every page load
import time as _time

_stats_cache: dict = {"data": None, "ts": 0.0}
_STATS_CACHE_TTL = 60  # seconds


def _freshdesk_stats(fd: FreshdeskService) -> dict:
    global _stats_cache
    now = _time.time()

    # Return cached stats if fresh
    if _stats_cache["data"] and now - _stats_cache["ts"] < _STATS_CACHE_TTL:
        logger.debug("Stats served from cache")
        return _stats_cache["data"]

    # Fetch counts using Search API total field  no full ticket fetch needed
    stats = {"open": 0, "pending": 0, "resolved": 0, "total": 0}
    status_map = {"open": 2, "pending": 3, "resolved": 4}

    from concurrent.futures import ThreadPoolExecutor

    def fetch_count(item):
        label, code = item
        try:
            res = fd._make_request(
                "GET", "/search/tickets", params={"query": f'"status:{code}"'}
            )
            if res and isinstance(res, dict) and "total" in res:
                return label, res["total"]
        except Exception as e:
            logger.warning(f"Stats fetch failed for status={label}: {e}")
        return label, 0

    with ThreadPoolExecutor(max_workers=3) as executor:
        results = list(executor.map(fetch_count, status_map.items()))

    for label, count in results:
        stats[label] = count
        stats["total"] += count

    _stats_cache = {"data": stats, "ts": now}
    return stats


#
# FRESHDESK DIGEST  IN-MEMORY STORE + API
#

import pathlib as _pathlib

_DIGEST_STORE_FILE = _pathlib.Path(__file__).parent / "data" / "digest_store.json"
_digest_store: dict[str, list[dict]] = {}


def _load_digest_store():
    global _digest_store
    if _DIGEST_STORE_FILE.exists():
        try:
            import json as _json

            _digest_store = _json.loads(_DIGEST_STORE_FILE.read_text(encoding="utf-8"))
            logger.info(f"Digest store loaded: {list(_digest_store.keys())}")
        except Exception as e:
            logger.warning(f"Could not load digest store: {e}")
            _digest_store = {}


def _save_digest_store():
    try:
        import json as _json

        _DIGEST_STORE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _DIGEST_STORE_FILE.write_text(
            _json.dumps(_digest_store, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        logger.warning(f"Could not save digest store: {e}")


_load_digest_store()


@app.route("/api/freshdesk/digest", methods=["POST"])
def freshdesk_digest_load():
    try:
        data = request.get_json(force=True)
        date = data.get("date")
        ticket = data.get("ticket")

        if not date or not ticket:
            return jsonify({"ok": False, "error": "Missing date or ticket"}), 400

        if date not in _digest_store:
            _digest_store[date] = []

        existing_ids = {t["id"] for t in _digest_store[date]}
        if ticket.get("id") in existing_ids:
            _digest_store[date] = [
                t if t["id"] != ticket["id"] else ticket for t in _digest_store[date]
            ]
        else:
            _digest_store[date].append(ticket)

        logger.info(
            f"Digest store: ticket #{ticket.get('id')} loaded for {date} "
            f"(total: {len(_digest_store[date])})"
        )
        _save_digest_store()
        return jsonify({"ok": True})

    except Exception as e:
        logger.error(f"Digest load error: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/freshdesk/digest")
def freshdesk_digest_view():
    date_filter = request.args.get("date", "")
    tickets = _digest_store.get(date_filter, [])

    tickets = sorted(
        tickets,
        key=lambda t: (-t.get("ai_urgency_score", 0), t.get("created_at", "")),
    )

    counts = {
        "total": len(tickets),
        "urgent": sum(1 for t in tickets if t.get("ai_urgency_score") == 3),
        "medium": sum(1 for t in tickets if t.get("ai_urgency_score") == 2),
        "low": sum(1 for t in tickets if t.get("ai_urgency_score") == 1),
    }

    available_dates = sorted(_digest_store.keys(), reverse=True)

    return render_template(
        "freshdesk/digest_dashboard.html",
        tickets=tickets,
        date_filter=date_filter,
        counts=counts,
        available_dates=available_dates,
    )


@app.route("/freshdesk/digest/ticket/<int:ticket_id>")
def freshdesk_digest_ticket_detail(ticket_id: int):
    date_filter = request.args.get("date", "")
    tickets = _digest_store.get(date_filter, [])
    ticket = next((t for t in tickets if t.get("id") == ticket_id), None)

    if not ticket:
        flash(f"Ticket #{ticket_id} not found in digest for {date_filter}.", "error")
        return redirect(url_for("freshdesk_digest_view", date=date_filter))

    try:
        fd = get_freshdesk()
        live_ticket = fd.get_full_ticket_thread(ticket_id)
        if live_ticket:
            ticket["conversations"] = live_ticket.get("conversations", [])
            ticket["conversation_count"] = live_ticket.get("conversation_count", 0)
            ticket["customer_images"] = live_ticket.get("customer_images", [])
            ticket["description_html"] = live_ticket.get("description_html", "")
            #  Fix: hydrate requester_name / email from live ticket
            # Digest tickets are stored from Search API which omits requester
            # object, causing "Unknown" to show in the UI.
            if (
                live_ticket.get("requester_name")
                and live_ticket["requester_name"] != "Unknown Customer"
            ):
                ticket["requester_name"] = live_ticket["requester_name"]
            if live_ticket.get("requester_email"):
                ticket["requester_email"] = live_ticket["requester_email"]
    except Exception as e:
        logger.warning(f"Could not fetch live data for digest ticket #{ticket_id}: {e}")

    return render_template(
        "freshdesk/digest_ticket_detail.html",
        ticket=ticket,
        date_filter=date_filter,
        config=Config,
    )


@app.route("/freshdesk/digest/ticket/<int:ticket_id>/edit", methods=["GET", "POST"])
def freshdesk_digest_edit_reply(ticket_id: int):
    date_filter = request.args.get("date", "") or request.form.get("date_filter", "")
    tickets = _digest_store.get(date_filter, [])
    ticket = next((t for t in tickets if t.get("id") == ticket_id), None)

    if not ticket:
        flash(f"Ticket #{ticket_id} not found in digest.", "error")
        return redirect(url_for("freshdesk_digest_view", date=date_filter))

    if request.method == "POST":
        edited_body = request.form.get("reply_body", "").strip()
        _draft_cache[ticket_id] = edited_body
        ticket["ai_suggested_reply"] = edited_body
        flash("Draft saved.", "success")
        return redirect(
            url_for(
                "freshdesk_digest_ticket_detail",
                ticket_id=ticket_id,
                date=date_filter,
            )
        )

    current_draft = _draft_cache.get(ticket_id, ticket.get("ai_suggested_reply", ""))
    return render_template(
        "freshdesk/edit_reply.html",
        ticket=ticket,
        draft=current_draft,
        date_filter=date_filter,
        back_url=url_for(
            "freshdesk_digest_ticket_detail",
            ticket_id=ticket_id,
            date=date_filter,
        ),
    )


@app.route("/freshdesk/digest/ticket/<int:ticket_id>/regenerate", methods=["POST"])
def freshdesk_digest_regenerate(ticket_id: int):
    date_filter = request.get_json(force=True, silent=True) or {}
    date_str = (
        date_filter.get("date", "")
        if isinstance(date_filter, dict)
        else request.args.get("date", "")
    )
    tickets = _digest_store.get(date_str, [])
    ticket = next((t for t in tickets if t.get("id") == ticket_id), None)

    if not ticket:
        try:
            ticket = get_freshdesk().get_full_ticket_thread(ticket_id)
        except Exception:
            pass

    if not ticket:
        return jsonify({"success": False, "message": "Ticket not found"}), 404

    try:
        fd_ai = get_freshdesk_ai()
        ai_result = fd_ai.classify_ticket(ticket)
        new_draft = ai_result.get("suggested_reply", "")
        _draft_cache[ticket_id] = new_draft
        ticket["ai_suggested_reply"] = new_draft
        return jsonify({"success": True, "draft": new_draft})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/freshdesk/digest/ticket/<int:ticket_id>/send", methods=["POST"])
def freshdesk_digest_send_reply(ticket_id: int):
    fd = get_freshdesk()
    date_filter = request.form.get("date_filter", "")
    body = request.form.get("body", "").strip()
    cc_raw = request.form.get("cc_emails", "").strip()
    cc_emails = [e.strip() for e in cc_raw.split(",") if e.strip()] if cc_raw else []

    if not body:
        flash("Reply body cannot be empty.", "error")
        return redirect(
            url_for(
                "freshdesk_digest_ticket_detail",
                ticket_id=ticket_id,
                date=date_filter,
            )
        )

    try:
        result = fd.send_reply(ticket_id=ticket_id, body=body, cc_emails=cc_emails)
        if result["success"]:
            flash("Reply sent successfully!", "success")
        else:
            flash(f"Send failed: {result['error']}", "error")
    except Exception as e:
        flash(f"Error: {e}", "error")

    return redirect(
        url_for(
            "freshdesk_digest_ticket_detail",
            ticket_id=ticket_id,
            date=date_filter,
        )
    )


#
# F4  FRESHDESK DIGEST RECOMMENDATION ROUTES
#


@app.route(
    "/freshdesk/digest/ticket/<int:ticket_id>/recommendations",
    methods=["POST"],
)
def freshdesk_digest_recommendations(ticket_id: int):
    """
    Feature 4  Freshdesk digest ticket: fetch product recommendations.

    Uses the cached digest ticket first (already has AI enrichment),
    then merges live Freshdesk data so conversations are current.
    Delegates to FreshdeskAIService.get_recommendations(ticket) which
    handles F1 (vendor/semantic) + F2 (email verification guard).

    Accepts optional JSON body: { "date": "YYYY-MM-DD" }
    Returns JSON: { success, recommendations: [{title, price, url}] }
    """
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    # Accept date from JSON body or query param
    payload = request.get_json(force=True, silent=True) or {}
    date_str = payload.get("date", "") or request.args.get("date", "")

    # Pull from digest store
    tickets = _digest_store.get(date_str, [])
    ticket = next((t for t in tickets if t.get("id") == ticket_id), None)

    if not ticket:
        # Fall back to live fetch if not in digest store
        try:
            ticket = fd.get_full_ticket_thread(ticket_id)
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    if not ticket:
        return jsonify({"success": False, "message": "Ticket not found"}), 404

    # Merge live conversation data so order numbers in replies are visible
    try:
        live = fd.get_full_ticket_thread(ticket_id)
        if live:
            ticket = dict(ticket)  # shallow copy  don't mutate digest store
            ticket["conversations"] = live.get("conversations", [])
    except Exception as e:
        logger.warning(
            f"[F4 digest] Could not fetch live conversations for "
            f"ticket #{ticket_id}: {e}"
        )

    try:
        recs = fd_ai.get_recommendations(ticket)
        return jsonify({"success": True, "recommendations": recs})
    except Exception as e:
        logger.error(f"Digest recommendations error for ticket #{ticket_id}: {e}")
        return jsonify({"success": False, "message": str(e)}), 500


@app.route(
    "/freshdesk/digest/ticket/<int:ticket_id>/recommendations/regenerate",
    methods=["POST"],
)
def freshdesk_digest_recommendations_regenerate(ticket_id: int):
    """
    Feature 4  Freshdesk digest ticket: re-fetch recommendations (Refresh).

    Identical logic to /recommendations above  always fetches fresh data.
    Returns JSON: { success, recommendations: [{title, price, url}] }
    """
    fd = get_freshdesk()
    fd_ai = get_freshdesk_ai()

    payload = request.get_json(force=True, silent=True) or {}
    date_str = payload.get("date", "") or request.args.get("date", "")

    tickets = _digest_store.get(date_str, [])
    ticket = next((t for t in tickets if t.get("id") == ticket_id), None)

    if not ticket:
        try:
            ticket = fd.get_full_ticket_thread(ticket_id)
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    if not ticket:
        return jsonify({"success": False, "message": "Ticket not found"}), 404

    try:
        live = fd.get_full_ticket_thread(ticket_id)
        if live:
            ticket = dict(ticket)
            ticket["conversations"] = live.get("conversations", [])
    except Exception as e:
        logger.warning(
            f"[F4 digest regen] Could not fetch live conversations for "
            f"ticket #{ticket_id}: {e}"
        )

    try:
        recs = fd_ai.get_recommendations(ticket)
        return jsonify({"success": True, "recommendations": recs})
    except Exception as e:
        logger.error(
            f"Digest recommendations regenerate error for ticket #{ticket_id}: {e}"
        )
        return jsonify({"success": False, "message": str(e)}), 500


#
# FRESHDESK IMAGE PROXY
#


@app.route("/freshdesk/image-proxy")
def freshdesk_image_proxy():
    from urllib.parse import urlparse, unquote
    import re as _re

    raw_url = request.args.get("url", "").strip()
    if not raw_url:
        return Response("Missing url parameter", status=400)

    url = unquote(raw_url)

    allowed_hosts = {
        Config.FRESHDESK_DOMAIN,
        "s3.amazonaws.com",
        "freshdesk-production.s3.amazonaws.com",
        "cdn.freshdesk.com",
    }
    parsed_host = urlparse(url).netloc.lower()
    is_allowed = (
        parsed_host in allowed_hosts
        or parsed_host.endswith(".freshdesk.com")
        or parsed_host.endswith(".amazonaws.com")
        or parsed_host.endswith(".freshservice.com")
    )

    if not is_allowed:
        logger.warning(f"Image proxy blocked non-Freshdesk URL: {parsed_host}")
        return Response("Forbidden", status=403)

    fd = get_freshdesk()
    try:
        image_bytes = fd.download_image(url)
        if image_bytes is None:
            return Response("Image not found", status=404)

        content_type = request.args.get("ct", "")
        if not content_type:
            ext_map = {
                ".png": "image/png",
                ".gif": "image/gif",
                ".webp": "image/webp",
                ".bmp": "image/bmp",
                ".svg": "image/svg+xml",
            }
            url_lower = url.lower().split("?")[0]
            content_type = next(
                (v for k, v in ext_map.items() if url_lower.endswith(k)),
                "image/jpeg",
            )

        resp = Response(image_bytes, status=200, content_type=content_type)
        resp.headers["Cache-Control"] = "private, max-age=3600"
        return resp

    except Exception as e:
        logger.error(f"Image proxy error for {url}: {e}")
        return Response("Error fetching image", status=502)


#
# ENTRY POINT
#

if __name__ == "__main__":
    app.run(debug=True, port=5000)
    print('hello world')
