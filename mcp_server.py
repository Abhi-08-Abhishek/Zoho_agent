"""
Enhanced MCP Server for The Dress Outlet.
Exposes ALL services as MCP tools + resources + prompts.

Phases implemented:
  Phase 1 — 15 tools covering Freshdesk, Shopify, ShipStation, Gmail
  Phase 2 — Smart context tools (classify, history, route, reply)
  Phase 3 — Resources (policies, catalog) + Prompts (templates)
"""

import os
import logging
import json
from datetime import date, datetime
from typing import Optional

from mcp.server.fastmcp import FastMCP
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

# ── Import existing services (NO duplication) ─────────────────────────────────
from services.freshdesk_services import FreshdeskService
from services.shipstation_service import ShipStationService
from services.ai_service import AIService
from services.shopify_product_service import (
    check_sku_inventory,
    get_all_variant_inventory,
    find_product_by_title_or_handle,
    get_oos_alternatives,
    semantic_product_search,
    format_designer_recommendations,
    search_products_by_title,
)
from services.duplicate_detector import DuplicateDetector
from workflows.router import route
from config import Config

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mcp_server")

# ── Initialize services ───────────────────────────────────────────────────────
mcp          = FastMCP("DressOutletAgent", dependencies=["requests", "python-dotenv", "anthropic"])
freshdesk    = FreshdeskService()
shipstation  = ShipStationService()
ai           = AIService()
dedup        = DuplicateDetector()

# ══════════════════════════════════════════════════════════════════════════════
# PHASE 1 — FRESHDESK TOOLS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_ticket(ticket_id: int) -> str:
    """
    Fetch full ticket details including subject, status, requester, tags,
    priority, and full conversation thread from Freshdesk.
    """
    logger.info(f"[MCP] get_ticket({ticket_id})")
    try:
        ticket = freshdesk.get_ticket_by_id(ticket_id)
        if not ticket:
            return f"Ticket #{ticket_id} not found."
        thread = freshdesk.get_full_ticket_thread(ticket_id)
        result = {
            "id":          ticket.get("id"),
            "subject":     ticket.get("subject", ""),
            "status":      ticket.get("status_label", ticket.get("status")),
            "priority":    ticket.get("priority_label", ticket.get("priority")),
            "requester":   ticket.get("requester_name", ""),
            "email":       ticket.get("requester_email", ""),
            "tags":        ticket.get("tags", []),
            "created_at":  ticket.get("created_at", ""),
            "updated_at":  ticket.get("updated_at", ""),
            "conversation_count": len(thread.get("conversations", [])) if thread else 0,
            "latest_message": thread.get("conversations", [{}])[-1].get("body_text", "")[:500] if thread else "",
        }
        return json.dumps(result, indent=2)
    except Exception as e:
        logger.error(f"[MCP] get_ticket error: {e}")
        return f"Error fetching ticket #{ticket_id}: {str(e)}"


@mcp.tool()
def list_open_tickets(page: int = 1, per_page: int = 20) -> str:
    """
    List open and pending tickets from Freshdesk.
    Returns ticket IDs, subjects, requester names, and priorities.
    """
    logger.info(f"[MCP] list_open_tickets(page={page})")
    try:
        tickets = freshdesk.get_tickets(status="open", per_page=per_page)
        if not tickets:
            return "No open tickets found."
        result = []
        for t in tickets:
            result.append({
                "id":       t.get("id"),
                "subject":  t.get("subject", "")[:80],
                "requester": t.get("requester_name", ""),
                "email":    t.get("requester_email", ""),
                "priority": t.get("priority_label", t.get("priority")),
                "status":   t.get("status_label", t.get("status")),
                "created":  t.get("created_at", "")[:10],
                "tags":     t.get("tags", []),
            })
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error listing tickets: {str(e)}"


