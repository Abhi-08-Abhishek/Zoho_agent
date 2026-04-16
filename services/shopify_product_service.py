# services/shopify_product_service.py
"""
Shopify Product Service
Fetches live products from The Dress Outlet Shopify store.

Features:
  - get_similar_products()           price-range based suggestions (existing)
  - get_products_by_vendor()         F1: filter by vendor/designer + price band
  - semantic_product_search()        F1: Claude-powered semantic title matching
  - check_product_inventory()        F3: check if a product is in stock
  - get_oos_alternatives()           F3: same-vendor same-budget alternatives for OOS items
  - format_suggestions()             format product list for Claude prompt injection
  - format_designer_recommendations()  F1: format designer recs block
  - format_oos_alternatives()        F3: format OOS alternatives block
"""

import os
import re
import json
import logging
import requests
from dotenv import load_dotenv, set_key
from config import Config
from services.utils import strip_code_fences
from services.data_utils import safe_str, safe_lower

logger      = logging.getLogger(__name__)
_ENV_FILE   = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
load_dotenv(_ENV_FILE)

STORE       = Config.SHOPIFY_STORE
API_VERSION = os.getenv("SHOPIFY_API_VERSION", "2024-04")
BASE_URL    = f"https://{STORE}/admin/api/{API_VERSION}"


#  Token auto-refresh 
def _get_valid_token() -> str:
    token = os.getenv("SHOPIFY_ACCESS_TOKEN", "")
    try:
        r = requests.get(
            f"https://{STORE}/admin/api/{API_VERSION}/shop.json",
            headers={"X-Shopify-Access-Token": token},
            timeout=8,
        )
        if r.status_code == 200:
            return token
    except Exception:
        pass

    client_id     = os.getenv("SHOPIFY_CLIENT_ID", "")
    client_secret = os.getenv("SHOPIFY_CLIENT_SECRET", "")
    try:
        r = requests.post(
            f"https://{STORE}/admin/oauth/access_token",
            json={
                "client_id":     client_id,
                "client_secret": client_secret,
                "grant_type":    "client_credentials",
            },
            timeout=15,
        )
        if r.status_code == 200:
            new_token = r.json().get("access_token", "")
            if new_token:
                set_key(_ENV_FILE, "SHOPIFY_ACCESS_TOKEN", new_token)
                os.environ["SHOPIFY_ACCESS_TOKEN"] = new_token
                logger.info("[ShopifyProductService] Token refreshed.")
                return new_token
    except Exception as e:
        logger.error(f"[ShopifyProductService] Token refresh failed: {e}")

    raise RuntimeError("Could not obtain a valid Shopify access token.")


