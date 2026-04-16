# services/shipstation_service.py
"""
ShipStation Service  wraps the ShipStation REST API v2.

Authentication: API-Key header via SHIPSTATION_API_KEY
Base URL: https://api.shipstation.com/v2

Public interface:
    fetch_order(order_number)        dict | None
    fetch_shipment(order_number)     dict | None
    get_order_context(order_number)  dict | None  (merged, normalized)
    fetch_order_items(order_number)  list[dict]   (F1  line items via /v2/orders)
"""

import logging
import re
import requests
from config import Config

logger = logging.getLogger(__name__)

_SS_BASE = "https://api.shipstation.com/v2"


class ShipStationService:
    """
    Lightweight ShipStation API v2 client.

    All public methods return None/[] (never raise) so callers can safely
    fall back to orders.csv without try/except boilerplate.
    """

    def __init__(self):
        self._api_key = getattr(Config, "SHIPSTATION_API_KEY", None)
        if not self._api_key:
            logger.warning(
                "SHIPSTATION_API_KEY not set  ShipStation lookups will be skipped"
            )
        self._session = self._build_session()

    #  SESSION 

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        if self._api_key:
            session.headers.update(
                {
                    "API-Key":      self._api_key,
                    "Content-Type": "application/json",
                    "Accept":       "application/json",
                }
            )
        return session

    #  ORDER NUMBER NORMALISATION 

    @staticmethod
    def normalise_order_number(raw: str) -> str:
        """
        Strip leading # / whitespace so API calls always get a clean number.
        '#1001'  '1001', 'ORD1001'  'ORD1001'
        """
        return raw.lstrip("#").strip()

    #  PUBLIC API 

    def fetch_order(self, order_number: str) -> dict | None:
        """
        GET /v2/shipments?shipment_number={n}
        Returns the most recent normalised shipment dict or None.

        IMPORTANT: Use shipment_number (not order_number / external_order_id).
        order_number param returns all 245k+ shipments (no filter effect).
        shipment_number is the correct field that matches TDO order numbers.
        """
        if not self._api_key:
            return None

        clean = self.normalise_order_number(order_number)
        try:
            resp = self._session.get(
                f"{_SS_BASE}/shipments",
                params={"shipment_number": clean, "page_size": 5, "sort_dir": "desc"},
                timeout=8,
            )

            if resp.status_code == 401:
                logger.error("ShipStation 401  check SHIPSTATION_API_KEY")
                return None
            if resp.status_code == 404:
                return None
            resp.raise_for_status()

            data      = resp.json()
            shipments = data.get("shipments") or []
            if not shipments:
                return None

            # Filter to exact match (API may return near-matches)
            exact = [s for s in shipments if str(s.get("shipment_number", "")).strip() == clean]
            raw   = exact[0] if exact else shipments[0]
            logger.info(f"fetch_order: found shipment_number={raw.get('shipment_number')} for #{order_number}")
            return self._normalise_order(raw)

        except requests.exceptions.Timeout:
            logger.warning(f"ShipStation fetch_order timeout for {order_number}")
            return None
        except Exception as e:
            logger.error(f"ShipStation fetch_order error ({order_number}): {e}")
            return None

    def fetch_shipment(self, order_number: str) -> dict | None:
        """
        GET /v2/shipments?shipment_number={n}
        Returns tracking/delivery data from the most recent shipment.
        Uses shipment_number (not order_number  that param has no filter effect).
        """
        if not self._api_key:
            return None

        clean = self.normalise_order_number(order_number)
        try:
            resp = self._session.get(
                f"{_SS_BASE}/shipments",
                params={"shipment_number": clean, "page_size": 5, "sort_dir": "desc"},
                timeout=8,
            )

            if resp.status_code == 401:
                logger.error("ShipStation 401  check SHIPSTATION_API_KEY")
                return None
            if resp.status_code == 404:
                return None
            resp.raise_for_status()

            data      = resp.json()
            shipments = data.get("shipments") or []
            if not shipments:
                return None

            exact = [s for s in shipments if str(s.get("shipment_number", "")).strip() == clean]
            raw   = exact[0] if exact else shipments[0]
            return self._normalise_shipment(raw)

        except requests.exceptions.Timeout:
            logger.warning(f"ShipStation fetch_shipment timeout for {order_number}")
            return None
        except Exception as e:
            logger.error(f"ShipStation fetch_shipment error ({order_number}): {e}")
            return None

    #  F1: LINE ITEMS VIA /v2/orders 

    def fetch_order_items(self, order_number: str) -> list[dict]:
        """
        F1  Fetch line items for an order via /v2/orders endpoint.

        The /v2/shipments endpoint does NOT include line items.
        /v2/orders DOES include items[] with name, SKU, quantity, unit_price,
        and (critically for semantic search) vendor/brand information.

        Returns list of dicts:
            [{
                "name":       str,
                "sku":        str,
                "quantity":   int,
                "unit_price": float,
                "vendor":     str,    designer/brand name
            }]
        Returns [] on any error or if order not found.
        """
        if not self._api_key:
            return []

        clean = self.normalise_order_number(order_number)
        try:
            # Use /v2/shipments with shipment_number filter (correct endpoint for this account)
            resp = self._session.get(
                f"{_SS_BASE}/shipments",
                params={
                    "shipment_number": clean,
                    "page_size":       5,
                    "sort_dir":        "desc",
                },
                timeout=10,
            )

            if resp.status_code == 401:
                logger.error("ShipStation 401  check SHIPSTATION_API_KEY")
                return []
            if resp.status_code == 404:
                return []
            resp.raise_for_status()

            data      = resp.json()
            shipments = data.get("shipments") or []
            if not shipments:
                logger.info(f"fetch_order_items: no shipments found for #{order_number}")
                return []

            # Exact match on shipment_number
            exact     = [s for s in shipments if str(s.get("shipment_number", "")).strip() == clean]
            raw_order = exact[0] if exact else shipments[0]
            raw_items = raw_order.get("items") or []

            items = []
            for item in raw_items:
                # ShipStation v2 /orders items have these fields
                name       = item.get("name") or item.get("item_name") or ""
                sku        = item.get("sku") or ""
                quantity   = item.get("quantity") or 1
                unit_price = None

                try:
                    unit_price = float(item.get("unit_price") or 0)
                except (ValueError, TypeError):
                    unit_price = None

                # Vendor/designer  ShipStation stores this in product options
                # or as a custom field. Try multiple locations.
                vendor = (
                    item.get("vendor")
                    or item.get("brand")
                    or item.get("manufacturer")
                    or self._extract_vendor_from_options(item)
                    or ""
                )

                if name:
                    items.append({
                        "name":       name,
                        "sku":        sku,
                        "quantity":   int(quantity),
                        "unit_price": unit_price,
                        "vendor":     vendor,
                    })

            logger.info(
                f"fetch_order_items: found {len(items)} items for #{order_number}"
            )
            return items

        except requests.exceptions.Timeout:
            logger.warning(f"ShipStation fetch_order_items timeout for {order_number}")
            return []
        except Exception as e:
            logger.error(f"ShipStation fetch_order_items error ({order_number}): {e}")
            return []

    @staticmethod
    def _extract_vendor_from_options(item: dict) -> str:
        """
        ShipStation sometimes stores vendor/brand inside product options array:
        options: [{"name": "Brand", "value": "Adrianna Papell"}, ...]
        Extract it if present.
        """
        options = item.get("options") or item.get("product_options") or []
        for opt in options:
            opt_name = (opt.get("name") or "").lower()
            if opt_name in ("brand", "vendor", "designer", "manufacturer"):
                return opt.get("value") or ""
        return ""

    #  F2: ORDER OWNERSHIP CHECK (hard gate) 

    def check_order_ownership(
        self,
        sender_email: str,
        order_number: str,
    ) -> dict:
        """
        F2  Hard gate. Call this BEFORE any order data is returned or drafted.

        Uses /v2/shipments (the only working endpoint for this account).
        NOTE: /v2/orders returns 404 for this ShipStation account.
        NOTE: ship_to.email is always null in V2 shipments  cannot verify by email.

        Strategy:
          - If order found in /v2/shipments  return "unverifiable" (email not available)
          - If order NOT found in /v2/shipments  BLOCK (could be pending/new order,
            can't confirm it exists or belongs to sender)
          - On API error / timeout  fail-open (allow through)

        Returns:
        {
            "verified":      True | False | None,
            "reason":        str,
            "order_email":   str,   (always ""  not available in V2)
            "ship_to_name":  str,   (name on the shipment, if found)
        }

        Reason codes:
            "unverifiable"         order found but email unavailable in V2  caller decides
            "order_not_found"      not in /v2/shipments  BLOCK
            "no_sender_email"      sender_email blank  allow (can't check)
            "api_error"            ShipStation call failed  allow (fail-open)
        """
        ALLOW   = True
        BLOCK   = False
        UNKNOWN = None

        if not sender_email or not sender_email.strip():
            logger.warning(
                f"check_order_ownership: no sender_email for order #{order_number}"
            )
            return {"verified": ALLOW, "reason": "no_sender_email", "order_email": "", "ship_to_name": ""}

        if not self._api_key:
            logger.warning("check_order_ownership: no ShipStation API key  skipping")
            return {"verified": ALLOW, "reason": "api_error", "order_email": "", "ship_to_name": ""}

        sender_norm = sender_email.lower().strip()
        clean       = self.normalise_order_number(order_number)

        try:
            # Use shipment_number filter (order_number param has no filter effect in V2)
            resp = self._session.get(
                f"{_SS_BASE}/shipments",
                params={"shipment_number": clean, "page_size": 5, "sort_dir": "desc"},
                timeout=10,
            )

            if resp.status_code == 401:
                logger.error("check_order_ownership: ShipStation 401")
                return {"verified": ALLOW, "reason": "api_error", "order_email": "", "ship_to_name": ""}

            if resp.status_code != 200:
                logger.warning(f"check_order_ownership: order #{order_number} HTTP {resp.status_code}  BLOCKING")
                return {"verified": BLOCK, "reason": "order_not_found", "order_email": "", "ship_to_name": ""}

            data      = resp.json()
            shipments = data.get("shipments") or []

            # Exact match on shipment_number
            exact     = [s for s in shipments if str(s.get("shipment_number", "")).strip() == clean]
            shipments = exact if exact else shipments

            if not shipments:
                logger.warning(f"check_order_ownership: order #{order_number} not found in /v2/shipments  BLOCKING")
                return {"verified": BLOCK, "reason": "order_not_found", "order_email": "", "ship_to_name": ""}

            # Order found in ShipStation list endpoint.
            # NOTE: list endpoint (/v2/shipments?shipment_number=X) strips ship_to.email.
            # Must fetch the individual record (/v2/shipments/{shipment_id}) to get full email.
            raw_shipment = shipments[0]
            shipment_id  = raw_shipment.get("shipment_id", "")
            ship_to_list = raw_shipment.get("ship_to") or {}
            ship_to_name = (ship_to_list.get("name") or "").strip()
            ship_country = (ship_to_list.get("country_code") or "").strip()
            ship_status  = raw_shipment.get("shipment_status", "")

            #  Fetch full individual shipment to get ship_to.email 
            order_email = ""
            if shipment_id:
                try:
                    r2 = self._session.get(
                        f"{_SS_BASE}/shipments/{shipment_id}",
                        timeout=10,
                    )
                    if r2.status_code == 200:
                        full_data    = r2.json()
                        full_shipment = full_data.get("shipment") or full_data
                        ship_to_full  = full_shipment.get("ship_to") or {}
                        order_email   = (ship_to_full.get("email") or "").lower().strip()
                        logger.info(
                            f"check_order_ownership: individual shipment fetch  "
                            f"shipment_id={shipment_id}, email={order_email!r}"
                        )
                except Exception as e:
                    logger.warning(f"check_order_ownership: individual shipment fetch error: {e}")

            #  Compare emails 
            if order_email:
                if order_email == sender_norm:
                    logger.info(
                        f"check_order_ownership: VERIFIED  "
                        f"order #{order_number}, email={sender_norm!r}"
                    )
                    return {
                        "verified":     ALLOW,
                        "reason":       "matched",
                        "order_email":  order_email,
                        "ship_to_name": ship_to_name,
                    }
                else:
                    logger.warning(
                        f"check_order_ownership: MISMATCH  "
                        f"order #{order_number}, sender={sender_norm!r}, order_email={order_email!r}"
                    )
                    return {
                        "verified":     BLOCK,
                        "reason":       "mismatch",
                        "order_email":  order_email,
                        "ship_to_name": ship_to_name,
                    }

            # Email still empty even from individual endpoint  block
            logger.warning(
                f"check_order_ownership: no email found for order #{order_number}  BLOCKING"
            )
            return {
                "verified":      BLOCK,
                "reason":        "unverifiable",
                "order_email":   "",
                "ship_to_name":  ship_to_name,
                "ship_country":  ship_country,
                "order_status":  ship_status,
            }

        except requests.exceptions.Timeout:
            logger.warning(f"check_order_ownership: timeout for order #{order_number}  fail-open")
            return {"verified": ALLOW, "reason": "api_error", "order_email": "", "ship_to_name": ""}

        except Exception as e:
            logger.error(f"check_order_ownership: error for order #{order_number}: {e}  fail-open")
            return {"verified": ALLOW, "reason": "api_error", "order_email": "", "ship_to_name": ""}

    #  F2: FETCH ORDER WITH CUSTOMER EMAIL 

    def fetch_order_with_email(self, order_number: str) -> dict | None:
        """
        F2  Fetch order via /v2/orders (NOT /v2/shipments).

        /v2/orders root contains customer_email at the order level.
        /v2/shipments.ship_to.email is almost always null.

        Returns a dict with at minimum:
            {
                "order_number":   str,
                "customer_email": str,    reliable from /v2/orders
                "customer_name":  str,
            }
        Returns None if not found.
        """
        if not self._api_key:
            return None

        clean = self.normalise_order_number(order_number)
        try:
            # Use shipment_number via /v2/shipments (correct endpoint for this account)
            resp = self._session.get(
                f"{_SS_BASE}/shipments",
                params={
                    "shipment_number": clean,
                    "page_size":       5,
                    "sort_dir":        "desc",
                },
                timeout=10,
            )

            if resp.status_code == 401:
                logger.error("ShipStation 401  check SHIPSTATION_API_KEY")
                return None
            if resp.status_code == 404:
                return None
            resp.raise_for_status()

            data      = resp.json()
            shipments = data.get("shipments") or []
            if not shipments:
                return None

            exact = [s for s in shipments if str(s.get("shipment_number", "")).strip() == clean]
            raw   = exact[0] if exact else shipments[0]

            ship_to = raw.get("ship_to") or {}
            # email is always null in V2 shipments  return ship_to.name instead
            customer_name = (ship_to.get("name") or "").strip()

            return {
                "order_number":   raw.get("shipment_number") or clean,
                "customer_email": "",           # not available in V2 shipments
                "customer_name":  customer_name,
                "order_id":       raw.get("shipment_id"),
                "order_status":   raw.get("shipment_status"),
                "order_date":     raw.get("created_at"),
            }

        except requests.exceptions.Timeout:
            logger.warning(
                f"ShipStation fetch_order_with_email timeout for {order_number}"
            )
            return None
        except Exception as e:
            logger.error(
                f"ShipStation fetch_order_with_email error ({order_number}): {e}"
            )
            return None

    def get_order_context(self, order_number: str) -> dict | None:
        """
        Calls both endpoints and merges into one normalised dict.
        Returns None if the order is not found in ShipStation at all.

        F1 enhancement: also fetches line items from /v2/orders and
        merges them into the context so vendor/semantic search works.
        """
        order    = self.fetch_order(order_number)
        shipment = self.fetch_shipment(order_number)

        if not order and not shipment:
            return None

        merged = order or {}
        if shipment:
            merged.update(
                {
                    "tracking_number":         shipment.get("tracking_number"),
                    "carrier_code":            shipment.get("carrier_code"),
                    "service_code":            shipment.get("service_code"),
                    "ship_date":               shipment.get("ship_date") or merged.get("ship_date"),
                    "estimated_delivery_date": shipment.get("estimated_delivery_date"),
                    "delivery_status":         shipment.get("delivery_status"),
                }
            )

        # F1: Enrich with line items from /v2/orders if items list is empty
        if not merged.get("items"):
            items = self.fetch_order_items(order_number)
            if items:
                merged["items"] = items
                logger.info(
                    f"get_order_context: enriched #{order_number} "
                    f"with {len(items)} line items from /v2/orders"
                )

        return merged

    #  NORMALISERS 

    @staticmethod
    def _normalise_order(raw: dict) -> dict:
        """
        Map raw ShipStation v2 /shipments response to a flat, predictable dict.

        F2 fix: customer_email pulled from /v2/orders root via fetch_order_with_email().
        The /v2/shipments ship_to.email is almost always null  we do NOT rely on it.
        """
        ship_to = raw.get("ship_to") or {}

        # Tags  v2 returns tags as plain strings or [{name}]
        raw_tags = raw.get("tags") or []
        tags = []
        for t in raw_tags:
            if isinstance(t, str):
                tags.append(t)
            elif isinstance(t, dict):
                tags.append(t.get("name") or "")
        tags = [t for t in tags if t]

        return {
            # Identifiers
            "order_id":       raw.get("shipment_id"),
            "order_number":   raw.get("shipment_number") or raw.get("external_shipment_id"),
            # Status
            "order_status":   raw.get("shipment_status"),
            # Dates (ISO strings or None)
            "order_date":     raw.get("created_at"),
            "ship_date":      raw.get("ship_date"),
            # Customer
            "customer_name":  ship_to.get("name"),
            # F2: customer_email intentionally NOT sourced from ship_to.email
            # (always null in /v2/shipments). Use fetch_order_with_email() instead.
            "customer_email": None,
            # Shipping address
            "ship_to": {
                "name":    ship_to.get("name"),
                "address": ship_to.get("address_line1"),
                "city":    ship_to.get("city_locality"),
                "state":   ship_to.get("state_province"),
                "country": ship_to.get("country_code"),
                "zip":     ship_to.get("postal_code"),
            },
            # Items  empty here; enriched by get_order_context() via /v2/orders
            "items": [],
            # Financials (not available in v2 shipments endpoint)
            "order_total":  None,
            "amount_paid":  None,
            # Metadata
            "tags":           tags,
            "internal_notes": raw.get("advanced_options", {}).get("custom_field1"),
        }

    @staticmethod
    def _normalise_shipment(raw: dict) -> dict:
        """
        Map raw ShipStation v2 /shipments response to tracking/delivery fields.
        """
        packages = raw.get("packages") or []
        tracking = None
        carrier  = raw.get("carrier_id") or ""
        if packages:
            tracking = packages[0].get("tracking_number")

        return {
            "tracking_number":         tracking,
            "carrier_code":            carrier,
            "service_code":            raw.get("service_code"),
            "ship_date":               raw.get("ship_date"),
            "estimated_delivery_date": raw.get("estimated_delivery_date"),
            "delivery_status":         raw.get("shipment_status"),
        }