@mcp.tool()
def list_unassigned_tickets(hours: int = 24) -> str:
    """
    List unassigned open tickets from the last N hours.
    Useful for finding tickets that need attention.
    """
    logger.info(f"[MCP] list_unassigned_tickets(hours={hours})")
    try:
        tickets = freshdesk.get_unassigned_recent_tickets(hours=hours)
        if not tickets:
            return f"No unassigned tickets in the last {hours} hours."
        result = []
        for t in tickets:
            result.append({
                "id":       t.get("id"),
                "subject":  t.get("subject", "")[:80],
                "requester": t.get("requester_name", ""),
                "email":    t.get("requester_email", ""),
                "created":  t.get("created_at", "")[:16],
            })
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error listing unassigned tickets: {str(e)}"


@mcp.tool()
def reply_to_ticket(ticket_id: int, message: str, from_email: str = "") -> str:
    """
    Send a reply to a customer ticket on Freshdesk.
    The message will be sent as a public reply visible to the customer.
    Always review the message before sending.
    """
    logger.info(f"[MCP] reply_to_ticket({ticket_id})")
    if Config.MCP_READ_ONLY:
        return f"Blocked: reply_to_ticket attempted on #{ticket_id} in READ-ONLY mode."
    try:
        if not message or len(message.strip()) < 10:
            return "Error: Message too short. Minimum 10 characters required."
        success = freshdesk.send_reply(ticket_id, message, from_email=from_email or None)
        if success:
            return f"Reply sent successfully to ticket #{ticket_id}."
        return f"Failed to send reply to ticket #{ticket_id}."
    except Exception as e:
        return f"Error sending reply: {str(e)}"


@mcp.tool()
def add_private_note(ticket_id: int, note: str) -> str:
    """
    Add a private internal note to a ticket (not visible to customer).
    Use for agent notes, AI decisions, escalation reasons.
    """
    logger.info(f"[MCP] add_private_note({ticket_id})")
    if Config.MCP_READ_ONLY:
        return f"Blocked: add_private_note attempted on #{ticket_id} in READ-ONLY mode."
    try:
        success = freshdesk.add_private_note(ticket_id, note)
        return f"Private note added to ticket #{ticket_id}." if success else f"Failed to add note to ticket #{ticket_id}."
    except Exception as e:
        return f"Error adding note: {str(e)}"


@mcp.tool()
def close_ticket(ticket_id: int) -> str:
    """
    Mark a ticket as resolved/closed in Freshdesk.
    Use for system/automated emails or fully resolved issues.
    """
    logger.info(f"[MCP] close_ticket({ticket_id})")
    if Config.MCP_READ_ONLY:
        return f"Blocked: close_ticket attempted on #{ticket_id} in READ-ONLY mode."
    try:
        success = freshdesk.close_ticket(ticket_id)
        return f"Ticket #{ticket_id} closed." if success else f"Failed to close ticket #{ticket_id}."
    except Exception as e:
        return f"Error closing ticket: {str(e)}"


@mcp.tool()
def update_ticket_tags(ticket_id: int, tags: str) -> str:
    """
    Add tags to a ticket. Pass comma-separated tag names.
    Example: tags="ai-handled,auto-reply,order-status"
    """
    logger.info(f"[MCP] update_ticket_tags({ticket_id}, {tags})")
    if Config.MCP_READ_ONLY:
        return f"Blocked: update_ticket_tags attempted on #{ticket_id} in READ-ONLY mode."
    try:
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]
        success = freshdesk.update_ticket_tags(ticket_id, tag_list)
        return f"Tags {tag_list} added to ticket #{ticket_id}." if success else "Failed to update tags."
    except Exception as e:
        return f"Error updating tags: {str(e)}"


