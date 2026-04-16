# services/shopify_order_service.py
"""
Shopify Order Service  look up customer email by order number.

Used by F2 (check_order_ownership) to verify the sender's email
against the Shopify order, since ShipStation V2 does not store customer_email.

Requires Shopify access token with:
    - read_orders
    - read_customers

To add scopes:
    Shopify Admin  Apps  Develop apps  your app
     Configuration  Admin API access scopes
     Add: read_orders, read_customers
     Save  Rotate API credentials token
     Update SHOPIFY_ACCESS_TOKEN in zoho_agent/.env
"""

import os
import logging
import requests
from config import Config

logger      = logging.getLogger(__name__)
_STORE      = Config.SHOPIFY_STORE
_API_VER    = os.getenv("SHOPIFY_API_VERSION", "2024-04")
_BASE       = f"https://{_STORE}/admin/api/{_API_VER}"


def _headers() -> dict:
    """Build auth headers using current token from env."""
    token = os.getenv("SHOPIFY_ACCESS_TOKEN", "")
    return {
        "X-Shopify-Access-Token": token,
        "Content-Type":           "application/json",
    }


def get_order_email_by_number(order_number: str) -> dict:
    """
    Look up a Shopify order by its order number and return the customer email.

    Args:
        order_number: The order number as a string (e.g. "231676")

    Returns:
        {
            "found":         bool,
            "email":         str,   customer email (lowercase, stripped)
            "customer_name": str,   full name
            "order_name":    str,   Shopify order name e.g. "#231676"
            "created_at":    str,
            "error":         str | None   "no_scope" | "not_found" | "api_error"
        }
    """
    clean = str(order_number).lstrip("#").strip()

    try:
        resp = requests.get(
            f"{_BASE}/orders.json",
            params={
                "name":   f"#{clean}",
                "status": "any",
                "fields": "id,name,order_number,email,customer,created_at",
            },
            headers=_headers(),
            timeout=12,
        )

        #  Scope not granted 
        if resp.status_code == 403:
            logger.warning(
                "get_order_email_by_number: Shopify 403  token missing "
                "read_orders scope. Add it in Shopify Admin  Develop apps."
            )
            return {
                "found": False, "email": "", "customer_name": "",
                "order_name": "", "created_at": "", "error": "no_scope",
            }

        if resp.status_code == 401:
            logger.error("get_order_email_by_number: Shopify 401  invalid token")
            return {
                "found": False, "email": "", "customer_name": "",
                "order_name": "", "created_at": "", "error": "api_error",
            }

        resp.raise_for_status()

        orders = resp.json().get("orders") or []

        if not orders:
            logger.info(f"get_order_email_by_number: order #{clean} not found in Shopify")
            return {
                "found": False, "email": "", "customer_name": "",
                "order_name": "", "created_at": "", "error": "not_found",
            }

        order         = orders[0]
        email         = (order.get("email") or "").lower().strip()
        customer      = order.get("customer") or {}
        customer_name = (
            f"{customer.get('first_name', '')} {customer.get('last_name', '')}".strip()
            or (order.get("shipping_address") or {}).get("name", "")
        )

        # Fallback: customer.email if order email is blank
        if not email:
            email = (customer.get("email") or "").lower().strip()

        logger.info(
            f"get_order_email_by_number: found order #{clean}  "
            f"email={email!r}, name={customer_name!r}"
        )

        return {
            "found":         True,
            "email":         email,
            "customer_name": customer_name,
            "order_name":    order.get("name", f"#{clean}"),
            "created_at":    order.get("created_at", ""),
            "error":         None,
        }

    except requests.exceptions.Timeout:
        logger.warning(f"get_order_email_by_number: timeout for #{clean}")
        return {
            "found": False, "email": "", "customer_name": "",
            "order_name": "", "created_at": "", "error": "api_error",
        }
    except Exception as e:
        logger.error(f"get_order_email_by_number: error for #{clean}: {e}")
        return {
            "found": False, "email": "", "customer_name": "",
            "order_name": "", "created_at": "", "error": "api_error",
        }
