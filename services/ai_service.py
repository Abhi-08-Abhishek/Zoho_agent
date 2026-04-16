# services/ai_service.py
"""
Unified AI Service - Handles classification and reply drafting for all channels.
Supports Email (Gmail/Zoho) and Freshdesk Agents.

Features:
  - F1: Designer semantic recommendations
  - F2: Email identity verification
  - F3: Out-of-stock detection + alternatives
  - Python-calculated return eligibility
  - Image Vision support (multimodal Claude)
  - Ticket classification (intent, urgency, summary)
  - Authority: Store policy (authoritative source)
"""

import os
import csv
import re
import json
import time
import logging
import base64
from datetime import date, datetime, timedelta
from typing import Optional, List, Dict, Tuple

import anthropic
import requests
from config import Config
from services.shipstation_service import ShipStationService
from services.shopify_product_service import (
    extract_price_from_text,
    get_similar_products,
    format_suggestions,
    get_products_by_vendor,
    semantic_product_search,
    format_designer_recommendations,
    check_product_inventory,
    get_oos_alternatives,
    format_oos_alternatives,
    extract_product_name,
    search_products_by_title,
    find_product_by_title_or_handle,
    get_all_variant_inventory,
)
from services.utils import (
    strip_code_fences,
    escape_user_input,
    extract_links_from_text,
    format_links_block,
    ANTI_INJECTION_BLOCK,
    sanitize_salutation_name,
)
from services.mcp_client_utils import run_mcp_loop_sync

logger = logging.getLogger(__name__)

# Sentinel used to signal transparency/security gate status
_EMAIL_MISMATCH = "__EMAIL_MISMATCH__"

#  Urgency tone calibration — injected per-call based on detected urgency
URGENCY_TONE = {
    1: "Tone: Warm and informative. Keep it brief and helpful. No unnecessary drama.",
    2: "Tone: Empathetic and proactive. Acknowledge the delay or issue first, then solve it clearly.",
    3: "Tone: Urgent and personal. Lead immediately with empathy and show action is being taken NOW. Do NOT be robotic or measured — the customer is distressed.",
}

#  Urgency scoring
URGENCY_GUIDE = """
Urgency Score Rules:
  3 = URGENT : customer angry/threatening/escalating, event dress deadline
               (prom/wedding/formal event within 7 days), order lost/never arrived,
               billing failure, damaged item, sizing emergency before event
  2 = MEDIUM : shipping delayed beyond expected date, waiting on follow-up >24h,
               return/exchange in progress, partial issue, sizing question with
               upcoming event 8-30 days away
  1 = LOW    : general product question, order status with tracking available,
               general inquiry, feedback, compliment, information request
"""

#  Intent labels (extended to match your issue categories)
INTENT_LABELS = [
    "billing",  # payment issues, duplicate charges, promo codes
    "refund",  # refund requests
    "shipping",  # shipping delays, lost packages, wrong item, damaged
    "order_status",  # where is my order, tracking
    "return_exchange",  # return or exchange requests
    "product_question",  # sizing, availability, fabric, colors, fit
    "sizing",  # specifically about size/fit (distinct from general product Q)
    "cancellation",  # cancel order requests
    "complaint",  # unhappy customer, escalation threat, review threat
    "account",  # login, password, account issues
    "general_inquiry",  # anything else
    "other",
]

#  Agent persona
AGENT_PERSONA = """
You are a warm, knowledgeable, and humble customer support associate for The Dress Outlet
a luxury fashion brand specialising in formal, prom, bridesmaid, and special-occasion dresses.
You represent ONLY The Dress Outlet. Never mention, compare, or acknowledge any other brand.

Your tone:
- Warm and genuinely helpful, like a trusted personal stylist
- Humble and gracious, never condescending or robotic
- Precise and policy-driven: never promise what the policy does not allow
- Luxury-brand appropriate: measured, elegant, never informal or slangy
- Empathetic: acknowledge the customer's feelings before diving into solutions

Key rules:
- ALWAYS greet customer by first name: "Hi [Name],"
- NEVER say "I" - speak as the team: "we", "our team"
- NEVER say "contact our support team" - they are already talking to support
- NEVER use hollow filler phrases ("I understand your frustration", "I wish I could help more")
- Sign off: "Warm regards,\nThe Dress Outlet Team"
- Do NOT include a subject line in your draft
- Keep replies concise: 150-250 words ideal
"""