# ══════════════════════════════════════════════════════════════════════════════
# PHASE 1 — SHIPSTATION TOOLS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def get_order_details(order_number: str, sender_email: str = "") -> str:
    """
    Fetch live order status, tracking, and line items from ShipStation.
    Provide sender_email to validate customer identity (security gate).
    """
    logger.info(f"[MCP] get_order_details(#{order_number})")
    if sender_email:
        ownership = shipstation.check_order_ownership(sender_email, order_number)
        if ownership.get("verified") == False:
            if ownership.get("reason") == "mismatch":
                return "__EMAIL_MISMATCH__"
            return f"Security Block: {ownership.get('reason')}"
    context = shipstation.get_order_context(order_number)
    if not context:
        return f"Order #{order_number} not found in ShipStation."
    return json.dumps(context, indent=2, default=str)


@mcp.tool()
def get_tracking_info(order_number: str) -> str:
    """
    Get shipment tracking number and carrier info for an order.
    Returns carrier, tracking number, estimated delivery, and current status.
    """
    logger.info(f"[MCP] get_tracking_info(#{order_number})")
    try:
        shipment = shipstation.fetch_shipment(order_number)
        if not shipment:
            return f"No shipment found for order #{order_number}."
        result = {
            "order_number":    order_number,
            "carrier":         shipment.get("carrier_code", ""),
            "tracking_number": shipment.get("tracking_number", ""),
            "ship_date":       shipment.get("ship_date", ""),
            "estimated_delivery": shipment.get("estimated_delivery_date", ""),
            "status":          shipment.get("shipment_status", ""),
            "tracking_url":    f"https://www.aftership.com/track/{shipment.get('carrier_code','')}/{shipment.get('tracking_number','')}" if shipment.get("tracking_number") else "",
        }
        return json.dumps(result, indent=2)
    except Exception as e:
        return f"Error fetching tracking: {str(e)}"


@mcp.tool()
def check_return_eligibility(order_number: str) -> str:
    """
    Calculate if an order is eligible for return/refund/exchange.
    Rule: Returns allowed within 7 days of delivery unless FINAL SALE or International.
    """
    logger.info(f"[MCP] check_return_eligibility(#{order_number})")
    ctx = shipstation.get_order_context(order_number)
    if not ctx:
        return "Order not found. Cannot determine eligibility."
    today = date.today()
    verdict = ai._eligibility_from_shipstation(ctx, today)
    return verdict


# ══════════════════════════════════════════════════════════════════════════════
# PHASE 1 — SHOPIFY TOOLS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def check_inventory(product_name_or_style: str) -> str:
    """
    Check stock levels for all sizes and colors of a dress.
    Returns availability per variant and OOS alternatives if sold out.
    """
    logger.info(f"[MCP] check_inventory('{product_name_or_style}')")
    product = find_product_by_title_or_handle(product_name_or_style)
    if not product:
        return f"Product '{product_name_or_style}' not found in catalog."
    title    = product.get("title", product_name_or_style)
    variants = get_all_variant_inventory(product_name_or_style)
    if not variants:
        return f"Found '{title}' but no variant data available."
    res      = [f"Product: {title}"]
    in_stock = [v for v in variants if v["inventory"] > 0]
    if in_stock:
        res.append("Available Variants:")
        for v in in_stock[:15]:
            label = f"{v.get('color','')} {v.get('size','')}".strip()
            res.append(f"  - {label}: {v['inventory']} in stock")
    else:
        res.append("Status: OUT OF STOCK")
        vendor    = product.get("vendor", "")
        price_raw = product.get("variants", [{}])[0].get("price", 0)
        try: price = float(price_raw)
        except: price = None
        alts = get_oos_alternatives(vendor=vendor, price=price, exclude_title=title, limit=3)
        if alts:
            res.append("\nRecommended Alternatives:")
            for a in alts:
                res.append(f"  - {a['title']} (${a['price']}) → {a['url']}")
    return "\n".join(res)