def _shopify_get(endpoint: str, params: dict = None) -> dict:
    token = _get_valid_token()
    url   = f"{BASE_URL}/{endpoint}"
    r     = requests.get(
        url,
        headers={
            "X-Shopify-Access-Token": token,
            "Content-Type":           "application/json",
        },
        params=params or {},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


#  Helpers 

def extract_price_from_text(text: str) -> float | None:
    """
    Try to extract a price from customer email text.
    Looks for patterns like $89, $89.99, 89 dollars, USD 89.
    """
    patterns = [
        r'\$\s*(\d+(?:\.\d{1,2})?)',
        r'(\d+(?:\.\d{1,2})?)\s*(?:USD|usd)',
        r'(\d+(?:\.\d{1,2})?)\s*dollars?',
    ]
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            return float(m.group(1))
    return None


def _fetch_all_active_products(limit: int = 250) -> list[dict]:
    """
    Fetch all active/published products from Shopify.
    Returns raw product dicts from the API.
    Internal shared helper.
    """
    try:
        params = {
            "status":           "active",
            "published_status": "published",
            "limit":            limit,
            "fields":           "id,title,variants,handle,status,vendor,tags",
        }
        data = _shopify_get("products.json", params)
        return data.get("products", [])
    except Exception as e:
        logger.error(f"[ShopifyProductService] _fetch_all_active_products error: {e}")
        return []


def _build_product_record(p: dict) -> dict | None:
    """
    Convert a raw Shopify product dict to a normalised internal record.
    Returns None if the product has no valid price.
    """
    variants = p.get("variants", [])
    if not variants:
        return None

    try:
        product_price = min(float(v.get("price", 0)) for v in variants)
    except (ValueError, TypeError):
        return None

    if product_price <= 0:
        return None

    # Inventory: total available across all variants
    total_inventory = sum(
        int(v.get("inventory_quantity") or 0)
        for v in variants
    )

    handle = p.get("handle", "")
    vendor = p.get("vendor") or ""

    return {
        "id":        p.get("id"),
        "title":     p.get("title", ""),
        "price":     product_price,
        "url":       f"https://www.thedressoutlet.com/products/{handle}",
        "vendor":    vendor,
        "handle":    handle,
        "inventory": total_inventory,
    }


#  EXISTING: Price-range based suggestions 

def get_similar_products(price: float | None, limit: int = 3) -> list[dict]:
    """
    Fetch products from Shopify in a similar price range.
    If price is known: 30% range, sorted by closeness.
    If price unknown: return top published products.
    Returns list of {title, price, url} dicts (max `limit`).
    """
    try:
        products = _fetch_all_active_products()
        results  = []

        for p in products:
            rec = _build_product_record(p)
            if not rec:
                continue
            rec["price_diff"] = abs(rec["price"] - price) if price else 0
            results.append(rec)

        if not results:
            return []

        if price:
            low      = price * 0.70
            high     = price * 1.30
            in_range = [r for r in results if low <= r["price"] <= high]
            if len(in_range) < limit:
                low      = price * 0.50
                high     = price * 1.50
                in_range = [r for r in results if low <= r["price"] <= high]
            results = sorted(in_range, key=lambda r: r["price_diff"])
        else:
            results = results[:limit * 3]

        return [
            {
                "title": r["title"],
                "price": f"${r['price']:.2f}",
                "url":   r["url"],
            }
            for r in results[:limit]
        ]

    except Exception as e:
        logger.error(f"[ShopifyProductService] get_similar_products error: {e}")
        return []


#  F1: Vendor-filtered product search 

def get_products_by_vendor(
    vendor: str,
    price: float | None = None,
    limit: int = 5,
) -> list[dict]:
    """
    F1  Filter Shopify catalog by vendor/designer + optional 30% price band.

    Args:
        vendor: Designer/brand name (e.g. "Adrianna Papell")
        price:  Reference price for band filtering (optional)
        limit:  Max results to return

    Returns list of {title, price, url, vendor} dicts.
    """
    if not vendor:
        return []

    try:
        products = _fetch_all_active_products()
        vendor_lower = safe_lower(vendor)
        results  = []

        for p in products:
            rec = _build_product_record(p)
            if not rec:
                continue

            # Vendor match  partial/case-insensitive
            rec_vendor = safe_lower(rec.get("vendor") or "")
            if vendor_lower not in rec_vendor and rec_vendor not in vendor_lower:
                continue

            rec["price_diff"] = abs(rec["price"] - price) if price else 0
            results.append(rec)

        if not results:
            logger.info(
                f"[ShopifyProductService] get_products_by_vendor: "
                f"no products found for vendor '{vendor}'"
            )
            return []

        if price:
            low      = price * 0.70
            high     = price * 1.30
            in_range = [r for r in results if low <= r["price"] <= high]
            # Widen to 50% if too few
            if len(in_range) < limit:
                low      = price * 0.50
                high     = price * 1.50
                in_range = [r for r in results if low <= r["price"] <= high]
            # Fall back to all vendor products if still too few
            if len(in_range) < 2:
                in_range = results
            results = sorted(in_range, key=lambda r: r["price_diff"])
        else:
            results = results[:limit * 3]

        logger.info(
            f"[ShopifyProductService] get_products_by_vendor: "
            f"found {len(results)} products for vendor '{vendor}'"
        )

        return [
            {
                "title":  r["title"],
                "price":  f"${r['price']:.2f}",
                "url":    r["url"],
                "vendor": r["vendor"],
            }
            for r in results[:limit]
        ]

    except Exception as e:
        logger.error(f"[ShopifyProductService] get_products_by_vendor error: {e}")
        return []


#  F1: Semantic product search via Claude 

def semantic_product_search(
    product_title: str,
    price: float | None = None,
    limit: int = 3,
    anthropic_client=None,
    model: str = "claude-3-5-sonnet-20241022",
) -> list[dict]:
    """
    F1  Semantic product matching using Claude.

    Fetches all active products  sends titles to Claude  Claude picks
    the best semantic matches based on style/occasion/category similarity
    to the purchased product.

    Args:
        product_title:    The purchased product name to match against
        price:            Reference price for band filtering (optional)
        limit:            Max results to return
        anthropic_client: An instantiated anthropic.Anthropic() client
        model:            Claude model string

    Returns list of {title, price, url} dicts.
    Falls back to price-range search if Claude is unavailable.
    """
    if not product_title:
        return get_similar_products(price=price, limit=limit)

    try:
        products = _fetch_all_active_products()
        records  = []

        for p in products:
            rec = _build_product_record(p)
            if not rec:
                continue
            # Pre-filter by price band if we have a reference price
            if price:
                low  = price * 0.50
                high = price * 1.50
                if not (low <= rec["price"] <= high):
                    continue
            records.append(rec)

        if not records:
            return []

        # Build a numbered catalog for Claude to choose from
        catalog_lines = []
        for i, rec in enumerate(records[:200], 1):  # Cap at 200 to stay within token limits
            catalog_lines.append(
                f"{i}. {rec['title']}  ${rec['price']:.2f}"
            )
        catalog_text = "\n".join(catalog_lines)

        if not anthropic_client:
            # No Claude available  fall back to price search
            logger.warning(
                "[ShopifyProductService] semantic_product_search: "
                "no anthropic_client provided, falling back to price search"
            )
            return get_similar_products(price=price, limit=limit)

        prompt = f"""A customer purchased: "{product_title}"
{"at a price of $" + f"{price:.2f}" if price else ""}

From the product catalog below, pick the {limit} products that are most similar
in style, occasion, category, or aesthetic to the purchased item.

Consider:
- Dress type (ball gown, cocktail, maxi, bridesmaid, etc.)
- Occasion (wedding, prom, formal, casual, etc.)
- Style keywords in the title
- Price proximity

Return ONLY a JSON array of the catalog numbers (integers) of your top {limit} picks.
Example: [3, 17, 42]
No explanation. No markdown. Just the JSON array.

CATALOG:
{catalog_text}"""

        response = anthropic_client.messages.create(
            model=model,
            max_tokens=128,
            temperature=0.2,
            messages=[{"role": "user", "content": prompt}],
        )

        raw = strip_code_fences(response.content[0].text)

        indices = json.loads(raw)
        if not isinstance(indices, list):
            raise ValueError(f"Expected list, got: {type(indices)}")

        selected = []
        for idx in indices[:limit]:
            try:
                rec = records[int(idx) - 1]
                selected.append({
                    "title": rec["title"],
                    "price": f"${rec['price']:.2f}",
                    "url":   rec["url"],
                })
            except (IndexError, ValueError, TypeError):
                continue

        logger.info(
            f"[ShopifyProductService] semantic_product_search: "
            f"Claude selected {len(selected)} matches for '{product_title}'"
        )
        return selected

    except Exception as e:
        logger.error(
            f"[ShopifyProductService] semantic_product_search error: {e}  "
            f"falling back to price search"
        )
        return get_similar_products(price=price, limit=limit)


#  F3: Inventory check 

def check_product_inventory(product_title_or_sku: str) -> bool:
    """
    F3  Check if a product is in stock.

    Searches Shopify catalog for a product matching the title or SKU.
    Returns True if any variant has inventory_quantity > 0.
    Returns True (assume in stock) if the product cannot be found 
    we only flag OOS when we can positively confirm it.

    Args:
        product_title_or_sku: Product name or SKU string

    Returns:
        True   in stock (or unknown)
        False  confirmed out of stock
    """
    if not product_title_or_sku:
        return True

    try:
        products = _fetch_all_active_products()
        query    = safe_lower(product_title_or_sku)

        for p in products:
            title = safe_lower(p.get("title") or "")
            variants = p.get("variants") or []

            # Check title match
            title_match = query in title or title in query

            # Check SKU match across variants
            sku_match = any(
                query == safe_lower(v.get("sku") or "")
                for v in variants
            )

            if title_match or sku_match:
                # Found the product  check inventory
                total = sum(
                    int(v.get("inventory_quantity") or 0)
                    for v in variants
                )
                in_stock = total > 0
                logger.info(
                    f"[ShopifyProductService] check_product_inventory: "
                    f"'{product_title_or_sku}'  inventory={total}, "
                    f"in_stock={in_stock}"
                )
                return in_stock

        # Product not found  assume in stock to avoid false OOS flags
        logger.info(
            f"[ShopifyProductService] check_product_inventory: "
            f"'{product_title_or_sku}' not found in catalog  assuming in stock"
        )
        return True

    except Exception as e:
        logger.error(f"[ShopifyProductService] check_product_inventory error: {e}")
        return True  # Fail safe  don't false-flag as OOS


#  F3: OOS alternatives 

def get_oos_alternatives(
    vendor: str,
    price: float | None,
    exclude_title: str = "",
    limit: int = 3,
) -> list[dict]:
    """
    F3  Find in-stock alternatives for an out-of-stock product.

    Same vendor + price band (30%), excludes the OOS product itself,
    only returns products with inventory > 0.

    Args:
        vendor:        Designer/brand name
        price:         Reference price for band filtering
        exclude_title: Title of the OOS product to exclude from results
        limit:         Max results to return

    Returns list of {title, price, url, vendor} dicts.
    Falls back to price-range search across all vendors if vendor yields nothing.
    """
    try:
        products      = _fetch_all_active_products()
        vendor_lower  = safe_lower(vendor or "")
        exclude_lower = safe_lower(exclude_title or "")
        results       = []

        for p in products:
            rec = _build_product_record(p)
            if not rec:
                continue

            # Must be in stock
            if rec["inventory"] <= 0:
                continue

            # Exclude the OOS product itself
            if exclude_lower and exclude_lower in safe_lower(rec["title"]):
                continue

            # Vendor filter (if vendor provided)
            if vendor_lower:
                rec_vendor = safe_lower(rec.get("vendor") or "")
                if vendor_lower not in rec_vendor and rec_vendor not in vendor_lower:
                    continue

            rec["price_diff"] = abs(rec["price"] - price) if price else 0
            results.append(rec)

        if price:
            low      = price * 0.70
            high     = price * 1.30
            in_range = [r for r in results if low <= r["price"] <= high]
            if len(in_range) < limit:
                low      = price * 0.50
                high     = price * 1.50
                in_range = [r for r in results if low <= r["price"] <= high]
            if in_range:
                results = sorted(in_range, key=lambda r: r["price_diff"])
            else:
                results = sorted(results, key=lambda r: r["price_diff"])

        # If vendor search yielded nothing, fall back to all vendors in price band
        if not results and vendor_lower:
            logger.info(
                f"[ShopifyProductService] get_oos_alternatives: "
                f"no vendor match for '{vendor}'  broadening to all vendors"
            )
            return get_oos_alternatives(
                vendor="",
                price=price,
                exclude_title=exclude_title,
                limit=limit,
            )

        logger.info(
            f"[ShopifyProductService] get_oos_alternatives: "
            f"found {len(results)} alternatives for '{exclude_title}' "
            f"(vendor='{vendor}', price={price})"
        )

        return [
            {
                "title":  r["title"],
                "price":  f"${r['price']:.2f}",
                "url":    r["url"],
                "vendor": r["vendor"],
            }
            for r in results[:limit]
        ]

    except Exception as e:
        logger.error(f"[ShopifyProductService] get_oos_alternatives error: {e}")
        return []


#  INVENTORY INTELLIGENCE (F4) 

LOW_STOCK_THRESHOLD      = 10
CRITICAL_STOCK_THRESHOLD = 3


def _inventory_status(qty: int) -> str:
    """Translate a raw inventory count into a human-readable status label."""
    if qty <= 0:
        return "Out of Stock"
    elif qty <= CRITICAL_STOCK_THRESHOLD:
        return "Critical Stock"
    elif qty <= LOW_STOCK_THRESHOLD:
        return "Low Stock"
    else:
        return "In Stock"


def _title_to_handle(title: str) -> str:
    """Convert a product title to a Shopify-style handle slug."""
    slug = safe_lower(title)
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"\s+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug


def find_product_by_title_or_handle(title_query: str, vendor: str = "") -> dict | None:
    """
    F4  Find a Shopify product by title fragment or derived handle.

    Strategy:
      1. Try exact handle match via products.json?handle=<slug>  (fastest)
      2. Try partial handle match using the first significant words
      3. Fall back to substring title search across the catalog
      4. Optionally narrow by vendor first

    Args:
        title_query: Product name as the customer wrote it, e.g.
                     "Nox Anabel R1299 Long Formal Slit Prom Gown"
        vendor:      Optional vendor/brand to narrow search

    Returns:
        Raw Shopify product dict, or None if not found.
    """
    if not title_query:
        return None

    handle_slug  = _title_to_handle(title_query)
    query_lower  = safe_lower(title_query)
    vendor_lower = safe_lower(vendor)

    try:
        #  Step 1: exact handle lookup 
        try:
            data = _shopify_get("products.json", {"handle": handle_slug})
            products = data.get("products", [])
            if products:
                logger.info(
                    f"[F4] find_product: exact handle match for '{handle_slug}'"
                )
                return products[0]
        except Exception:
            pass

        #  Step 2: search full catalog 
        all_products = _fetch_all_active_products()

        # Narrow by vendor if provided
        if vendor_lower:
            pool = [
                p for p in all_products
                if safe_lower(p.get("vendor") or "") == vendor_lower
            ]
            if not pool:
                pool = all_products   # fall back if vendor yields nothing
        else:
            pool = all_products

        best_match  = None
        best_score  = 0

        for p in pool:
            title  = safe_lower(p.get("title")  or "")
            handle = safe_lower(p.get("handle") or "")

            # Score: count how many meaningful words from query appear in title
            words   = [w for w in query_lower.split() if len(w) > 2]
            matches = sum(1 for w in words if w in title or w in handle)
            score   = matches / max(len(words), 1)

            if score > best_score:
                best_score = score
                best_match = p

        # Require at least 40% word overlap to avoid false positives
        if best_match and best_score >= 0.4:
            logger.info(
                f"[F4] find_product: title match '{best_match.get('title')}' "
                f"(score={best_score:.2f}) for query='{title_query}'"
            )
            return best_match

        logger.info(f"[F4] find_product: no match for '{title_query}'")
        return None

    except Exception as e:
        logger.error(f"[F4] find_product_by_title_or_handle error: {e}")
        return None


def check_sku_inventory(sku: str, vendor: str = "") -> dict:
    """
    F4  Look up a specific SKU on Shopify and return its inventory status.

    Searches products filtered by vendor (fast) then falls back to full catalog.
    Returns a structured dict with status label, raw count, and product context.

    Args:
        sku:    Full SKU string, e.g. "D-AE81122797-Navy-14"
        vendor: Designer name to narrow the search (optional but faster)

    Returns:
        {
            "sku":           str,
            "product_title": str,
            "vendor":        str,
            "inventory":     int,
            "status":        "In Stock" | "Low Stock" | "Critical Stock" | "Out of Stock",
            "found":         bool,
        }
    """
    sku_lower = safe_lower(sku)

    not_found = {
        "sku":           sku,
        "product_title": "",
        "vendor":        vendor,
        "inventory":     0,
        "status":        "Out of Stock",
        "found":         False,
    }

    try:
        products = _fetch_all_active_products()

        # Narrow to vendor first if provided
        vendor_lower = safe_lower(vendor)
        if vendor_lower:
            pool = [
                p for p in products
                if safe_lower(p.get("vendor") or "") == vendor_lower
            ]
            # Fall back to full catalog if vendor yields nothing
            if not pool:
                pool = products
        else:
            pool = products

        for p in pool:
            for v in (p.get("variants") or []):
                if safe_lower(v.get("sku") or "") == sku_lower:
                    qty = int(v.get("inventory_quantity") or 0)
                    logger.info(
                        f"[F4] check_sku_inventory: SKU={sku!r} found "
                        f"in product={p.get('title')!r}, qty={qty}"
                    )
                    return {
                        "sku":           sku,
                        "product_title": p.get("title", ""),
                        "vendor":        p.get("vendor", vendor),
                        "inventory":     qty,
                        "status":        _inventory_status(qty),
                        "found":         True,
                    }

        logger.info(f"[F4] check_sku_inventory: SKU={sku!r} not found in catalog")
        return not_found

    except Exception as e:
        logger.error(f"[F4] check_sku_inventory error for SKU={sku!r}: {e}")
        return not_found


def get_all_variant_inventory(style_or_title: str, vendor: str = "") -> list:
    """
    F4  Return inventory for every variant of a product, identified by
    style number or title fragment, optionally filtered by vendor.

    Used to show "other available sizes / colors" in the inventory block.

    Args:
        style_or_title: Style number (e.g. "D-AE81122797") or title substring
        vendor:         Designer name to narrow the search (optional)

    Returns list of dicts, one per variant:
        [
            {
                "sku":       str,
                "color":     str,
                "size":      str,
                "inventory": int,
                "status":    str,
            },
            ...
        ]
    Sorted: In Stock first, then Low/Critical, then Out of Stock.
    """
    query        = style_or_title.strip().lower()
    vendor_lower = vendor.strip().lower()

    try:
        products = _fetch_all_active_products()

        for p in products:
            # Vendor filter
            if vendor_lower and (p.get("vendor") or "").lower().strip() != vendor_lower:
                continue

            title  = (p.get("title")  or "").lower()
            handle = (p.get("handle") or "").lower()

            # Match by style in any variant SKU, title, or handle
            sku_match = any(
                query in (v.get("sku") or "").lower()
                for v in (p.get("variants") or [])
            )
            if not (sku_match or query in title or query in handle):
                continue

            # Found the product  return all variant inventories
            results = []
            for v in (p.get("variants") or []):
                qty = int(v.get("inventory_quantity") or 0)
                results.append({
                    "sku":       v.get("sku", ""),
                    "color":     v.get("option1", ""),
                    "size":      v.get("option2", ""),
                    "inventory": qty,
                    "status":    _inventory_status(qty),
                })

            # Sort: In Stock  Low/Critical  Out of Stock
            _order = {"In Stock": 0, "Low Stock": 1, "Critical Stock": 2, "Out of Stock": 3}
            results.sort(key=lambda x: _order.get(x["status"], 4))

            logger.info(
                f"[F4] get_all_variant_inventory: {len(results)} variants "
                f"found for style={style_or_title!r}"
            )
            return results

        logger.info(f"[F4] get_all_variant_inventory: no product found for style={style_or_title!r}")
        return []

    except Exception as e:
        logger.error(f"[F4] get_all_variant_inventory error: {e}")
        return []


#  FORMATTERS 

def format_suggestions(products: list[dict]) -> str:
    """
    Format product suggestions as a plain-text block for injection into Claude prompt.
    Existing function  unchanged.
    """
    if not products:
        return ""

    lines = ["SIMILAR PRODUCTS FROM THE DRESS OUTLET (include these in your reply):"]
    for i, p in enumerate(products, 1):
        lines.append(f"  {i}. {p['title']}  {p['price']}\n     {p['url']}")
    return "\n".join(lines)


def format_designer_recommendations(
    items: list[dict],
    recommendations: list[dict],
    vendor: str = "",
) -> str:
    """
    F1  Format designer/semantic recommendations block for Claude prompt injection.

    Args:
        items:           Line items from the customer's order
        recommendations: List of {title, price, url} product dicts
        vendor:          Designer/brand name (for the header)

    Returns formatted block string, or empty string if no recommendations.
    """
    if not recommendations:
        return ""

    purchased_titles = [item.get("name", "") for item in items if item.get("name")]
    purchased_str    = (
        ", ".join(purchased_titles[:3]) if purchased_titles else "their recent purchase"
    )

    designer_str = f" from {vendor}" if vendor else ""
    header = (
        f"DESIGNER RECOMMENDATIONS{designer_str} "
        f"(based on customer's purchase of: {purchased_str})\n"
        f"Include 2-3 of these in your reply as personalised suggestions:"
    )

    lines = [header]
    for i, p in enumerate(recommendations, 1):
        price_str  = p.get("price", "")
        vendor_str = f"  {p['vendor']}" if p.get("vendor") else ""
        lines.append(
            f"  {i}. {p['title']}{vendor_str}  {price_str}\n"
            f"     {p['url']}"
        )

    return "\n".join(lines)


def format_oos_alternatives(
    oos_item_name: str,
    alternatives: list[dict],
) -> str:
    """
    F3  Format out-of-stock alternatives block for Claude prompt injection.

    Args:
        oos_item_name: Name of the out-of-stock product
        alternatives:  List of {title, price, url} in-stock alternatives

    Returns formatted block string, or empty string if no alternatives.
    """
    if not alternatives:
        return ""

    lines = [
        f"OUT OF STOCK ALTERNATIVES for '{oos_item_name}':",
        f"The item above is currently out of stock. Include these in-stock "
        f"alternatives in your reply so the customer has options immediately:",
    ]
    for i, p in enumerate(alternatives, 1):
        vendor_str = f" ({p['vendor']})" if p.get("vendor") else ""
        lines.append(
            f"  {i}. {p['title']}{vendor_str}  {p['price']}\n"
            f"     {p['url']}"
        )

    return "\n".join(lines)


#  PRODUCT NAME SEARCH 
# Used by both agents when a customer mentions a product name without an order.

def extract_product_name(text: str) -> str | None:
    """
    Try to extract a product name/style number from customer text.

    Patterns detected:
      - Style numbers:  "style R1299", "style# 1234", "Style 1234"
      - SKU patterns:   "SKU ABC123"
      - Quoted names:   "the Long Formal Gown"

    Returns the extracted query string, or None if nothing found.
    Used by draft_reply() to trigger search_products_by_title().
    """
    # Style number pattern
    m = re.search(
        r'style\s*#?\s*([A-Z0-9][-A-Z0-9]{2,12})', text, re.IGNORECASE
    )
    if m:
        return m.group(1).strip()

    # SKU pattern
    m = re.search(r'SKU\s*#?\s*([A-Z0-9][-A-Z0-9]{3,15})', text, re.IGNORECASE)
    if m:
        return m.group(1).strip()

    # Quoted product name (10-60 chars)
    m = re.search(r'["\u201c]([^"\u201d]{10,60})["\u201d]', text)
    if m:
        return m.group(1).strip()

    return None


def search_products_by_title(
    query: str,
    limit: int = 3,
) -> list[dict]:
    """
    Search Shopify products by title/handle substring match.

    Used when the customer mentions a product name without an order number.
    Both agents call this through the shared product_question flow.

    Search priority:
      1. Exact substring in title  (score=3)
      2. Exact substring in handle (score=2)
      3. 2+ word overlap           (score=1)

    Returns list of {title, price, url, vendor} dicts (max `limit`).
    """
    try:
        products = _fetch_all_active_products()
        query_lower = query.lower().strip()
        query_words = [w for w in query_lower.split() if len(w) > 2]
        
        # Identify vendor boost from query
        vendors = set(safe_lower(p.get("vendor", "")) for p in products if p.get("vendor"))
        vendor_in_query = next((v for v in vendors if v in query_lower), None)

        scored: list[tuple[float, dict]] = []

        for p in products:
            title       = safe_lower(p.get("title") or "")
            handle      = safe_lower(p.get("handle") or "")
            p_vendor    = safe_lower(p.get("vendor") or "")
            title_words = set(title.split())

            score = 0
            
            # 1. Exact substring matches (High weight)
            if query_lower in title:
                score += 4
            elif query_lower in handle:
                score += 3
            
            # 2. Word overlap (Flexible weight)
            overlap = sum(1 for w in query_words if w in title_words or w in handle)
            if overlap >= 1:
                score += (overlap / max(len(query_words), 1)) * 2
            
            # 3. Vendor Match Boost
            if vendor_in_query and vendor_in_query in p_vendor:
                score += 2
                
            if score < 1:
                continue

            record = _build_product_record(p)
            if record:
                scored.append((score, record))

        scored.sort(key=lambda x: x[0], reverse=True)

        results = [
            {
                "title":  r["title"],
                "price":  f"${r['price']:.2f}",
                "url":    r["url"],
                "vendor": r.get("vendor", ""),
            }
            for _, r in scored[:limit]
        ]

        logger.info(
            f"[ShopifyProductService] search_products_by_title: "
            f"query={query!r}  {len(results)} match(es)"
        )
        return results

    except Exception as e:
        logger.error(f"[ShopifyProductService] search_products_by_title error: {e}")
        return []