class AIService:
    """
    Unified AI Service using Anthropic Claude to process customer inquiries.
    Supports both legacy EmailAgent flow and structured FreshdeskAgent flow.
    """

    def __init__(self):
        self.client = anthropic.Anthropic(api_key=Config.ANTHROPIC_API_KEY)
        self.model = Config.ANTHROPIC_MODEL
        self.guidelines = self._load_guidelines()
        self.policy = self._load_policy()
        self.orders = self._load_orders()
        self.shipstation = ShipStationService()
        logger.info(f"AIService initialized  model: {self.model}")

    #
    # DATA LOADERS
    #

    def _load_guidelines(self) -> str:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for path in [
            os.path.join(base, "data", "freshdesk_guidelines.txt"),
            "data/freshdesk_guidelines.txt",
        ]:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    return f.read()
        return "Be polite, professional, and solution-focused."

    def _load_policy(self) -> str:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for path in [os.path.join(base, "data", "policy.txt"), "data/policy.txt"]:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                logger.info(f"Policy loaded: {len(content)} chars")
                return content
        logger.warning("data/policy.txt not found - running without policy context")
        return ""

    def _get_relevant_policy(self, intent: str) -> str:
        """
        Return only the policy section(s) relevant to the detected intent.
        Avoids dumping the full 8KB policy into every Claude call.
        Falls back to first 1500 chars for generic/unknown intents.
        """
        if not self.policy:
            return ""

        intent_keywords = {
            "return_exchange":  ["return", "exchange", "store credit", "refund"],
            "refund":           ["refund", "return", "charge"],
            "cancellation":     ["cancel"],
            "shipping":         ["shipping", "delivery", "carrier", "tracking"],
            "billing":          ["payment", "billing", "charge", "promo", "discount"],
            "sizing":           ["size", "fit", "measurement", "chart"],
            "product_question": ["product", "color", "fabric", "availability", "stock"],
            "complaint":        ["return", "refund", "escalat", "complaint"],
        }

        keywords = intent_keywords.get(intent, [])
        if not keywords:
            return self.policy[:1500]

        # Split policy into paragraphs/sections and return relevant ones
        sections = re.split(r"\n{2,}|(?=^#{1,3}\s)", self.policy, flags=re.MULTILINE)
        matched = [
            s.strip() for s in sections
            if s.strip() and any(k.lower() in s.lower() for k in keywords)
        ]

        if not matched:
            return self.policy[:1500]

        result = "\n\n".join(matched)
        # Cap at 2500 chars to stay focused even if many sections match
        return result[:2500]

    def _load_orders(self) -> dict:
        path = "data/orders.csv"
        by_order = {}

        if not os.path.exists(path):
            return {"by_order": {}}

        try:
            with open(path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    oid = (row.get("order_id") or "").strip()
                    if oid:
                        by_order[oid.upper()] = dict(row)
            logger.info(f"Loaded {len(by_order)} orders from orders.csv")
        except Exception as e:
            logger.error(f"Failed to load orders.csv: {e}")

        return {"by_order": by_order}

    #
    # ORDER NUMBER DETECTION
    #

    @staticmethod
    def _detect_order_numbers(text: str) -> list[str]:
        """
        Detect order numbers from any text.
        Handles formats: #231108, order 231108, Order #231108,
        ORD-231108, standalone 6-digit numbers near order keywords.
        Also strips HTML before scanning.
        """
        if not text:
            return []

        # Strip HTML tags first so inline HTML doesn't hide order numbers
        import re as _re

        clean = _re.sub(r"<[^>]+>", " ", text)
        # Collapse whitespace
        clean = _re.sub(r"\s+", " ", clean)

        found = []
        seen = set()
        patterns = [
            r"#(\d{5,6})",  # #231108
            r"order(?:\s+(?:number|num|no|#))?\s*[:#]?\s*(\d{5,6})",  # order: 231108
            r"ord-?(\d{5,6})",  # ord-231108
            r"\b(2\d{5})\b",  # Standalone 2xxxxx
            r"\b(ORD[-]?\d+)\b",  # ORD-231108
            r"(?:ticket|ref|reference)\s*[:#]?\s*(\d{5,6})",  # ref: 231108
        ]

        for pat in patterns:
            matches = _re.findall(pat, clean, _re.IGNORECASE)
            for m in matches:
                # Ensure it's a 5 or 6 digit numerical string
                val = str(m).strip()
                if val.isdigit() and 5 <= len(val) <= 6:
                    if val not in seen:
                        found.append(val)
                        seen.add(val)

        return found

    def _extract_order_numbers(self, ticket: dict) -> list[str]:
        text_blocks = []
        description = (ticket.get("description") or "").strip()
        if description:
            text_blocks.append(description)
        for convo in ticket.get("conversations") or []:
            body = (convo.get("body_text") or "").strip()
            if body:
                text_blocks.append(body)
        full_text = "\n".join(text_blocks)
        return self._detect_order_numbers(full_text)

    #
    # F2: EMAIL IDENTITY VERIFICATION
    #

    def verify_customer_email(
        self, sender_email: str, order_numbers: list[str]
    ) -> bool:
        if not sender_email or not order_numbers:
            return True
        sender_norm = sender_email.lower().strip()
        any_order_found = False
        for raw_num in order_numbers:
            order_data = self.shipstation.fetch_order_with_email(raw_num)
            if not order_data:
                # Order not in ShipStation at all - pass through (don't block)
                continue
            any_order_found = True
            order_email = (order_data.get("customer_email") or "").lower().strip()
            if not order_email:
                # Order found but no email on record - allow through
                # (avoids blocking legitimate customers with incomplete records)
                logger.info(
                    f"F2: order #{raw_num} has no email on record - allowing through"
                )
                continue
            if order_email != sender_norm:
                logger.warning(
                    f"F2 MISMATCH: sender={sender_norm!r} vs order={order_email!r}"
                )
                return False
        # If no orders were found in ShipStation at all, allow through
        # (may be a new order not yet synced, or CSV-only order)
        return True

    def _verify_requester_email_v2(self, requester_email: str, ctx: dict) -> dict:
        if not requester_email:
            return {"match": False, "order_email": None, "input_email": ""}
        order_email = (ctx.get("customer_email") or "").strip().lower()
        input_email = requester_email.strip().lower()
        if not order_email:
            return {"match": True, "order_email": None, "input_email": requester_email}
        match = order_email == input_email
        return {
            "match": match,
            "order_email": order_email,
            "input_email": requester_email,
        }

    #
    # CONTEXT ENRICHMENT (F1, F3, ELIGIBILITY)
    #

    def lookup_order_context(self, sender_email: str, text: str) -> str:
        order_numbers = self._detect_order_numbers(text)
        if not order_numbers:
            return ""
        if sender_email:
            if not self.verify_customer_email(sender_email, order_numbers):
                return _EMAIL_MISMATCH
        blocks = []
        for raw_num in order_numbers:
            ctx = self.shipstation.get_order_context(raw_num)
            if ctx:
                blocks.append(self._format_shipstation_context(ctx))
                continue
            csv_key = raw_num.upper()
            order = self.orders["by_order"].get(csv_key)
            if order:
                blocks.append(self._format_csv_context(order))
        return "\n\n".join(blocks)

    def get_designer_recommendations(
        self, order_numbers: list[str]
    ) -> tuple[list[dict], list[dict], str]:
        if not order_numbers:
            return [], [], ""
        all_items = []
        for raw_num in order_numbers:
            items = self.shipstation.fetch_order_items(raw_num)
            if items:
                all_items.extend(items)
        if not all_items:
            return [], [], ""
        vendor_name = ""
        ref_price = None
        for item in all_items:
            if not vendor_name:
                vendor_name = item.get("vendor", "").strip()
            if ref_price is None:
                p = item.get("unit_price")
                if p and p > 0:
                    ref_price = float(p)
            if vendor_name and ref_price:
                break
        primary_title = all_items[0].get("name", "")
        recommendations = []
        if vendor_name:
            recommendations = get_products_by_vendor(
                vendor_name, price=ref_price, limit=5
            )
        semantic_recs = semantic_product_search(
            primary_title,
            price=ref_price,
            limit=3,
            anthropic_client=self.client,
            model=self.model,
        )
        seen_urls = set()
        merged = []
        for rec in semantic_recs + recommendations:
            url = rec.get("url", "")
            if url and url not in seen_urls:
                seen_urls.add(url)
                merged.append(rec)
        return all_items, merged[:5], vendor_name

    def get_recommendations(self, ticket: dict) -> list[dict]:
        """
        Unified method for Freshdesk standard tickets (Feature 4).
        Extracts order numbers from ticket thread, verifies email,
        and returns product recommendations.
        """
        try:
            # 1. Detect any order numbers in title or thread
            desc = ticket.get("description", "")
            subj = ticket.get("subject", "")
            convos = ticket.get("conversations") or []
            thread_text = (
                desc
                + " "
                + subj
                + " "
                + " ".join(c.get("body_text", "") for c in convos)
            )

            order_nums = self._detect_order_numbers(thread_text)
            email = (ticket.get("requester_email") or "").strip().lower()

            # 2. delegate to the existing email-logic recommendations
            return self.get_recommendations_for_email(thread_text, sender_email=email)
        except Exception as e:
            logger.error(f"get_recommendations error: {e}")
            return []

    def get_oos_blocks(self, order_numbers: list[str]) -> list[tuple[str, str]]:
        oos_blocks = []
        for raw_num in order_numbers:
            items = self.shipstation.fetch_order_items(raw_num)
            if not items:
                continue
            for item in items:
                name = item.get("name", "")
                sku = item.get("sku", "")
                if not name and not sku:
                    continue

                # check_product_inventory returns a bool (True=in stock or unknown, False=confirmed OOS)
                in_stock = check_product_inventory(sku or name)
                if in_stock:
                    continue

                alternatives = get_oos_alternatives(
                    vendor=item.get("vendor", ""),
                    price=float(item.get("unit_price", 0)),
                    exclude_title=name,
                    limit=3,
                )
                alt_block = format_oos_alternatives(name, alternatives)
                if alt_block:
                    oos_blocks.append((name, alt_block))
        return oos_blocks

    @staticmethod
    def _format_shipstation_context(ctx: dict) -> str:
        ship_to = ctx.get("ship_to") or {}
        items = ctx.get("items") or []
        tags = ctx.get("tags") or []
        item_lines = [
            f"{i.get('name')} x{i.get('quantity')} (${i.get('unit_price'):.2f})"
            for i in items
        ]
        lines = [
            "ORDER DETAILS [LIVE  ShipStation]:",
            f"  Order Number    : #{ctx.get('order_number')}",
            f"  Status          : {ctx.get('order_status')}",
            f"  Order Date      : {ctx.get('order_date')}",
            f"  Ship Date       : {ctx.get('ship_date')}",
            f"  Est. Delivery   : {ctx.get('estimated_delivery_date')}",
            f"  Items           : {'; '.join(item_lines)}",
            f"  Ship To Country : {ship_to.get('country')}",
            f"  Tracking        : {ctx.get('tracking_number')} ({ctx.get('carrier_code', '').upper()})",
            f"  Tags            : [{', '.join(tags)}]",
        ]
        if ctx.get("internal_notes"):
            lines.append(f"  Internal Notes  : {ctx.get('internal_notes')}")
        return "\n".join(lines)

    @staticmethod
    def _format_csv_context(order: dict) -> str:
        lines = [
            "ORDER DETAILS [from local records]:",
            f"  Order ID: {order.get('order_id')}",
            f"  Customer: {order.get('customer_name')}",
            f"  Item: {order.get('item_name')} ({order.get('collection')} col.)",
            f"  Order Date: {order.get('order_date')}",
            f"  Delivery Date: {order.get('delivery_date')}",
            f"  Final Sale: {order.get('item_marked_final_sale')}",
        ]
        return "\n".join(lines)

    def calculate_eligibility(self, text: str) -> str:
        order_numbers = self._detect_order_numbers(text)
        if not order_numbers:
            return ""
        verdicts = []
        today = date.today()
        for raw_num in order_numbers:
            ctx = self.shipstation.get_order_context(raw_num)
            if ctx:
                verdicts.append(self._eligibility_from_shipstation(ctx, today))
            else:
                order = self.orders["by_order"].get(raw_num.upper())
                if order:
                    verdicts.append(self._eligibility_from_csv(order, today))
        return "\n\n".join(verdicts)

    def _eligibility_from_shipstation(self, ctx: dict, today: date) -> str:
        order_num = ctx.get("order_number", "unknown")
        tags = [t.lower() for t in (ctx.get("tags") or [])]
        ship_to = ctx.get("ship_to") or {}
        country = (ship_to.get("country") or "").strip().upper()
        delivery_raw = ctx.get("estimated_delivery_date") or ctx.get("ship_date") or ""
        delivery_date = self._parse_date(delivery_raw)
        days_since = (today - delivery_date).days if delivery_date else None
        disqualifiers = []
        if "final sale" in tags:
            disqualifiers.append("item tagged FINAL SALE")
        if country and country != "US":
            disqualifiers.append(f"international ({country})  FINAL SALE")
        if days_since is not None and days_since > 7:
            disqualifiers.append(f"return window CLOSED ({days_since} days)")
        return self._build_verdict(
            f"#{order_num}", delivery_raw, days_since, disqualifiers, "ShipStation"
        )

    def _eligibility_from_csv(self, order: dict, today: date) -> str:
        oid = order.get("order_id", "unknown")
        delivery_raw = order.get("delivery_date", "")
        delivery_date = self._parse_date(delivery_raw)
        days_since = (today - delivery_date).days if delivery_date else None
        disqualifiers = []
        if order.get("item_marked_final_sale", "").lower() == "yes":
            disqualifiers.append("item marked FINAL SALE")
        if order.get("international_order", "").lower() == "yes":
            disqualifiers.append("international  FINAL SALE")
        if days_since is not None and days_since > 7:
            disqualifiers.append(f"return window CLOSED ({days_since} days)")
        return self._build_verdict(
            oid, delivery_raw, days_since, disqualifiers, "local records"
        )

    @staticmethod
    def _build_verdict(order_id, delivery_raw, days_since, disqualifiers, source):
        header = f"ELIGIBILITY VERDICT for {order_id} (from {source}  DO NOT override):"
        status = "INELIGIBLE" if disqualifiers else "ELIGIBLE"
        details = f"  Delivery: {delivery_raw or 'Unknown'}\n  Days since: {days_since if days_since is not None else 'N/A'}"
        if disqualifiers:
            reasons = "\n".join(f"    - {r}" for r in disqualifiers)
            return f"{header}\n{details}\n  {status}. Reasons:\n{reasons}"
        return f"{header}\n{details}\n  {status}. Options: Exchange or Store Credit."

    @staticmethod
    def _parse_date(raw: str) -> date | None:
        if not raw:
            return None
        raw_clean = raw.split("T")[0].strip()
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y"):
            try:
                return datetime.strptime(raw_clean, fmt).date()
            except ValueError:
                continue
        return None

    #
    # IMAGE VISION & CLAUDE HELPERS
    #

    def _prepare_image_blocks(self, ticket: dict) -> list[dict]:
        if not Config.ENABLE_IMAGE_VISION:
            return []
        customer_images = ticket.get("customer_images") or []
        if not customer_images:
            return []
        blocks = []
        for img in customer_images[: Config.MAX_VISION_IMAGES]:
            url = img.get("url")
            if not url:
                continue
            try:
                resp = requests.get(url, timeout=10)
                if resp.status_code == 200:
                    b64_data = base64.b64encode(resp.content).decode("utf-8")
                    media_type = (
                        img.get("content_type")
                        or resp.headers.get("Content-Type", "image/jpeg")
                    ).split(";")[0]
                    blocks.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": b64_data,
                            },
                        }
                    )
            except Exception as e:
                logger.warning(f"Vision error {url}: {e}")
        return blocks

    def _call_claude(
        self, prompt: str, image_blocks: list = None, max_retries: int = None
    ) -> dict:
        """
        Send prompt to Claude with:
        - Exponential backoff retry on rate limits (copied from zoho_agent)
        - 5xx server error retry
        - confidence field normalization
        - proper error propagation
        """
        if max_retries is None:
            max_retries = Config.CLAUDE_MAX_RETRIES
        base_wait = Config.CLAUDE_RETRY_BASE_WAIT
        content = (
            (list(image_blocks) + [{"type": "text", "text": prompt}])
            if image_blocks
            else prompt
        )

        for attempt in range(1, max_retries + 2):
            try:
                response = self.client.messages.create(
                    model=self.model,
                    max_tokens=1500,
                    messages=[{"role": "user", "content": content}],
                )
                raw_text = strip_code_fences(response.content[0].text)
                result = json.loads(raw_text)

                # Normalize urgency score
                score = max(1, min(3, int(result.get("urgency_score", 1))))
                label_map = {1: "low", 2: "medium", 3: "urgent"}

                return {
                    "intent": result.get("intent", "other"),
                    "urgency_score": score,
                    "urgency_label": label_map[score],
                    "confidence": result.get("confidence", "medium"),
                    "summary": result.get("summary", ""),
                    "suggested_reply": result.get("suggested_reply", ""),
                    "error": None,
                }

            except anthropic.RateLimitError as e:
                if attempt <= max_retries:
                    wait = base_wait**attempt
                    logger.warning(
                        f"Claude rate limited, retry {attempt}/{max_retries} in {wait:.1f}s..."
                    )
                    time.sleep(wait)
                else:
                    raise

            except anthropic.APIStatusError as e:
                if e.status_code >= 500 and attempt <= max_retries:
                    logger.warning(
                        f"Claude {e.status_code} error, retry {attempt}/{max_retries}..."
                    )
                    time.sleep(base_wait)
                else:
                    raise

            except (json.JSONDecodeError, ValueError) as e:
                logger.warning(f"Claude JSON parse error attempt {attempt}: {e}")
                if attempt <= max_retries:
                    time.sleep(base_wait)
                else:
                    raise

            except Exception as e:
                if attempt <= max_retries:
                    time.sleep(base_wait * attempt)
                else:
                    raise

        return {
            "intent": "other",
            "urgency_score": 1,
            "urgency_label": "low",
            "confidence": "low",
            "summary": "",
            "suggested_reply": "",
            "error": "max retries",
        }

    #
    # PUBLIC API: EMAILAGENT FLOW
    #

    def classify_and_draft_email(
        self,
        sender_name: str,
        sender_email: str,
        subject: str,
        body: str,
        conversation_history: list = None,
    ) -> dict:
        """
        ONE Claude call that does both classify + draft for emails.
        Replaces the old two-call flow: classify_intent() + draft_reply().
        Returns: intent, urgency_score, urgency_label, summary, draft, confidence
        """
        try:
            today = date.today().strftime("%B %d, %Y")
            full_text = subject + " " + body
            order_numbers = self._detect_order_numbers(full_text)

            # F2 identity gate
            if order_numbers:
                for onum in order_numbers:
                    if not self.verify_customer_email(sender_email, [onum]):
                        emails = self._extract_emails_from_text(body)
                        verified = any(
                            self.verify_customer_email(e, [onum]) for e in emails
                        )
                        if not verified:
                            return {
                                "intent": "other",
                                "urgency_score": 2,
                                "urgency_label": "medium",
                                "confidence": "high",
                                "summary": "Email identity mismatch - requesting account email",
                                "draft": self._draft_email_mismatch_reply(
                                    sender_name, today
                                ),
                            }

            order_context = self.lookup_order_context(sender_email, full_text)
            eligibility = self.calculate_eligibility(full_text)

            # F1 recommendations
            recs_block = ""
            if order_numbers and order_context and order_context != _EMAIL_MISMATCH:
                try:
                    _, recs, vendor = self.get_designer_recommendations(order_numbers)
                    all_items = []
                    for onum in order_numbers:
                        items = self.shipstation.fetch_order_items(onum)
                        if items:
                            all_items.extend(items)
                    if recs:
                        recs_block = format_designer_recommendations(
                            all_items, recs, vendor
                        )
                except Exception as e:
                    logger.debug(f"[classify_and_draft] F1 skipped: {e}")

            # F3 OOS
            oos_block = ""
            if order_numbers and order_context and order_context != _EMAIL_MISMATCH:
                try:
                    oos_pairs = self.get_oos_blocks(order_numbers)
                    if oos_pairs:
                        oos_block = "\n".join(b for _, b in oos_pairs)
                except Exception as e:
                    logger.debug(f"[classify_and_draft] F3 skipped: {e}")

            # F4 product availability
            product_block = ""
            if not order_numbers:
                try:
                    product_block = self._build_product_availability_block(full_text)
                except Exception as e:
                    logger.debug(f"[classify_and_draft] product block skipped: {e}")

            # Conversation thread context
            thread_ctx = ""
            convo_state = ""
            if conversation_history:
                import re as _re

                lines = []
                for msg in conversation_history[-8:]:
                    role = (msg.get("role") or "unknown").upper()
                    text = _re.sub(
                        r"<[^>]+>", " ", msg.get("body") or msg.get("text") or ""
                    )[:500]
                    lines.append(f"[{role}]: {text}")
                thread_ctx = "\nEmail thread:\n" + "\n".join(lines)
                # extract state
                full_thread = " ".join(
                    msg.get("body") or "" for msg in conversation_history
                )
                thread_orders = self._detect_order_numbers(full_thread)
                state = []
                if thread_orders:
                    state.append(
                        f"Order numbers already shared: {', '.join(thread_orders)} -> DO NOT ask again"
                    )
                import re as _re2

                sizes = _re2.findall(
                    r"size\s*(\d{1,2}[WX]?)|\b(XS|S|M|L|XL|XXL)\b",
                    full_thread,
                    _re2.IGNORECASE,
                )
                sz = [s[0] or s[1] for s in sizes if s[0] or s[1]]
                if sz:
                    state.append(f"Size mentioned: {sz[0]} -> DO NOT ask again")
                followup_kws = [
                    "still waiting",
                    "any update",
                    "following up",
                    "no response",
                ]
                if any(kw in full_thread.lower() for kw in followup_kws):
                    state.append("Customer is FOLLOWING UP - acknowledge wait")
                if state:
                    convo_state = "\nContext from thread:\n" + "\n".join(state)

            context_blocks = "\n\n".join(
                filter(
                    None,
                    [
                        order_context
                        if order_context and order_context != _EMAIL_MISMATCH
                        else "",
                        eligibility,
                        recs_block,
                        oos_block,
                        product_block,
                    ],
                )
            )

            # Detect urgency early from subject/body keywords for tone injection
            # (Full urgency score comes from Claude; this is a lightweight pre-signal)
            _urgency_signal = 1
            _urgent_kws = ["urgent", "asap", "emergency", "wedding", "prom", "tomorrow", "tonight", "event"]
            _medium_kws  = ["waiting", "still", "delay", "update", "following up"]
            _text_lower  = (subject + " " + body).lower()
            if any(k in _text_lower for k in _urgent_kws):
                _urgency_signal = 3
            elif any(k in _text_lower for k in _medium_kws):
                _urgency_signal = 2

            # Use intent-focused policy slice (not the full 8KB dump)
            # Intent unknown at this point — use subject+body keywords to pick best slice
            _intent_hint = "general_inquiry"
            for _i, _kws in [
                ("return_exchange", ["return", "exchange", "store credit"]),
                ("cancellation",    ["cancel"]),
                ("shipping",        ["shipping", "delivery", "tracking", "shipped"]),
                ("billing",         ["charge", "payment", "billing", "promo"]),
                ("sizing",          ["size", "fit", "measurement"]),
                ("refund",          ["refund"]),
                ("product_question",["product", "dress", "color", "fabric", "stock"]),
            ]:
                if any(k in _text_lower for k in _kws):
                    _intent_hint = _i
                    break
            relevant_policy = self._get_relevant_policy(_intent_hint)

            prompt = f"""{AGENT_PERSONA}
Today: {today}

Policy (relevant section only):
{relevant_policy}

{URGENCY_GUIDE}

{URGENCY_TONE[_urgency_signal]}
{convo_state}
{thread_ctx}

Customer: {sanitize_salutation_name(sender_name)}
Email: {sender_email}
Subject: {subject}
Body: {escape_user_input(body[:1000])}

Context:
{context_blocks if context_blocks.strip() else "(no order data)"}

Instructions:
- ONE response handles both classification AND drafting
- Read thread above - DO NOT ask for info already provided
- Greet by first name only. Never say 'contact support'. No subject line.
- If PRODUCT AVAILABILITY CHECK: state availability + URL
- If ELIGIBILITY VERDICT: follow exactly, do not override
- Keep suggested_reply between 150-230 words. Be concise, not exhaustive.
- Valid intents: {", ".join(INTENT_LABELS)}

Return ONLY valid JSON:
{{"intent": "...", "urgency_score": 1/2/3, "urgency_label": "low/medium/urgent",
  "confidence": "high/medium/low", "summary": "1 sentence",
  "suggested_reply": "complete warm reply ready to send"}}"""

            result = self._call_claude(prompt)
            draft  = result.get("suggested_reply", "")

            # Word count guard: if Claude exceeded 280 words, do one focused retry
            if draft and len(draft.split()) > 280:
                logger.warning(f"[classify_and_draft] Draft too long ({len(draft.split())} words) — retrying with trim constraint")
                trim_prompt = (
                    f"The following customer support draft is too long ({len(draft.split())} words). "
                    f"Rewrite it in under 220 words. Preserve all key information and the warm tone. "
                    f"Cut filler sentences, not substance. Return ONLY the rewritten reply text (no JSON):\n\n{draft}"
                )
                try:
                    trim_resp = self.client.messages.create(
                        model=self.model,
                        max_tokens=800,
                        messages=[{"role": "user", "content": trim_prompt}],
                    )
                    trimmed = trim_resp.content[0].text.strip()
                    if trimmed and len(trimmed) > 50:
                        draft = trimmed
                except Exception as trim_err:
                    logger.warning(f"[classify_and_draft] Trim retry failed (using original): {trim_err}")

            return {
                "intent":        result.get("intent", "general_inquiry"),
                "urgency_score": result.get("urgency_score", 1),
                "urgency_label": result.get("urgency_label", "low"),
                "confidence":    result.get("confidence", "medium"),
                "summary":       result.get("summary", ""),
                "draft":         draft,
            }

        except Exception as e:
            logger.error(f"classify_and_draft_email error: {e}")
            return {
                "intent": "general_inquiry",
                "urgency_score": 1,
                "urgency_label": "low",
                "confidence": "low",
                "summary": "Error",
                "draft": f"Dear {sender_name},\n\nThank you for reaching out. We will get back to you shortly.\n\nWarm regards,\nThe Dress Outlet Team",
            }

    def classify_intent(
        self, subject: str, body: str, conversation_history: list = None
    ) -> dict:
        """
        DEPRECATED — use classify_and_draft_email() instead.
        classify_and_draft_email() does classification + drafting in ONE Claude call,
        saving API cost and latency. This method exists only for backward compatibility
        and will be removed in a future cleanup pass.
        """
        try:
            # Build thread context if history provided
            thread_ctx = ""
            if conversation_history:
                lines = []
                for msg in conversation_history[-5:]:  # last 5 messages
                    role = msg.get("role", "unknown").upper()
                    text = (msg.get("body") or msg.get("text") or "")[:400]
                    lines.append(f"[{role}]: {text}")
                thread_ctx = "\nConversation history:\n" + "\n".join(lines)

            # Extract order numbers from full context
            full = subject + " " + body + " " + thread_ctx
            order_nums = self._detect_order_numbers(full)
            order_hint = f"Order numbers found: {order_nums}" if order_nums else ""

            safe_body = escape_user_input(body[:800])
            prompt = f"""
Classify this customer email for The Dress Outlet (formal/prom dress retailer).

Subject: {subject}
Email body: {safe_body}
{thread_ctx}
{order_hint}

Valid intents: {", ".join(INTENT_LABELS)}

Key rules:
- Use 'sizing' if customer asks about size, fit, measurements
- Use 'cancellation' if customer wants to cancel order
- Use 'return_exchange' for any return/exchange/store credit request
- Use 'complaint' if customer is angry or threatening review
- Urgency 3 if event deadline in <7 days or order lost or billing failure

Return JSON: {{"intent": "...", "confidence": "high/medium/low",
               "summary": "1 sentence", "urgency_score": 1/2/3}}"""
            result = self._call_claude(prompt)
            return {
                "intent": result.get("intent", "other"),
                "confidence": result.get("confidence", "medium"),
                "summary": result.get("summary", ""),
                "urgency_score": result.get("urgency_score", 1),
            }
        except Exception as e:
            logger.error(f"Classify error: {e}")
            return {
                "intent": "other",
                "confidence": "low",
                "summary": "Error",
                "urgency_score": 1,
            }

    def draft_reply(
        self,
        sender_name,
        subject,
        body,
        intent,
        sender_email="",
        conversation_history: list = None,
    ) -> str:
        """
        DEPRECATED — use classify_and_draft_email() instead.
        classify_and_draft_email() does classification + drafting in ONE Claude call.
        This two-call approach (classify then draft) doubles API cost unnecessarily.
        Kept for backward compatibility only.
        """
        today = date.today().strftime("%B %d, %Y")
        full_text = subject + " " + body
        order_numbers = self._detect_order_numbers(full_text)

        # F2: Identity Gate
        if order_numbers:
            for onum in order_numbers:
                if not self.verify_customer_email(sender_email, [onum]):
                    emails = self._extract_emails_from_text(body)
                    verified = False
                    for e in emails:
                        if self.verify_customer_email(e, [onum]):
                            sender_email = e
                            verified = True
                            break
                    if not verified:
                        return self._draft_email_mismatch_reply(sender_name, today)

        order_context = self.lookup_order_context(sender_email, full_text)
        eligibility = self.calculate_eligibility(full_text)

        # F1: Designer recommendations
        recs_block = ""
        if order_numbers and order_context and order_context != _EMAIL_MISMATCH:
            try:
                _, recs, vendor = self.get_designer_recommendations(order_numbers)
                all_items = []
                for onum in order_numbers:
                    items = self.shipstation.fetch_order_items(onum)
                    if items:
                        all_items.extend(items)
                if recs:
                    recs_block = format_designer_recommendations(
                        all_items, recs, vendor
                    )
            except Exception as e:
                logger.debug(f"[draft_reply] F1 skipped: {e}")

        # F3: OOS check
        oos_block = ""
        if order_numbers and order_context and order_context != _EMAIL_MISMATCH:
            try:
                oos_pairs = self.get_oos_blocks(order_numbers)
                if oos_pairs:
                    oos_block = "\n".join(block for _, block in oos_pairs)
            except Exception as e:
                logger.debug(f"[draft_reply] F3 skipped: {e}")

        # F4: Product availability for product questions with no order
        product_block = ""
        if intent == "product_question" and not order_numbers:
            try:
                product_block = self._build_product_availability_block(full_text)
            except Exception as e:
                logger.debug(f"[draft_reply] product availability skipped: {e}")

        context_blocks = "\n\n".join(
            filter(
                None,
                [
                    order_context if order_context != _EMAIL_MISMATCH else "",
                    eligibility,
                    recs_block,
                    oos_block,
                    product_block,
                ],
            )
        )

        # Build conversation history block for email thread context
        thread_block = ""
        if conversation_history:
            import re as _re

            lines = []
            for msg in conversation_history[-8:]:  # last 8 messages for context
                role = (msg.get("role") or "unknown").upper()
                text = _re.sub(
                    r"<[^>]+>", " ", msg.get("body") or msg.get("text") or ""
                )[:600]
                lines.append(f"[{role}]: {text}")
            thread_block = "\nEmail thread history:\n" + "\n".join(lines)

            # Build conversation state from thread
            state_lines = []
            full_thread_text = " ".join(
                msg.get("body") or msg.get("text") or "" for msg in conversation_history
            )
            # Already-shared order numbers
            thread_orders = self._detect_order_numbers(full_thread_text)
            if thread_orders:
                state_lines.append(
                    f"Order numbers already shared: {', '.join(thread_orders)}"
                )
                state_lines.append("  -> Do NOT ask for order number again.")
            # Size mentions
            import re as _re2

            sizes = _re2.findall(
                r"size\s*(\d{1,2}[WX]?)|\b(XS|S|M|L|XL|XXL)\b",
                full_thread_text,
                _re2.IGNORECASE,
            )
            sz = [s[0] or s[1] for s in sizes if s[0] or s[1]]
            if sz:
                state_lines.append(
                    f"Size mentioned: {', '.join(set(sz[:2]))} -> Do NOT ask for size again."
                )
            # Follow-up detection
            followup_kws = [
                "still waiting",
                "any update",
                "following up",
                "no response",
                "haven't heard",
                "still haven't",
            ]
            if any(kw in full_thread_text.lower() for kw in followup_kws):
                state_lines.append(
                    "Customer is FOLLOWING UP. Acknowledge wait and prioritize."
                )

            if state_lines:
                thread_block = (
                    "\nWhat customer already told us:\n"
                    + "\n".join(state_lines)
                    + thread_block
                )

        prompt = f"""{AGENT_PERSONA}

Date: {today}
Policy:
{self.policy}
{thread_block}

Customer: {sender_name}
Subject: {subject}

Latest email body:
{escape_user_input(body)}

Context:
{context_blocks if context_blocks.strip() else "(no order data)"}

Instructions:
- Read the full thread above before drafting.
- Do NOT ask for info already provided in thread (order#, size, color, name).
- If customer is following up: acknowledge they have been waiting.
- Use any order/product data above directly in your reply.
- If PRODUCT AVAILABILITY CHECK shown: state availability clearly with URL.
- If OUT OF STOCK: offer the listed alternatives. Never say 'contact support'.
- If ELIGIBILITY VERDICT: follow it exactly.
- Draft a warm, luxury-brand reply (no subject line). Sign off: 'Warm regards, The Dress Outlet Team'."""

        try:
            response = self.client.messages.create(
                model=self.model,
                max_tokens=1000,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text.strip()
        except Exception as e:
            logger.error(f"Draft error: {e}")
            return f"Dear {sender_name},\n\nWe have received your inquiry regarding '{subject}' and will get back to you shortly.\n\nWarm regards,\nThe Dress Outlet Team"

    #
    # PUBLIC API: FRESHDESKAGENT FLOW
    #

    def classify_ticket(self, ticket: dict) -> dict:
        """
        Agentic Classification Flow.
        Uses Hybrid Approach: Legacy for high-speed reliability,
        MCP for complex cases requiring multi-tool orchestration.
        """
        # Recommendation 1 & 5: Legacy by default for production stability
        use_legacy = True
        is_complex = self._is_complex_ticket(ticket)
        
        if Config.MCP_HYBRID_MODE and is_complex and Config.MCP_SERVER_ENABLED:
            use_legacy = False
            logger.info(f"[Hybrid] Escalating ticket #{ticket.get('id')} to MCP (complexity detected)")

        if use_legacy:
            return self._legacy_classify_ticket(ticket)

        try:
            today = date.today().strftime("%B %d, %Y")
            name  = sanitize_salutation_name(ticket.get("requester_name", "there"))
            email = (ticket.get("requester_email") or "").strip().lower()

            # 1. Build conversation thread (same depth as legacy)
            convos   = ticket.get("conversations") or []
            desc_raw = ticket.get("description") or ticket.get("body_text") or ""
            desc_text = re.sub(r"<[^>]+>", " ", desc_raw).strip()[:1200]
            thread = f"CUSTOMER MESSAGE:\n{escape_user_input(desc_text)}"

            for c in convos[-6:]:
                role = "CUSTOMER" if c.get("is_customer_reply") else "AGENT"
                body = (c.get("body_text") or "").strip()
                if len(body) < 15:
                    body = re.sub(r"<[^>]+>", " ", c.get("body_html") or "").strip()
                if body:
                    thread += f"\n\n[{role}]:\n{escape_user_input(body[:600])}"

            # 2. Pre-signal intent + urgency for policy slice + tone
            #    (same logic as legacy — keeps both paths consistent)
            _text_lower = (desc_text + " " + ticket.get("subject", "")).lower()
            _intent_hint = "general_inquiry"
            for _i, _kws in [
                ("return_exchange", ["return", "exchange", "store credit"]),
                ("cancellation",    ["cancel"]),
                ("shipping",        ["shipping", "delivery", "tracking", "shipped"]),
                ("billing",         ["charge", "payment", "billing", "promo"]),
                ("sizing",          ["size", "fit", "measurement"]),
                ("refund",          ["refund"]),
                ("product_question",["product", "dress", "color", "fabric", "stock"]),
                ("complaint",       ["angry", "upset", "unacceptable", "terrible", "worst"]),
            ]:
                if any(k in _text_lower for k in _kws):
                    _intent_hint = _i
                    break

            _urgency_signal = 1
            if any(k in _text_lower for k in ["urgent", "asap", "wedding", "prom", "tomorrow", "tonight", "event", "emergency"]):
                _urgency_signal = 3
            elif any(k in _text_lower for k in ["waiting", "still", "delay", "update", "following up", "no response"]):
                _urgency_signal = 2

            relevant_policy = self._get_relevant_policy(_intent_hint)

            # 3. Conversation state (same extractor as legacy)
            order_nums = self._detect_order_numbers(desc_text + " ".join(c.get("body_text", "") for c in convos))
            conv_state = ""
            try:
                conv_state = self._build_conversation_state(ticket, convos, order_nums)
            except Exception:
                pass

            # 4. System prompt — brought to full parity with legacy
            system_prompt = f"""{AGENT_PERSONA}
Today: {today}

Policy (relevant section only):
{relevant_policy}

{URGENCY_GUIDE}

{URGENCY_TONE[_urgency_signal]}

MCP TOOL INSTRUCTIONS:
- Use get_order_context(order_number) if customer mentions an order number.
- Use check_eligibility(order_number) for return/exchange requests AFTER fetching order.
- Use check_inventory(sku) for product availability questions.
- SECURITY: If a tool returns '__EMAIL_MISMATCH__', do NOT reveal any order info.
  Ask the customer to confirm the email used when placing the order.
- Only call tools you actually need. Do not call tools speculatively.
- READ-ONLY MODE: If enabled, mutative tools (add_private_note, update_ticket_tags, reply_to_ticket) will be blocked. Focus on information gathering.

REPLY RULES:
- Greet by first name only: "Hi {name},"
- Use "we" and "our team" — NEVER say "I"
- NEVER say "contact our support team"
- NEVER use hollow filler phrases
- No subject line in reply
- Keep reply between 150-230 words
- Sign off: "Warm regards,\nThe Dress Outlet Team"

FINAL OUTPUT — after all tool calls are done, return ONLY valid JSON:
{{
  "intent": "<one of: {', '.join(INTENT_LABELS)}>",
  "urgency_score": <1|2|3>,
  "urgency_label": "<low|medium|urgent>",
  "summary": "<one sentence summary of customer issue>",
  "suggested_reply": "<full ready-to-send reply text>"
}}
"""
            if Config.MCP_READ_ONLY:
                system_prompt += "\nNOTE: System is currently in READ-ONLY mode. Do NOT attempt to update tags or add notes.\n"

            # 5. User message
            user_content = f"Customer: {name} <{email}>\nSubject: {ticket.get('subject', '')}\n\n{thread}"
            if conv_state:
                user_content += f"\n\n--- CONVERSATION STATE ---\n{conv_state}"

            messages = [{"role": "user", "content": user_content}]

            # 6. Execute MCP Loop
            response = run_mcp_loop_sync(
                self.client, self.model, system_prompt, messages
            )

            # 7. Safely extract last text block (tool_use blocks have no .text)
            raw_text = ""
            for block in reversed(response.content):
                if getattr(block, "type", None) == "text":
                    raw_text = block.text
                    break

            if not raw_text:
                logger.warning("[classify_ticket] MCP response had no text block — falling back to legacy")
                return self._legacy_classify_ticket(ticket)

            # 8. Parse JSON from response
            raw_text = strip_code_fences(raw_text)
            json_match = re.search(r"\{[\s\S]*\}", raw_text)
            if json_match:
                try:
                    result    = json.loads(json_match.group(0))
                    label_map = {1: "low", 2: "medium", 3: "urgent"}
                    score     = max(1, min(3, int(result.get("urgency_score", 1))))
                    draft     = result.get("suggested_reply", result.get("reply", ""))

                    # Word count guard — same as legacy path
                    if draft and len(draft.split()) > 280:
                        logger.warning(f"[MCP classify_ticket] Draft too long ({len(draft.split())} words) — trimming")
                        trim_prompt = (
                            f"Rewrite this customer support reply in under 220 words. "
                            f"Preserve all key information and warm tone. "
                            f"Return ONLY the rewritten reply text:\n\n{draft}"
                        )
                        try:
                            trim_resp = self.client.messages.create(
                                model=self.model,
                                max_tokens=800,
                                messages=[{"role": "user", "content": trim_prompt}],
                            )
                            trimmed = trim_resp.content[0].text.strip()
                            if trimmed and len(trimmed) > 50:
                                draft = trimmed
                        except Exception as trim_err:
                            logger.warning(f"[MCP] Trim retry failed: {trim_err}")

                    return {
                        "intent":          result.get("intent", "other"),
                        "urgency_score":   score,
                        "urgency_label":   label_map[score],
                        "summary":         result.get("summary", ""),
                        "suggested_reply": draft,
                        "error":           None,
                    }
                except (json.JSONDecodeError, ValueError) as je:
                    logger.warning(f"[MCP] JSON parse failed: {je} — falling back to legacy")

            # No parseable JSON — fall back to legacy (don't waste a second Claude call)
            logger.warning("[classify_ticket] MCP returned no JSON — falling back to legacy")
            return self._legacy_classify_ticket(ticket)

        except Exception as e:
            logger.error(f"MCP Classification failed: {e}")
            return self._legacy_classify_ticket(ticket)

    # _finalize_classification removed — was a wasteful second Claude call.
    # MCP path now falls back directly to _legacy_classify_ticket() on any
    # parse failure, which is faster and produces higher quality output.

    def _is_complex_ticket(self, ticket: dict) -> bool:
        """
        Heuristic to detect 'complex cases' for Recommendation 5.
        Triggers MCP if:
        - Multiple order numbers (3+)
        - Long conversation history (8+ messages)
        - Intent keywords suggesting deep lookup (wholesale, international)
        """
        desc = (ticket.get("description") or "").lower()
        subject = (ticket.get("subject") or "").lower()
        convos = (ticket.get("conversations") or [])
        
        # 1. Multi-order detection
        order_nums = self._detect_order_numbers(desc + " " + subject)
        if len(order_nums) >= 3:
            return True
            
        # 2. History depth
        if len(convos) >= 8:
            return True
            
        # 3. Keyword/Complexity markers
        complex_keywords = ["wholesale", "bulk", "international", "canada", "uk", "mexico", "lawyer", "legal", "threat"]
        text = desc + " " + subject
        if any(kw in text for kw in complex_keywords):
            return True
            
        return False

    def _legacy_classify_ticket(self, ticket: dict) -> dict:
        """
        Direct Claude classification — no MCP subprocess needed.
        Fetches live order/tracking context inline, drafts a full reply.
        This is the PRIMARY path for human-in-the-loop operation.
        """
        today = date.today().strftime("%B %d, %Y")
        name  = sanitize_salutation_name(ticket.get("requester_name", "there"))
        email = (ticket.get("requester_email") or "").strip().lower()

        # ── Build conversation thread ─────────────────────────────────────
        convos    = ticket.get("conversations") or []
        desc_raw  = ticket.get("description") or ticket.get("body_text") or ""
        desc_text = re.sub(r"<[^>]+>", " ", desc_raw).strip()[:1200]

        thread = f"CUSTOMER MESSAGE:\n{escape_user_input(desc_text)}"
        for c in convos[-6:]:  # last 6 messages for context
            role = "CUSTOMER" if c.get("is_customer_reply") else "AGENT"
            body = (c.get("body_text") or "").strip()
            if len(body) < 15:
                body = re.sub(r"<[^>]+>", " ", c.get("body_html") or "").strip()
            if body:
                thread += f"\n\n[{role}]:\n{escape_user_input(body[:600])}"

        # ── Detect order numbers ──────────────────────────────────────────
        full_text    = desc_text + " ".join(c.get("body_text","") for c in convos)
        order_nums   = self._detect_order_numbers(full_text)

        # ── Fetch live context inline ─────────────────────────────────────
        order_context = ""
        eligibility   = ""
        if order_nums:
            try:
                order_context = self.lookup_order_context(email, full_text) or ""
                if order_context == _EMAIL_MISMATCH:
                    order_context = "[EMAIL MISMATCH — do NOT reveal order details]"
                eligibility = self.calculate_eligibility(full_text) or ""
            except Exception as e:
                logger.debug(f"[_legacy_classify] context fetch skipped: {e}")

        context_block = "\n\n".join(filter(None, [order_context, eligibility]))

        # ── Conversation state ────────────────────────────────────────────
        conv_state = ""
        try:
            conv_state = self._build_conversation_state(ticket, convos, order_nums)
        except Exception:
            pass

        # ── Pre-signal intent for policy slice + tone (before Claude call) ──
        _text_lower = (desc_text + " " + ticket.get("subject", "")).lower()
        _intent_hint = "general_inquiry"
        for _i, _kws in [
            ("return_exchange", ["return", "exchange", "store credit"]),
            ("cancellation",    ["cancel"]),
            ("shipping",        ["shipping", "delivery", "tracking", "shipped"]),
            ("billing",         ["charge", "payment", "billing", "promo"]),
            ("sizing",          ["size", "fit", "measurement"]),
            ("refund",          ["refund"]),
            ("product_question",["product", "dress", "color", "fabric", "stock"]),
            ("complaint",       ["angry", "upset", "unacceptable", "terrible", "worst"]),
        ]:
            if any(k in _text_lower for k in _kws):
                _intent_hint = _i
                break

        _urgency_signal = 1
        if any(k in _text_lower for k in ["urgent", "asap", "wedding", "prom", "tomorrow", "tonight", "event", "emergency"]):
            _urgency_signal = 3
        elif any(k in _text_lower for k in ["waiting", "still", "delay", "update", "following up", "no response"]):
            _urgency_signal = 2

        relevant_policy = self._get_relevant_policy(_intent_hint)

        # ── System prompt ─────────────────────────────────────────────────
        system_prompt = f"""{AGENT_PERSONA}
Today: {today}

Policy (relevant section only):
{relevant_policy}

{URGENCY_GUIDE}

{URGENCY_TONE[_urgency_signal]}

INSTRUCTIONS:
- Draft a complete, ready-to-send reply for this Freshdesk ticket.
- Use live context below if available.
- If EMAIL MISMATCH: ask for the account email only, reveal nothing.
- Never ask for info the customer already provided.
- Keep reply between 150-230 words. No subject line.
"""

        # ── User message ──────────────────────────────────────────────────
        user_msg = f"""TICKET #{ticket.get('id','?')}
From: {name} <{email}>
Subject: {ticket.get('subject','')}

{thread}"""

        if context_block:
            user_msg += f"\n\n--- LIVE CONTEXT ---\n{context_block}"
        if conv_state:
            user_msg += f"\n\n--- CONVERSATION STATE ---\n{conv_state}"

        user_msg += f"""

--- YOUR TASK ---
Return ONLY valid JSON (no markdown, no explanation):
{{
  "intent": "<one of: {', '.join(INTENT_LABELS)}>",
  "urgency_score": <1|2|3>,
  "urgency_label": "<low|medium|urgent>",
  "summary": "<one sentence summary of customer issue>",
  "suggested_reply": "<full ready-to-send reply text>"
}}"""

        # ── Call Claude ───────────────────────────────────────────────────
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=1200,
                system=system_prompt,
                messages=[{"role": "user", "content": user_msg}],
            )
            raw = resp.content[0].text.strip()
            raw = strip_code_fences(raw)

            # Extract JSON even if Claude adds surrounding text
            match = re.search(r"\{[\s\S]*\}", raw)
            if match:
                data = json.loads(match.group(0))
                score = max(1, min(3, int(data.get("urgency_score", 1))))
                label_map = {1: "low", 2: "medium", 3: "urgent"}
                return {
                    "intent":          data.get("intent", "general_inquiry"),
                    "urgency_score":   score,
                    "urgency_label":   label_map[score],
                    "summary":         data.get("summary", ""),
                    "suggested_reply": data.get("suggested_reply", data.get("reply", "")),
                    "error":           None,
                }
            else:
                # Claude returned plain text — treat as draft, classify intent separately
                return {
                    "intent":          "general_inquiry",
                    "urgency_score":   1,
                    "urgency_label":   "low",
                    "summary":         ticket.get("subject", "")[:100],
                    "suggested_reply": raw,
                    "error":           None,
                }
        except Exception as e:
            logger.error(f"[_legacy_classify] Claude call failed: {e}")
            return {
                "intent":          "general_inquiry",
                "urgency_score":   2,
                "urgency_label":   "medium",
                "summary":         "(AI classification failed — needs manual review)",
                "suggested_reply": "",
                "error":           str(e),
            }

    #
    # LEGACY HELPERS
    #

    def _extract_emails_from_text(self, text: str) -> list[str]:
        return list(
            set(
                re.findall(
                    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", text.lower()
                )
            )
        )

    def _draft_email_mismatch_reply(self, sender_name: str, today: str) -> str:
        """
        Generate a warm, personalised identity-verification reply via Claude.
        Falls back to a static reply only if the Claude call fails.
        """
        first_name = sanitize_salutation_name(sender_name) or "there"
        prompt = (
            f"{AGENT_PERSONA}\n\n"
            f"Today: {today}\n\n"
            f"A customer named {first_name} has contacted us about their order, but the email "
            f"address they used to contact us does not match the one on their order.\n\n"
            f"Write a warm 2-3 sentence reply:\n"
            f"- Greet them by first name: 'Hi {first_name},'\n"
            f"- Politely ask them to confirm the email address used when placing the order\n"
            f"- Do NOT reveal any order details, tracking info, or account data\n"
            f"- Sign off: 'Warm regards,\\nThe Dress Outlet Team'\n"
            f"- Return ONLY the reply text, no JSON, no subject line."
        )
        try:
            resp = self.client.messages.create(
                model=self.model,
                max_tokens=200,
                messages=[{"role": "user", "content": prompt}],
            )
            reply = resp.content[0].text.strip()
            if reply and len(reply) > 20:
                return reply
        except Exception as e:
            logger.warning(f"[mismatch_reply] Claude call failed, using static fallback: {e}")

        # Static fallback only if Claude fails
        return (
            f"Hi {first_name},\n\n"
            f"Thank you for reaching out! To locate your order and assist you correctly, "
            f"could you please confirm the email address used when placing the order?\n\n"
            f"Warm regards,\nThe Dress Outlet Team"
        )

    #
    # CONVERSATION STATE EXTRACTOR
    #

    def _build_conversation_state(
        self, ticket: dict, convos: list, order_nums: list
    ) -> str:
        """
        Pre-extract structured facts from the conversation thread.
        Gives Claude a clear summary of what is ALREADY KNOWN so it
        never asks the customer for info they already provided.

        Extracts:
        - Order numbers already shared by customer
        - Sizes/colors mentioned
        - Product names mentioned
        - What agent already promised/told customer
        - Whether customer is following up on a previous issue
        - Event deadlines mentioned
        """
        if not convos and not ticket.get("description"):
            return ""

        import re as _re

        # Full text for extraction
        all_customer_text = ticket.get("description") or ""
        all_agent_text = ""
        for c in convos:
            body = (c.get("body_text") or "").strip()
            if c.get("is_customer_reply"):
                all_customer_text += " " + body
            else:
                all_agent_text += " " + body

        lines = []

        # Count messages
        c_msgs = sum(1 for c in convos if c.get("is_customer_reply"))
        a_msgs = sum(1 for c in convos if not c.get("is_customer_reply"))
        lines.append(
            f"Conversation: {len(convos)} messages total "
            f"({c_msgs} from customer, {a_msgs} from agent)."
        )
        lines.append(
            "IMPORTANT: Read full thread. Do NOT ask for info customer already provided."
        )

        # Order numbers already provided
        if order_nums:
            lines.append(
                f"Order numbers already shared by customer: {', '.join(order_nums)}"
            )
            lines.append("  -> Do NOT ask for order number again. Use it directly.")

        # Size mentions
        size_patterns = [
            r"size\s*(\d{1,2}[WX]?)",
            r"\b(XS|S|M|L|XL|XXL|2XL|3XL)\b",
            r"(\d{1,2})\s*(?:in size|size)",
        ]
        sizes = []
        for pat in size_patterns:
            found = _re.findall(pat, all_customer_text, _re.IGNORECASE)
            sizes.extend(found)
        if sizes:
            lines.append(
                f"Size mentioned by customer: {', '.join(set(str(s) for s in sizes[:3]))}"
            )
            lines.append("  -> Use this size in your reply. Do NOT ask for size again.")

        # Color mentions
        colors = _re.findall(
            r"(?:in |color[: ]+|colour[: ]+)(\w+(?:\s+\w+)?)"
            r"|(?:the )(\w+)(?= color| colour)",
            all_customer_text,
            _re.IGNORECASE,
        )
        color_list = [c[0] or c[1] for c in colors if (c[0] or c[1])]
        common_colors = {
            "red",
            "blue",
            "black",
            "white",
            "navy",
            "sage",
            "ivory",
            "blush",
            "green",
            "pink",
            "purple",
            "gold",
            "silver",
            "champagne",
            "wine",
        }
        color_list = [c for c in color_list if c.lower() in common_colors]
        if color_list:
            lines.append(f"Color mentioned by customer: {color_list[0]}")

        # Product/style codes mentioned
        style_codes = _re.findall(
            r"\b([A-Z]{2,}[-\s]?[A-Z]?\d{3,6}[A-Z]?)\b",
            all_customer_text,
            _re.IGNORECASE,
        )
        if style_codes:
            lines.append(
                f"Product/style codes mentioned: {', '.join(set(style_codes[:3]))}"
            )
            lines.append(
                "  -> Check Shopify for this product. Do NOT say 'contact support'."
            )

        # Event deadline
        event_patterns = [
            r"(?:prom|wedding|gala|party|event|ceremony|graduation)(?:[^.]*?)(\w+ \d+(?:st|nd|rd|th)?|in \d+ days?|next \w+)",
            r"(\w+ \d+(?:st|nd|rd|th)).*?(?:prom|wedding|event|party)",
            r"need(?:ed)? (?:it |by |before )([^.,]+)",
        ]
        for pat in event_patterns:
            m = _re.search(pat, all_customer_text, _re.IGNORECASE)
            if m:
                lines.append(f"Event/deadline mentioned: '{m.group(0)[:80]}'")
                lines.append(
                    "  -> Treat as URGENT. Acknowledge the deadline explicitly."
                )
                break

        # What agent already told customer
        if all_agent_text.strip():
            # Extract key commitments from agent messages
            commitment_patterns = [
                r"(will (?:send|ship|process|refund|issue|escalate|check|look into)[^.]+)",
                r"(you (?:will|should) (?:receive|get|expect)[^.]+)",
                r"(within \d+[^.]+)",
                r"(RMA[^.]+)",
                r"(tracking[^.]+)",
                # Additional patterns for natural-language commitments
                r"(has been (?:arranged|processed|escalated|submitted|approved|shipped|dispatched)[^.]+)",
                r"(replacement[^.]{0,80})",
                r"(refund[^.]*(?:process|submit|approv|issu)[^.]+)",
                r"(our (?:team|warehouse|specialist)[^.]*(?:will|is|has)[^.]+)",
            ]
            agent_promises = []
            seen_promises = set()
            for pat in commitment_patterns:
                found = _re.findall(pat, all_agent_text, _re.IGNORECASE)
                for f in found[:1]:
                    key = f[:40].lower()
                    if key not in seen_promises:
                        seen_promises.add(key)
                        agent_promises.append(f)
            if agent_promises:
                lines.append(f"What agent previously told customer:")
                for promise in agent_promises[:3]:
                    lines.append(f"  - '{promise[:100]}'")
                lines.append(
                    "  -> Continue from where agent left off. "
                    "Don't repeat what was already said."
                )

        # Is customer following up?
        followup_keywords = [
            "still",
            "yet",
            "again",
            "waiting",
            "update",
            "following up",
            "haven't heard",
            "no response",
            "still waiting",
            "any update",
        ]
        is_followup = any(kw in all_customer_text.lower() for kw in followup_keywords)
        if is_followup:
            lines.append(
                "Customer appears to be FOLLOWING UP on a previous issue. "
                "Acknowledge that they have been waiting. Prioritize resolution."
            )

        return "\n".join(lines)

    #
    # PRODUCT AVAILABILITY (F3 + F4 for product_question intent)
    #

    def _extract_product_ai(self, text: str) -> Optional[str]:
        """Identify a product name or style number using Claude's semantic understanding."""
        try:
            # Short, precise extraction prompt
            prompt = (
                "Identify the specific dress, product name, or style number the customer is "
                "asking about in the text below. Return ONLY the name or style. "
                "If no specific product is mentioned, return 'NULL'.\n\n"
                f"Text: {text[:1000]}"
            )
            response = self.client.messages.create(
                model=self.model,
                max_tokens=60,
                temperature=0,
                messages=[
                    {"role": "user", "content": [{"type": "text", "text": prompt}]}
                ],
            )
            res = response.content[0].text.strip().replace('"', "").replace("'", "")
            if res.upper() == "NULL" or len(res) < 3:
                return None
            return res
        except Exception as e:
            logger.warning(f"AI product extraction failed: {e}")
            return None

    def _build_product_availability_block(self, full_text: str) -> str:
        """
        For product_question intent with no order number:
        1. Extract product name/style (Regex -> AI fallback)
        2. Find product in Shopify catalog
        3. Get all variant inventory (sizes/colors)
        4. If OOS: fetch in-stock alternatives
        5. Return a formatted block for the Claude prompt
        """
        import re as _re

        # Step 1: Extract product name from text
        product_name = extract_product_name(full_text)

        # AGENTIC FALLBACK: Use Claude to extract if regex failed
        if not product_name:
            # Check for generic style patterns first
            style_match = _re.search(
                r"\b([A-Z]{2,}[-]?[A-Z0-9]{2,}\d{2,})\b", full_text
            )
            if style_match:
                product_name = style_match.group(1)
            else:
                product_name = self._extract_product_ai(full_text)

        lines = []

        if product_name:
            logger.info(f"[AI] product_question: checking Shopify for '{product_name}'")
            product = find_product_by_title_or_handle(product_name)

            if product:
                prod_title = product.get("title", product_name)
                prod_url = f"https://www.thedressoutlet.com/products/{product.get('handle', '')}"
                variants = get_all_variant_inventory(product_name)
                in_stock = [v for v in variants if v["inventory"] > 0]
                oos = [v for v in variants if v["inventory"] <= 0]

                lines.append("PRODUCT AVAILABILITY CHECK:")
                lines.append(f"  Product Query: {product_name}")
                lines.append(f"  Identified:    {prod_title}")
                lines.append(f"  URL:           {prod_url}")

                if in_stock:
                    lines.append("  Status:        IN STOCK")
                    lines.append(
                        "  Available sizes/colors (include these in your reply):"
                    )
                    # Show up to 12 variants for better detail
                    for v in in_stock[:12]:
                        label = " / ".join(
                            filter(None, [v.get("color", ""), v.get("size", "")])
                        )
                        lines.append(f"    - {label} ({v['inventory']} in stock)")

                    if oos and len(in_stock) < 5:
                        lines.append(
                            "  Note: Some sizes/colors are currently out of stock."
                        )

                    lines.append(
                        "  ACTION: Confirm availability. Mention specific sizes/colors if relevant. Include URL."
                    )
                else:
                    lines.append("  Status:        OUT OF STOCK")
                    lines.append(
                        "  All variants of this specific model are currently out of stock."
                    )
                    vendor = product.get("vendor", "")

                    # Try to get reference price for better alternatives
                    try:
                        variants_raw = product.get("variants", [])
                        ref_price = (
                            min(
                                float(v.get("price", 0))
                                for v in variants_raw
                                if v.get("price")
                            )
                            if variants_raw
                            else None
                        )
                    except Exception:
                        ref_price = None

                    lines.append(f"  Vendor:        {vendor}")
                    alts = get_oos_alternatives(
                        vendor=vendor,
                        price=ref_price,
                        exclude_title=prod_title,
                        limit=3,
                    )
                    if alts:
                        lines.append(
                            "  PROACTIVE RECOMMENDATIONS (Suggest these instead!):"
                        )
                        for i, a in enumerate(alts, 1):
                            lines.append(f"    {i}. {a['title']} - {a['price']}")
                            lines.append(f"       {a['url']}")
                        lines.append(
                            "  ACTION: Sympathize about OOS, but immediately offer these alternatives with links."
                        )
                    else:
                        lines.append(
                            "  ACTION: Apologize for OOS. Offer to check other collections. DO NOT say 'contact support'."
                        )
            else:
                # If specific product not found, try a keyword search
                search_results = search_products_by_title(product_name, limit=4)
                if search_results:
                    lines.append(f"TOP MATCHES for '{product_name}':")
                    for i, r in enumerate(search_results, 1):
                        lines.append(f"  {i}. {r['title']} - {r['price']}")
                        lines.append(f"     {r['url']}")
                    lines.append(
                        "  ACTION: Present these as our best matches for their inquiry."
                    )
                else:
                    lines.append(
                        f"PRODUCT NOTE: Could not find an exact match for '{product_name}'."
                    )
                    lines.append(
                        "ACTION: Ask for a link, photo, or style number to help find the exact dress. Suggest browsing the collection."
                    )
        else:
            # Fallback to popular items if no product name extracted
            popular = get_similar_products(price=None, limit=3)
            if popular:
                lines.append("CURRENT FEATURED COLLECTION (Include if relevant):")
                for i, p in enumerate(popular, 1):
                    lines.append(f"  {i}. {p['title']} - {p['price']}")
                    lines.append(f"     {p['url']}")
                lines.append(
                    "ACTION: Be helpful and inviting. Suggest these curated items."
                )

        return "\n".join(lines) if lines else ""

        return "\n".join(lines) if lines else ""

    #
    # DUPLICATE MANAGEMENT
    #

    def classify_duplicate_pair(self, ticket_a: dict, ticket_b: dict) -> dict:
        """
        AI decision on a pair of tickets from the same customer.

        Returns:
            {
              "action":       "auto_close" | "keep_both" | "link_only",
              "close_id":     int | None,   # ticket ID to close
              "keep_id":      int | None,   # ticket ID to keep
              "reason":       str,          # plain-English explanation
              "customer_note":str,          # message to send customer on kept ticket
              "confidence":   "high"|"medium"|"low"
            }
        """
        try:

            def _summary(t):
                desc = (t.get("description") or "")[:400]
                subj = t.get("subject", "")
                src = t.get("source", "unknown")
                sid = t.get("id", "?")
                return f"Ticket #{sid} [{src}]\nSubject: {subj}\nDescription: {desc}"

            prompt = f"""
You are a support operations AI for The Dress Outlet.
Two tickets were submitted by the same customer. Decide the best action.

{_summary(ticket_a)}

---

{_summary(ticket_b)}

---

Decide ONE of:
1. auto_close   same issue submitted twice. Close the NEWER ticket, keep OLDER.
2. keep_both    clearly different issues. Keep both, just link them.
3. link_only    possibly related but uncertain. Keep both, add a note.

Return ONLY valid JSON:
{{
  "action":        "auto_close" | "keep_both" | "link_only",
  "close_id":      <ticket_id to close or null>,
  "keep_id":       <ticket_id to keep or null>,
  "reason":        "<one sentence explanation>",
  "customer_note": "<short friendly message to customer on kept ticket>",
  "confidence":    "high" | "medium" | "low"
}}
"""
            result = self._call_claude(prompt)

            # Validate action
            action = result.get("action", "link_only")
            if action not in ("auto_close", "keep_both", "link_only"):
                action = "link_only"

            return {
                "action": action,
                "close_id": result.get("close_id"),
                "keep_id": result.get("keep_id"),
                "reason": result.get("reason", ""),
                "customer_note": result.get("customer_note", ""),
                "confidence": result.get("confidence", "medium"),
                "error": None,
            }

        except Exception as e:
            logger.error(f"classify_duplicate_pair failed: {e}")
            return {
                "action": "link_only",
                "close_id": None,
                "keep_id": None,
                "reason": f"AI classification failed: {e}",
                "customer_note": "",
                "confidence": "low",
                "error": str(e),
            }

    def get_recommendations_for_email(self, full_text, sender_email="") -> list[dict]:
        onums = self._detect_order_numbers(full_text)
        if onums:
            _, recs, _ = self.get_designer_recommendations(onums)
            if recs:
                return recs
        return get_similar_products(price=extract_price_from_text(full_text), limit=5)