@mcp.tool()
def search_products(query: str, limit: int = 5) -> str:
    """
    Search the Shopify product catalog by name, style, or description.
    Returns matching products with price, availability, and URL.
    """
    logger.info(f"[MCP] search_products('{query}')")
    try:
        results = semantic_product_search(query)
        if not results:
            return f"No products found matching '{query}'."
        lines = [f"Search results for '{query}':"]
        for p in (results[:limit] if isinstance(results, list) else []):
            status = "In Stock" if p.get("in_stock") else "Out of Stock"
            lines.append(f"  - {p.get('title','?')} | ${p.get('price','?')} | {status} | {p.get('url','')}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error searching products: {str(e)}"


@mcp.tool()
def get_designer_recommendations(designer_name: str, budget: str = "") -> str:
    """
    Get product recommendations for a specific designer/brand.
    Optionally filter by budget range (e.g. "50-150").
    """
    logger.info(f"[MCP] get_designer_recommendations('{designer_name}')")
    try:
        from services.shopify_product_service import get_products_by_vendor, format_designer_recommendations
        products = get_products_by_vendor(designer_name)
        if not products:
            return f"No products found for designer '{designer_name}'."
        # Filter by budget if provided
        if budget and "-" in budget:
            try:
                lo, hi = [float(x) for x in budget.split("-")]
                products = [p for p in products if lo <= float(p.get("price", 0)) <= hi]
            except Exception:
                pass
        return format_designer_recommendations(designer_name, products[:10])
    except Exception as e:
        return f"Error getting recommendations: {str(e)}"


# ══════════════════════════════════════════════════════════════════════════════
# PHASE 2 — SMART CONTEXT TOOLS
# ══════════════════════════════════════════════════════════════════════════════

@mcp.tool()
def classify_ticket(ticket_id: int) -> str:
    """
    AI-classify a ticket: returns intent, urgency score, summary,
    recommended action (auto_send/human_review/escalate/auto_close),
    and a draft reply.
    """
    logger.info(f"[MCP] classify_ticket({ticket_id})")
    try:
        thread = freshdesk.get_full_ticket_thread(ticket_id)
        if not thread:
            return f"Ticket #{ticket_id} not found."
        classification = ai.classify_ticket(thread)
        routing = route(classification, thread)
        return json.dumps({
            "ticket_id":        ticket_id,
            "intent":           classification.get("intent", ""),
            "urgency":          classification.get("urgency", 1),
            "summary":          classification.get("summary", ""),
            "recommended_action": routing.get("action", "human_review"),
            "reason":           routing.get("reason", ""),
            "draft_reply":      classification.get("draft_reply", "")[:500],
        }, indent=2)
    except Exception as e:
        return f"Error classifying ticket: {str(e)}"


@mcp.tool()
def generate_reply(ticket_id: int) -> str:
    """
    Generate a full AI-drafted reply for a ticket using all context:
    order history, product catalog, return policy, conversation thread.
    Returns the complete reply ready to review and send.
    """
    logger.info(f"[MCP] generate_reply({ticket_id})")
    try:
        thread = freshdesk.get_full_ticket_thread(ticket_id)
        if not thread:
            return f"Ticket #{ticket_id} not found."
        classification = ai.classify_ticket(thread)
        reply = ai.draft_reply(thread, classification) if hasattr(ai, 'draft_reply') else classification.get('draft_reply', '')
        if not reply:
            return "Could not generate reply — insufficient context."
        return f"DRAFT REPLY FOR TICKET #{ticket_id}:\n\n{reply}"
    except Exception as e:
        return f"Error generating reply: {str(e)}"


@mcp.tool()
def get_customer_history(email: str) -> str:
    """
    Get complete customer history: all tickets, orders, and return activity.
    Useful for identifying repeat issues or VIP customers.
    """
    logger.info(f"[MCP] get_customer_history({email})")
    try:
        # Tickets
        tickets = freshdesk._fetch_via_search(f"email:{email}", max_results=20)
        ticket_list = []
        for t in tickets[:10]:
            ticket_list.append({
                "id":      t.get("id"),
                "subject": t.get("subject", "")[:60],
                "status":  t.get("status_label", ""),
                "created": t.get("created_at", "")[:10],
            })
        # Order from ShipStation
        order = shipstation.fetch_order_with_email("", email) if hasattr(shipstation, 'fetch_order_with_email') else {}
        return json.dumps({
            "email":           email,
            "total_tickets":   len(tickets),
            "recent_tickets":  ticket_list,
            "has_open_ticket": any(t.get("status") in [2, 3] for t in tickets),
        }, indent=2)
    except Exception as e:
        return f"Error fetching customer history: {str(e)}"


@mcp.tool()
def detect_duplicate_ticket(ticket_id: int) -> str:
    """
    Check if this ticket is a duplicate of an existing open ticket
    from the same customer. Returns duplicate info if found.
    """
    logger.info(f"[MCP] detect_duplicate_ticket({ticket_id})")
    try:
        ticket = freshdesk.get_ticket_by_id(ticket_id)
        if not ticket:
            return f"Ticket #{ticket_id} not found."
        duplicates = dedup.find_duplicates_for_ticket(ticket)
        return json.dumps({
            "is_duplicate": len(duplicates) > 0,
            "duplicate_count": len(duplicates),
            "duplicate_ticket_ids": [d.get('id') for d in duplicates[:3]],
        }, indent=2)
    except Exception as e:
        return f"Error checking duplicates: {str(e)}"


@mcp.tool()
def route_ticket(ticket_id: int) -> str:
    """
    Get the recommended routing decision for a ticket:
    auto_send / human_review / escalate / auto_close.
    Returns action + full reasoning.
    """
    logger.info(f"[MCP] route_ticket({ticket_id})")
    if Config.MCP_READ_ONLY:
        return f"Blocked: route_ticket attempted on #{ticket_id} in READ-ONLY mode."
    try:
        thread = freshdesk.get_full_ticket_thread(ticket_id)
        if not thread:
            return f"Ticket #{ticket_id} not found."
        classification = ai.classify_ticket(thread)
        routing = route(classification, thread)
        return json.dumps(routing, indent=2)
    except Exception as e:
        return f"Error routing ticket: {str(e)}"


# ══════════════════════════════════════════════════════════════════════════════
# PHASE 3 — RESOURCES (read-only context for Claude)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.resource("policies://return-policy")
def return_policy() -> str:
    """Store return and refund policy."""
    return """
THE DRESS OUTLET — RETURN & REFUND POLICY

Eligibility:
- Returns accepted within 7 days of confirmed delivery date
- Item must be unworn, unwashed, with all original tags attached
- Final Sale items: NOT eligible for return or exchange
- International orders: NOT eligible for return

Process:
1. Customer requests return within 7-day window
2. Agent verifies order via ShipStation delivery date
3. Issue return authorization if eligible
4. Customer ships back at their expense
5. Refund processed within 5-7 business days of receiving item

Exchanges:
- Exchanges for different size/color accepted within 7 days
- Subject to availability

Damaged/Wrong Items:
- Report within 48 hours of delivery with photo evidence
- Full replacement or refund regardless of Final Sale status
"""


@mcp.resource("policies://shipping")
def shipping_policy() -> str:
    """Store shipping policy and timelines."""
    return """
THE DRESS OUTLET — SHIPPING POLICY

Standard Shipping: 5-7 business days
Expedited Shipping: 2-3 business days
Overnight: Next business day (order by 12PM EST)

Processing Time: 1-2 business days before shipment
Tracking: Provided via email once shipped

International:
- Ships to select countries
- 10-21 business days
- Customer responsible for customs/duties
- No returns accepted on international orders

Lost Package:
- Contact us after 10 days past estimated delivery
- We will investigate with carrier and reship or refund
"""


@mcp.resource("policies://sizing")
def sizing_guide() -> str:
    """Size guide and fit recommendations."""
    return """
THE DRESS OUTLET — SIZE GUIDE

General Fit Advice:
- When between sizes, size up for comfort
- Stretch fabrics (scuba crepe, jersey): true to size
- Structured fabrics (taffeta, brocade): may need to size up
- Petite options available for heights under 5'4"

Size Chart (approximate):
Size 0:  Bust 32", Waist 25", Hip 35"
Size 2:  Bust 33", Waist 26", Hip 36"
Size 4:  Bust 34", Waist 27", Hip 37"
Size 6:  Bust 35", Waist 28", Hip 38"
Size 8:  Bust 36", Waist 29", Hip 39"
Size 10: Bust 37.5", Waist 30.5", Hip 40.5"
Size 12: Bust 39", Waist 32", Hip 42"
Size 14: Bust 41", Waist 34", Hip 44"
Size 16: Bust 43", Waist 36", Hip 46"

Plus sizes available in select styles.
"""


@mcp.resource("catalog://featured-designers")
def featured_designers() -> str:
    """List of featured designer brands."""
    return """
FEATURED DESIGNERS AT THE DRESS OUTLET:
- Maggy London
- Donna Morgan
- London Times
- Betsy & Adam
- Alex Evenings
- Adrianna Papell
- JS Collections
- Eliza J
- Vince Camuto
"""


# ══════════════════════════════════════════════════════════════════════════════
# PHASE 3 — PROMPTS (reusable templates for Claude)
# ══════════════════════════════════════════════════════════════════════════════

@mcp.prompt()
def handle_return_request(order_number: str, customer_name: str, reason: str) -> str:
    """Generate a structured prompt for handling a return request."""
    return f"""
You are handling a return request for The Dress Outlet.

Customer: {customer_name}
Order: #{order_number}
Reason: {reason}

Steps:
1. Use get_order_details("{order_number}") to verify the order
2. Use check_return_eligibility("{order_number}") to check if eligible
3. If eligible: draft a friendly reply with return instructions
4. If not eligible: draft a polite explanation citing the 7-day policy
5. Use reply_to_ticket() to send the response

Always be empathetic and solution-oriented.
"""


@mcp.prompt()
def handle_order_inquiry(order_number: str, customer_name: str) -> str:
    """Generate a structured prompt for handling an order status inquiry."""
    return f"""
You are handling an order status inquiry for The Dress Outlet.

Customer: {customer_name}
Order: #{order_number}

Steps:
1. Use get_order_details("{order_number}") to get order status
2. Use get_tracking_info("{order_number}") to get tracking details
3. Draft a helpful reply with current status and tracking link
4. If order is delayed, acknowledge and apologize
5. Use reply_to_ticket() to send the response
"""


@mcp.prompt()
def handle_product_question(product_query: str, customer_name: str) -> str:
    """Generate a prompt for handling product/sizing questions."""
    return f"""
You are helping a customer with a product question at The Dress Outlet.

Customer: {customer_name}
Question about: {product_query}

Steps:
1. Use search_products("{product_query}") to find relevant items
2. Use check_inventory() on matching products for availability
3. Reference the sizing guide resource if size-related
4. Provide helpful recommendations with specific product details
5. If OOS, use get_oos_alternatives to suggest similar items
"""


# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    logger.info("Starting Enhanced MCP Server for The Dress Outlet...")
    logger.info("Tools available:")
    logger.info("  Freshdesk: get_ticket, list_open_tickets, list_unassigned_tickets,")
    logger.info("             reply_to_ticket, add_private_note, close_ticket, update_ticket_tags")
    logger.info("  ShipStation: get_order_details, get_tracking_info, check_return_eligibility")
    logger.info("  Shopify: check_inventory, search_products, get_designer_recommendations")
    logger.info("  AI/Smart: classify_ticket, generate_reply, get_customer_history,")
    logger.info("            detect_duplicate_ticket, route_ticket")
    logger.info("  Resources: return-policy, shipping, sizing, featured-designers")
    logger.info("  Prompts: handle_return_request, handle_order_inquiry, handle_product_question")
    mcp.run()
