# services/freshdesk_service.py

"""
Freshdesk Service - Handles all Freshdesk API operations
Uses API Key authentication (Base64 encoded)
Fetches tickets with full conversation threads + customer image attachments
including inline images embedded in email HTML bodies.
"""

import base64
import logging
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import Config
from services.data_utils import safe_str, safe_lower, safe_split

logger = logging.getLogger(__name__)


# Image MIME types we treat as displayable photos/screenshots
IMAGE_CONTENT_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/tiff",
    "image/svg+xml",
}


class FreshdeskService:
    """
    Handles Freshdesk API authentication and all ticket operations.

    Authentication:
    - Uses API Key (Base64 encoded as Basic Auth)
    - Format: base64(api_key:X) where X is a placeholder password

    Features:
    - Fetch open/pending tickets
    - Get full conversation thread for each ticket
    - Parse all ticket metadata and replies
    - Rate limit handling with automatic retry
    - Download and expose customer image attachments
    - Extract inline images embedded in email HTML bodies (cid:, https, base64)
    """

    def __init__(self):
        self.domain   = Config.FRESHDESK_DOMAIN
        self.api_key  = Config.FRESHDESK_API_KEY
        self.base_url = f"https://{self.domain}/api/v2"

        credentials = base64.b64encode(
            f"{self.api_key}:X".encode("utf-8")
        ).decode("utf-8")

        self.headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type":  "application/json",
        }

        self.session = self._build_session()
        self._contact_cache: dict[int, dict] = {}  # Cache to prevent "Unknown" names
        self._contact_lock = threading.Lock()      # For thread-safe caching
        logger.info(f"FreshdeskService initialized for domain: {self.domain}")

    # 
    # SESSION + RETRY SETUP
    # 

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry_strategy = Retry(
            total=5,
            backoff_factor=2,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET", "POST", "PUT"],
            raise_on_status=False,
        )
        # Increase pool size to 20 to support parallel fetching without overload
        adapter = HTTPAdapter(
            pool_connections=20,
            pool_maxsize=20,
            max_retries=retry_strategy
        )
        session.mount("https://", adapter)
        session.mount("http://",  adapter)
        return session

    # 
    # CORE API REQUEST HANDLER
    # 

    def _make_request(
        self,
        method: str,
        endpoint: str,
        params: dict = None,
        payload: dict = None,
    ) -> Optional[dict | list]:
        url = f"{self.base_url}{endpoint}"

        try:
            response = self.session.request(
                method=method,
                url=url,
                headers=self.headers,
                params=params,
                json=payload,
                timeout=30,
            )

            if response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After", 60))
                logger.warning(f"Rate limited. Waiting {retry_after}s...")
                time.sleep(retry_after)
                return self._make_request(method, endpoint, params, payload)

            if response.status_code == 401:
                logger.error("Freshdesk authentication failed.")
                return None

            if response.status_code == 404:
                logger.warning(f"Freshdesk resource not found: {endpoint}")
                return None

            response.raise_for_status()

            if response.text.strip():
                return response.json()
            return {}

        except requests.exceptions.ConnectionError:
            logger.error(f"Cannot connect to Freshdesk at {self.domain}.")
            return None
        except requests.exceptions.Timeout:
            logger.error(f"Freshdesk API request timed out: {endpoint}")
            return None
        except requests.exceptions.RequestException as e:
            logger.error(f"Freshdesk API request failed [{endpoint}]: {e}")
            return None

    # 
    # FETCH TICKETS
    # 

    def get_tickets(
        self,
        status: str = "open",
        max_pages: int = 10,
        per_page: int = 30,
        include_conversations: bool = True,
    ) -> list[dict]:
        status_map = {
            "open":     2,
            "pending":  3,
            "resolved": 4,
            "closed":   5,
        }

        all_tickets = []
        status_code = (
            status_map.get(status.lower())
            if status.lower() != "all"
            else None
        )

        logger.info(
            f"Fetching Freshdesk tickets | status={status} | "
            f"include_conversations={include_conversations}"
        )

        if status_code:
            raw_tickets = self._fetch_via_search(
                query=f"status:{status_code}",
                max_results=per_page * max_pages,
            )

            req_ids = list({t.get("requester_id") for t in raw_tickets if t.get("requester_id")})
            self._fetch_contacts_parallel(req_ids)
        else:
            params = {
                "per_page":   min(per_page, 100),
                "order_by":   "created_at",
                "order_type": "desc",
                "include":    "requester",
            }
            raw_tickets = []
            for page_num in range(1, max_pages + 1):
                params["page"] = page_num
                batch = self._make_request("GET", "/tickets", params=params)
                if not batch:
                    break
                raw_tickets.extend(batch)
                if len(batch) < params["per_page"]:
                    break
                time.sleep(0.5)

        # Parallelize conversation + image collection for all fetched tickets
        def _enrich_ticket(raw_t: dict) -> dict:
            # Inject requester from cache if missing
            rid = raw_t.get("requester_id")
            if not raw_t.get("requester") and rid in self._contact_cache:
                raw_t["requester"] = self._contact_cache[rid]

            ticket = self._parse_ticket(raw_t)

            if include_conversations:
                # This call handles its own pagination/requests
                ticket["conversations"]      = self.get_ticket_conversations(ticket["id"])
                ticket["conversation_count"] = len(ticket["conversations"])
            else:
                ticket["conversations"]      = []
                ticket["conversation_count"] = 0

            ticket["customer_images"] = self._collect_customer_images(ticket)
            return ticket

        with ThreadPoolExecutor(max_workers=10) as executor:
            all_tickets = list(executor.map(_enrich_ticket, raw_tickets))

        logger.info(f"Fetched {len(all_tickets)} tickets total from Freshdesk (parallel enriched)")
        return all_tickets

    def has_active_ticket(self, email: str) -> bool:
        """
        Check if a customer has any 'Open' (2) or 'Pending' (3) tickets.
        
        Used to prevent duplicate Email Agent drafts if a Freshdesk 
        ticket already exists for the same inquiry.
        """
        if not email:
            return False
            
        # Freshdesk Search API: email:'...' AND (status:2 OR status:3)
        # We only care if AT LEAST ONE exists.
        clean_email = safe_lower(email)
        if not clean_email:
            return False
        
        query = f"email:'{clean_email.strip()}' AND (status:2 OR status:3)"
        
        try:
            # We only need to check if ANY results exist, so max_results=1 is enough
            results = self._fetch_via_search(query=query, max_results=1)
            return len(results) > 0
        except Exception as e:
            logger.error(f"Error checking active tickets for {email}: {e}")
            return False

    def _fetch_via_search(self, query: str, max_results: int = 100) -> list[dict]:
        results = []
        page    = 1

        while len(results) < max_results:
            data = self._make_request(
                "GET",
                "/search/tickets",
                params={"query": f'"{query}"', "page": page},
            )
            if not data:
                break

            batch = data.get("results", []) if isinstance(data, dict) else []
            if not batch:
                break

            results.extend(batch)
            total = data.get("total", 0) if isinstance(data, dict) else 0
            if len(results) >= total or len(results) >= max_results:
                break

            page += 1
            time.sleep(0.4)

        return results[:max_results]

    def get_contact_by_id(self, contact_id: int) -> Optional[dict]:
        """
        Fetch a single contact by ID with thread-safe caching.
        """
        with self._contact_lock:
            if contact_id in self._contact_cache:
                return self._contact_cache[contact_id]

        contact = self._make_request("GET", f"/contacts/{contact_id}")
        if contact and isinstance(contact, dict):
            with self._contact_lock:
                self._contact_cache[contact_id] = contact
            return contact
        return None

    def _fetch_contacts_parallel(self, contact_ids: list[int]) -> None:
        """
        Fetch multiple contacts concurrently using a thread pool.
        This provides high performance while avoiding API search limitations.
        """
        if not contact_ids:
            return

        # Skip IDs already in cache
        with self._contact_lock:
            to_fetch = [cid for cid in contact_ids if cid and cid not in self._contact_cache]
        
        if not to_fetch:
            return

        logger.info(f"Parallel fetching {len(to_fetch)} contacts from Freshdesk status search")

        # Use a pool of 5 workers to be polite to the API rate limit
        with ThreadPoolExecutor(max_workers=5) as executor:
            executor.map(self.get_contact_by_id, to_fetch)

    def get_ticket_by_id(
        self,
        ticket_id: int,
        include_conversations: bool = True,
    ) -> Optional[dict]:
        logger.info(f"Fetching Freshdesk ticket #{ticket_id}")

        raw_ticket = self._make_request(
            "GET",
            f"/tickets/{ticket_id}",
            params={"include": "requester,company,conversations"},
        )

        if not raw_ticket:
            logger.warning(f"Ticket #{ticket_id} not found")
            return None

        ticket = self._parse_ticket(raw_ticket)

        if include_conversations:
            ticket["conversations"]      = self.get_ticket_conversations(ticket_id)
            ticket["conversation_count"] = len(ticket["conversations"])
        else:
            ticket["conversations"]      = []
            ticket["conversation_count"] = 0

        ticket["customer_images"] = self._collect_customer_images(ticket)
        return ticket


    # notification send to slack if ticket is unassigned before 2 hours

    def get_unassigned_recent_tickets(self, hours: int = 2) -> list[dict]:
        """
        Fetch tickets created in the last X hours that are unassigned (responder_id: null).
        Uses the search API for efficiency filtering by date, then filters by exact time in Python.
        """
        from datetime import datetime, timedelta, timezone
        
        # Calculate time threshold
        now = datetime.now(timezone.utc)
        threshold = now - timedelta(hours=hours)
        
        # Freshdesk Search API works best with YYYY-MM-DD
        # We fetch everything from "today" (threshold date) that is unassigned
        date_str = threshold.strftime("%Y-%m-%d")
        
        # Freshdesk Search Query: created_at > date AND status:2 (open) AND agent_id:null
        query = f"created_at:>'{date_str}' AND status:2 AND agent_id:null"
        
        logger.info(f"Searching for unassigned tickets since {date_str} (Full threshold: {threshold.isoformat()})")
        
        raw_tickets = self._fetch_via_search(query, max_results=100)
        
        result = []
        threshold_ts = threshold.timestamp()
        
        for raw in raw_tickets:
            ticket = self._parse_ticket(raw)
            
            # Filter by exact timestamp in Python
            if ticket.get("created_at_ts", 0) >= threshold_ts:
                result.append(ticket)
            
        logger.info(f"Search found {len(raw_tickets)} tickets today; {len(result)} match the {hours}-hour window.")
        return result

    # 
    # CONVERSATION THREADS
    # 

    def get_ticket_conversations(self, ticket_id: int) -> list[dict]:
        all_conversations = []
        page = 1

        while True:
            raw_convos = self._make_request(
                "GET",
                f"/tickets/{ticket_id}/conversations",
                params={"page": page, "per_page": 100},
            )
            if not raw_convos:
                break

            for raw_convo in raw_convos:
                parsed = self._parse_conversation(raw_convo)
                all_conversations.append(parsed)

            if len(raw_convos) < 100:
                break

            page += 1
            time.sleep(0.3)

        all_conversations.sort(key=lambda c: c.get("created_at_ts", 0))

        logger.debug(
            f"Ticket #{ticket_id}: "
            f"fetched {len(all_conversations)} conversation entries"
        )
        return all_conversations

    # 
    # IMAGE COLLECTION   core of the fix
    # 

    def _collect_customer_images(self, ticket: dict) -> list[dict]:
        """
        Collect every image the customer sent  from two sources:

        1. FILE ATTACHMENTS   items in the `attachments[]` array where
                               content_type is an image type.
                               (Freshdesk surfaces these for normal uploads.)

        2. INLINE IMAGES      <img> tags inside `body_html`.
                               Yahoo Mail / Gmail / Outlook all embed
                               pasted screenshots this way.  Three sub-cases:
                               a. cid: reference   match against the
                                  conversation's own attachment list
                                  (Freshdesk marks these inline:true)
                               b. https:// URL     direct CDN link;
                                  we store it so the UI can fetch it
                               c. data:image/...   already base64-encoded
                                  in the HTML; we extract it directly
        """
        images = []
        seen_ids  = set()   # attachment IDs already added
        seen_urls = set()   # URLs / data-uri hashes already added

        def _add(img: dict) -> None:
            """Deduplicate by ID first, then by URL, then append."""
            att_id = img.get("id")
            if att_id and att_id in seen_ids:
                return
            if att_id:
                seen_ids.add(att_id)
                images.append(img)
                return

            # No ID (inline images)  deduplicate by URL
            url = img.get("url") or ""
            if url and url in seen_urls:
                return
            if url:
                seen_urls.add(url)
            images.append(img)

        #  1. Original ticket description attachments 
        for att in ticket.get("attachments") or []:
            if self._is_image(att):
                _add({
                    **att,
                    "source":          "ticket_attachment",
                    "conversation_id": None,
                    "is_customer":     True,
                    "inline":          False,
                })

        #  2. Inline images in the original ticket body 
        ticket_html = ticket.get("description_html") or ""
        if ticket_html:
            inline_from_ticket = self._extract_inline_images(
                html=ticket_html,
                # No attachment list for the ticket description itself
                attachment_list=[],
                conversation_id=None,
            )
            for img in inline_from_ticket:
                _add(img)

        #  3. Walk every customer conversation message 
        for convo in ticket.get("conversations") or []:
            if not convo.get("is_customer_reply"):
                continue

            # 3a. File attachments on this reply
            for att in convo.get("attachments") or []:
                if self._is_image(att):
                    _add({
                        **att,
                        "source":          "conversation_attachment",
                        "conversation_id": convo.get("id"),
                        "is_customer":     True,
                        "inline":          att.get("inline", False),
                    })

            # 3b. Inline <img> tags inside the HTML body
            convo_html = convo.get("body_html") or ""
            if convo_html:
                inline_imgs = self._extract_inline_images(
                    html=convo_html,
                    attachment_list=convo.get("attachments") or [],
                    conversation_id=convo.get("id"),
                )
                for img in inline_imgs:
                    _add(img)

        if images:
            logger.debug(
                f"Ticket #{ticket.get('id')}: "
                f"found {len(images)} customer image(s) "
                f"(attachments + inline)"
            )

        return images

    def _extract_inline_images(
        self,
        html: str,
        attachment_list: list[dict],
        conversation_id: Optional[int],
    ) -> list[dict]:
        """
        Parse <img src="..."> tags out of an HTML body and return
        image dicts in the same shape as parsed file attachments.

        Handles three src formats:
          cid:xxxx        matched to attachment_list by Content-ID
          https://...     external / CDN URL stored as-is
          data:image/...  base64 blob extracted directly from HTML
        """
        results = []

        # Build a Content-ID  attachment lookup for cid: resolution
        cid_map: dict[str, dict] = {}
        for att in attachment_list:
            raw_cid = att.get("content_id") or att.get("cid") or ""
            if raw_cid:
                # Strip angle brackets  <abc@xyz>  abc@xyz
                clean_cid = raw_cid.strip("<>").strip()
                cid_map[clean_cid] = att

        # Find every <img ...> tag
        img_tags = re.findall(r'<img[^>]+>', html, flags=re.IGNORECASE)

        for tag in img_tags:
            src_match = re.search(r'src=["\']([^"\']+)["\']', tag, re.IGNORECASE)
            if not src_match:
                continue

            src = src_match.group(1).strip()

            #  Case A: cid: inline reference 
            if src.lower().startswith("cid:"):
                cid_value = src[4:].strip()
                matched_att = cid_map.get(cid_value)

                if matched_att and self._is_image(matched_att):
                    results.append({
                        "id":              matched_att.get("id"),
                        "name":            matched_att.get("name", "inline_image"),
                        "content_type":    matched_att.get("content_type", "image/jpeg"),
                        "size":            matched_att.get("size", 0),
                        "url":             matched_att.get("url", ""),
                        "created_at":      matched_att.get("created_at", ""),
                        "is_image":        True,
                        "inline":          True,
                        "source":          "inline_cid",
                        "conversation_id": conversation_id,
                        "is_customer":     True,
                    })
                else:
                    # cid present but no matching attachment record 
                    # Freshdesk sometimes omits the attachment entry for
                    # inline images; log and store as unknown
                    logger.debug(
                        f"cid:{cid_value} found in HTML but no matching "
                        f"attachment record  may be stripped by Freshdesk"
                    )
                    results.append({
                        "id":              None,
                        "name":            f"inline_{cid_value[:20]}",
                        "content_type":    "image/jpeg",
                        "size":            0,
                        "url":             "",          # not downloadable
                        "created_at":      "",
                        "is_image":        True,
                        "inline":          True,
                        "source":          "inline_cid_unresolved",
                        "conversation_id": conversation_id,
                        "is_customer":     True,
                        "cid":             cid_value,
                    })

            #  Case B: https / http direct URL 
            elif src.lower().startswith("http://") or src.lower().startswith("https://"):
                # Skip Freshdesk UI assets  icons, sprites, static files
                src_lower = src.lower()
                is_ui_asset = any(seg in src_lower for seg in (
                    "/assets/", "/images/", "/static/", "/icons/",
                    "-icon", "-sm.", "-lg.", "-xs.", "sprite",
                    "favicon", "logo", "avatar", "thumbnail",
                ))
                # Only accept attachment CDN URLs and known image CDNs
                parsed_host = src_lower.split("/")[2] if "//" in src_lower else ""
                is_attachment = (
                    "attachment.freshdesk.com" in parsed_host
                    or parsed_host.endswith(".amazonaws.com")
                    or "freshdesk-production" in parsed_host
                )

                content_type = self._guess_content_type_from_url(src)
                if content_type in IMAGE_CONTENT_TYPES and is_attachment and not is_ui_asset:
                    name = src.split("/")[-1].split("?")[0] or "inline_image"
                    # Attachment CDN URLs with no extension  give a sensible name
                    if not name or name == "attachment":
                        name = f"image_{conversation_id or 0}.jpg"
                    results.append({
                        "id":              None,
                        "name":            name,
                        "content_type":    content_type,
                        "size":            0,
                        "url":             src,
                        "created_at":      "",
                        "is_image":        True,
                        "inline":          True,
                        "source":          "inline_url",
                        "conversation_id": conversation_id,
                        "is_customer":     True,
                    })

            #  Case C: data: URI (base64 embedded image) 
            elif src.lower().startswith("data:image/"):
                # data:image/png;base64,iVBOR...
                try:
                    meta, b64_data = src.split(",", 1)
                    # meta = "data:image/png;base64"
                    content_type = meta.split(":")[1].split(";")[0]
                    size_bytes   = len(base64.b64decode(b64_data))

                    results.append({
                        "id":              None,
                        "name":            f"embedded_{content_type.replace('/', '_')}.img",
                        "content_type":    content_type,
                        "size":            size_bytes,
                        "url":             src,         # the full data URI IS the image
                        "created_at":      "",
                        "is_image":        True,
                        "inline":          True,
                        "source":          "inline_base64",
                        "conversation_id": conversation_id,
                        "is_customer":     True,
                        "data_uri":        src,         # convenience alias
                    })
                except Exception as e:
                    logger.debug(f"Could not parse data URI img tag: {e}")

        return results

    @staticmethod
    def _guess_content_type_from_url(url: str) -> str:
        """
        Infer image MIME type from URL file extension.
        Returns 'image/jpeg' as default fallback.
        """
        ext_map = {
            ".jpg":  "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png":  "image/png",
            ".gif":  "image/gif",
            ".webp": "image/webp",
            ".bmp":  "image/bmp",
            ".tiff": "image/tiff",
            ".svg":  "image/svg+xml",
        }
        lower = url.lower().split("?")[0]   # strip query string
        for ext, mime in ext_map.items():
            if lower.endswith(ext):
                return mime
        # Freshdesk CDN URLs often have no extension  default to jpeg
        return "image/jpeg"

    @staticmethod
    def _is_image(attachment: dict) -> bool:
        """
        Return True if the attachment is a displayable image.
        Checks content_type first; falls back to file extension.
        """
        content_type = (attachment.get("content_type") or "").lower().strip()
        if content_type in IMAGE_CONTENT_TYPES:
            return True

        name = (attachment.get("name") or "").lower()
        return any(
            name.endswith(ext)
            for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".svg")
        )

    # 
    # IMAGE DOWNLOAD HELPERS
    # 

    def download_image(self, url: str) -> Optional[bytes]:
        """
        Download an image from Freshdesk using the authenticated session.
        Returns raw bytes or None on failure.

        Handles:
        - Freshdesk CDN URLs  (require Basic Auth header)
        - data: URIs          (decoded locally  no HTTP request needed)
        - External https URLs (downloaded without auth header)
        """
        if not url:
            return None

        # data: URI  decode locally, no network request
        if url.startswith("data:"):
            try:
                _, b64 = url.split(",", 1)
                return base64.b64decode(b64)
            except Exception as e:
                logger.error(f"Failed to decode data URI: {e}")
                return None

        try:
            # attachment.freshdesk.com uses JWT tokens in the URL  no auth header needed
            # Sending Basic Auth to that domain can cause 401s
            url_lower = url.lower()
            is_jwt_cdn = (
                "attachment.freshdesk.com" in url_lower
                or "freshdesk-production" in url_lower
            )
            req_headers = {} if is_jwt_cdn else self.headers

            response = self.session.get(
                url,
                headers=req_headers,
                timeout=30,
                stream=True,
            )

            if response.status_code == 401:
                logger.error(f"Auth failed downloading image: {url}")
                return None
            if response.status_code == 404:
                logger.warning(f"Image not found: {url}")
                return None

            response.raise_for_status()
            return response.content

        except requests.exceptions.Timeout:
            logger.warning(f"Timeout downloading image: {url}")
            return None
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to download image [{url}]: {e}")
            return None

    def download_image_as_base64(self, url: str) -> Optional[str]:
        """
        Download an image and return it as a base64-encoded string.
        For data: URIs the base64 part is extracted directly.
        """
        if url.startswith("data:"):
            try:
                _, b64 = url.split(",", 1)
                return b64
            except Exception:
                return None

        raw = self.download_image(url)
        if raw is None:
            return None
        return base64.b64encode(raw).decode("utf-8")

    def get_image_data_uri(self, attachment: dict) -> Optional[str]:
        """
        Return a browser-ready data URI for an attachment.
        Format: "data:{content_type};base64,{base64_data}"

        For inline_base64 images the data_uri is already stored on the dict.
        """
        # Already a data URI  return directly
        if attachment.get("data_uri"):
            return attachment["data_uri"]

        url          = attachment.get("url", "")
        content_type = attachment.get("content_type", "image/jpeg")

        b64 = self.download_image_as_base64(url)
        if b64 is None:
            return None

        return f"data:{content_type};base64,{b64}"

    # 
    # PARSERS
    # 

    def _parse_ticket(self, raw: dict) -> dict:
        requester = raw.get("requester", {}) or {}

        status_labels = {
            2: "open",
            3: "pending",
            4: "resolved",
            5: "closed",
            6: "waiting_on_customer",
            7: "waiting_on_third_party",
        }

        priority_labels = {
            1: "low",
            2: "medium",
            3: "high",
            4: "urgent",
        }

        created_at = raw.get("created_at", "")
        updated_at = raw.get("updated_at", "")

        desc_html = raw.get("description", "")
        desc_text = self._strip_html(desc_html)

        rid   = raw.get("requester_id")
        name  = requester.get("name")
        email = safe_str(requester.get("email"))

        #  Smart Fallback Strategy 
        # Safety Layer: Use safe_lower to handle None/empty cases
        display_name = safe_str(name)
        if not display_name or safe_lower(display_name) in ["", "unknown", "none"]:
            if email:
                # Fallback 1: Use email prefix (e.g. "sarah.j")
                display_name = safe_split(email, "@", 0).capitalize()
            else:
                # Fallback 2: Use ID-based label
                display_name = f"Customer #{rid}" if rid else "Unknown Customer"
        
        name = display_name

        parsed = {
            "id":               raw.get("id"),
            "display_id":       f"#{raw.get('id', '')}",
            "subject":          raw.get("subject", "(No Subject)"),
            "description":      desc_text,
            "description_html": desc_html,
            "requester_id":     raw.get("requester_id"),
            "requester_name":   name,
            "requester_email":  email,
            "requester_phone":  requester.get("phone", ""),
            "status":           status_labels.get(raw.get("status"), "unknown"),
            "status_code":      raw.get("status"),
            "priority":         priority_labels.get(raw.get("priority"), "unknown"),
            "priority_code":    raw.get("priority"),
            "agent_id":         raw.get("responder_id"),
            "group_id":         raw.get("group_id"),
            "type":             raw.get("type", ""),
            "tags":             raw.get("tags", []),
            "source":           self._parse_source(raw.get("source")),
            "custom_fields":    raw.get("custom_fields", {}),
            "created_at":       created_at,
            "updated_at":       updated_at,
            "created_at_ts":    self._parse_timestamp(created_at),
            "updated_at_ts":    self._parse_timestamp(updated_at),
            "due_by":           raw.get("due_by", ""),
            "fr_due_by":        raw.get("fr_due_by", ""),
            "is_escalated":     raw.get("is_escalated", False),
            "spam":             raw.get("spam", False),
            "attachments":      self._parse_attachments(raw.get("attachments", [])),
            "links":            self._extract_meaningful_links(desc_html, desc_text),
        }
        parsed["links_text"] = self._links_to_text(parsed["links"])
        return parsed

    def _parse_conversation(self, raw: dict) -> dict:
        is_incoming = raw.get("incoming", False)
        is_private  = raw.get("private", False)

        author_name  = raw.get("author_name")
        author_email = safe_str(raw.get("from_email") or raw.get("support_email"))

        if raw.get("support_email"):
            author_name = author_name or "Support Agent"
        
        #  Smart Fallback Strategy for Conversations 
        # Safety Layer
        display_author = safe_str(author_name)
        if not display_author or safe_lower(display_author) in ["", "unknown", "none"]:
            if author_email:
                display_author = safe_split(author_email, "@", 0).capitalize()
            else:
                display_author = f"User #{raw.get('user_id')}" if raw.get("user_id") else "Unknown User"
        
        author_name = display_author

        body_html = raw.get("body", "")
        body_text = safe_str(raw.get("body_text") or self._strip_html(body_html))

        created_at = raw.get("created_at", "")

        # Only extract links from customer messages  agent replies are noise
        links = (
            self._extract_meaningful_links(body_html, body_text)
            if is_incoming else []
        )

        parsed = {
            "id":                raw.get("id"),
            "ticket_id":         raw.get("ticket_id"),
            "body_text":         body_text,
            "body_html":         body_html,
            "author_id":         raw.get("user_id"),
            "author_name":       author_name,
            "author_email":      author_email,
            "is_agent_reply":    not is_incoming,
            "is_customer_reply": is_incoming,
            "is_private_note":   is_private,
            "incoming":          is_incoming,
            "to_emails":         raw.get("to_emails",  []),
            "cc_emails":         raw.get("cc_emails",  []),
            "bcc_emails":        raw.get("bcc_emails", []),
            "created_at":        created_at,
            "created_at_ts":     self._parse_timestamp(created_at),
            "attachments":       self._parse_attachments(raw.get("attachments", [])),
            "links":             links,
        }
        parsed["links_text"] = self._links_to_text(links)
        return parsed

    # 
    # LINK EXTRACTION
    # 

    # Domains whose links are always noise (email clients, tracking pixels, etc.)
    _JUNK_DOMAINS = {
        "mail.onelink.me", "onelink.me",
        "yahoo.com", "mail.yahoo.com",
        "apple.com", "icloud.com",
        "google.com", "gmail.com",
        "microsoft.com", "outlook.com",
        "thedressoutlet.freshdesk.com",
        "freshdesk.com",
        "fonts.googleapis.com", "cdn.jsdelivr.net",
        "list-manage.com", "mailchimp.com", "mc.sendgrid.net",
        "click.em.thedressoutlet.com",
        "mandrillapp.com", "sendgrid.net",
        "constantcontact.com", "campaign-archive.com",
    }

    _JUNK_PATH_FRAGMENTS = (
        "unsubscribe", "optout", "opt-out",
        "open.php", "click.php", "track/open",
        "pixel.gif", "beacon.gif", "/pixel",
        "email/unsubscribe", "preferences/unsubscribe",
    )

    # Ordered category rules  first match wins
    _LINK_CATEGORIES = [
        ("product",      ["thedressoutlet.com/products/", "thedressoutlet.com/collections/"]),
        ("order",        ["thedressoutlet.com/orders/", "thedressoutlet.com/account/orders"]),
        ("checkout",     ["thedressoutlet.com/checkout", "thedressoutlet.com/cart"]),
        ("payment",      ["stripe.com", "paypal.com", "afterpay.com",
                          "klarna.com", "sezzle.com", "affirm.com", "pay."]),
        ("tracking",     ["ups.com/track", "fedex.com/track", "usps.com/track",
                          "dhl.com/track", "17track.net", "parcelsapp.com",
                          "aftership.com", "shop.app/track", "pirateship.com"]),
        ("return_portal",["returnly.com", "happyreturns.com",
                          "thedressoutlet.com/returns", "loop.returns"]),
        ("tdo_other",    ["thedressoutlet.com"]),   # any other TDO link
    ]

    @classmethod
    def _categorise_url(cls, url: str) -> str:
        """Return a category label for a URL, or 'other'."""
        url_lower = url.lower()
        for category, patterns in cls._LINK_CATEGORIES:
            if any(p in url_lower for p in patterns):
                return category
        return "other"

    @classmethod
    def _is_junk_url(cls, url: str) -> bool:
        """Return True if the URL is noise (email clients, tracking pixels, etc.)."""
        try:
            from urllib.parse import urlparse, unquote
            parsed = urlparse(url)
            host   = parsed.netloc.lower().lstrip("www.")
            path   = parsed.path.lower()
            query  = parsed.query.lower()
        except Exception:
            return True

        # Junk domain check
        if host in cls._JUNK_DOMAINS:
            return True
        # Subdomain of junk domain
        for junk in cls._JUNK_DOMAINS:
            if host.endswith("." + junk):
                return True

        # Junk path / query fragment check
        full = (path + "?" + query).lower()
        if any(frag in full for frag in cls._JUNK_PATH_FRAGMENTS):
            return True

        return False

    @classmethod
    def _extract_meaningful_links(
        cls,
        html: str,
        body_text: str = "",
    ) -> list[dict]:
        """
        Extract and classify meaningful URLs from HTML + plain text.

        Returns list of dicts:
            { "url": str, "category": str, "label": str }

        Categories:
            product, order, checkout, payment, tracking,
            return_portal, tdo_other, other
        """
        from urllib.parse import urlparse, unquote

        found_urls: list[str] = []
        seen: set[str]        = set()

        # 1. href attributes in HTML
        if html:
            for raw in re.findall(r'href=["\']([^"\']{8,})["\']', html, re.IGNORECASE):
                url = raw.replace("&amp;", "&").strip()
                if url.startswith("http") and url not in seen:
                    seen.add(url)
                    found_urls.append(url)

        # 2. Bare https:// URLs in plain text (not already captured)
        if body_text:
            for url in re.findall(r'https?://[^\s<>"\']{8,}', body_text):
                clean = url.rstrip(".,;)")
                if clean not in seen:
                    seen.add(clean)
                    found_urls.append(clean)

        # 3. Filter noise and classify
        results: list[dict] = []
        for url in found_urls:
            if cls._is_junk_url(url):
                continue
            category = cls._categorise_url(url)

            # Label map for UI display
            label_map = {
                "product":       "Product link",
                "order":         "Order link",
                "checkout":      "Checkout / Cart",
                "payment":       "Payment link",
                "tracking":      "Tracking link",
                "return_portal": "Return portal",
                "tdo_other":     "The Dress Outlet",
                "other":         "Link",
            }
            results.append({
                "url":      url,
                "category": category,
                "label":    label_map.get(category, "Link"),
            })

        return results

    @staticmethod
    def _links_to_text(links: list[dict]) -> str:
        """
        Format extracted links as a plain-text block for Claude's context.
        Returns empty string if no links.
        """
        if not links:
            return ""
        lines = ["[Links shared in this message]"]
        for lnk in links:
            lines.append(f"  - {lnk['label']}: {lnk['url']}")
        return "\n".join(lines)

    # 
    # HELPER UTILITIES
    # 

    def _parse_timestamp(self, ts_string: str) -> float:
        if not ts_string:
            return 0.0
        try:
            ts_clean = ts_string.replace("Z", "+00:00")
            dt = datetime.fromisoformat(ts_clean)
            return dt.timestamp()
        except (ValueError, AttributeError):
            logger.debug(f"Could not parse timestamp: {ts_string}")
            return 0.0

    def _parse_attachments(self, raw_attachments: list) -> list[dict]:
        """
        Parse attachment metadata.
        Preserves content_id and inline fields Freshdesk returns 
        these are needed to resolve cid: inline image references.
        """
        attachments = []
        for att in raw_attachments or []:
            parsed = {
                "id":           att.get("id"),
                "name":         att.get("name", "attachment"),
                "size":         att.get("size", 0),
                "content_type": att.get("content_type", ""),
                "url":          att.get("attachment_url", ""),
                "created_at":   att.get("created_at", ""),
                # Inline image fields
                "content_id":   att.get("content_id", ""),   # e.g. "<abc123@mail>"
                "inline":       att.get("inline", False),
            }
            parsed["is_image"] = self._is_image(parsed)
            attachments.append(parsed)
        return attachments

    def _parse_source(self, source_code: Optional[int]) -> str:
        source_map = {
            1:  "email",
            2:  "portal",
            3:  "phone",
            7:  "chat",
            9:  "feedback_widget",
            10: "outbound_email",
        }
        return source_map.get(source_code, "unknown")

    def _strip_html(self, html: str) -> str:
        if not html:
            return ""

        html = re.sub(r"<br\s*/?>",  "\n",   html, flags=re.IGNORECASE)
        html = re.sub(r"</p>",       "\n\n", html, flags=re.IGNORECASE)
        html = re.sub(r"</div>",     "\n",   html, flags=re.IGNORECASE)
        html = re.sub(r"</li>",      "\n",   html, flags=re.IGNORECASE)
        html = re.sub(r"<[^>]+>",   "",     html)

        html = html.replace("&amp;",  "&")
        html = html.replace("&lt;",   "<")
        html = html.replace("&gt;",   ">")
        html = html.replace("&nbsp;", " ")
        html = html.replace("&quot;", '"')
        html = html.replace("&#39;",  "'")

        html = re.sub(r"\n{3,}", "\n\n", html)
        return html.strip()

    # 
    # SEND REPLY
    # 

    def send_reply(
        self,
        ticket_id: int,
        body: str,
        cc_emails: list[str] = None,
        attachments: list    = None,
    ) -> dict:
        payload = {"body": body.replace("\n", "<br>")}

        if cc_emails:
            payload["cc_emails"] = cc_emails

        result = self._make_request(
            "POST",
            f"/tickets/{ticket_id}/reply",
            payload=payload,
        )

        if result and result.get("id"):
            logger.info(
                f"Reply sent to ticket #{ticket_id}, "
                f"conversation ID: {result['id']}"
            )
            return {"success": True, "conversation_id": result["id"], "error": None}

        logger.error(f"Failed to send reply to ticket #{ticket_id}")
        return {"success": False, "conversation_id": None,
                "error": "Failed to send reply via Freshdesk API"}

    # 
    # CONVENIENCE: FULL THREAD SUMMARY
    # 

    def get_full_ticket_thread(self, ticket_id: int) -> Optional[dict]:
        ticket = self.get_ticket_by_id(ticket_id, include_conversations=True)
        if not ticket:
            return None

        lines = []
        lines.append("=" * 60)
        lines.append(f"TICKET #{ticket['id']}: {ticket['subject']}")
        lines.append("=" * 60)
        lines.append(f"From:     {ticket['requester_name']} <{ticket['requester_email']}>")
        lines.append(f"Status:   {ticket['status'].upper()}")
        lines.append(f"Priority: {ticket['priority'].upper()}")
        lines.append(f"Created:  {ticket['created_at']}")
        lines.append("-" * 60)
        lines.append("ORIGINAL MESSAGE:")
        lines.append(ticket["description"] or "(No description)")

        ticket_images = [a for a in (ticket.get("attachments") or []) if a.get("is_image")]
        if ticket_images:
            lines.append(
                f"\n[{len(ticket_images)} image attachment(s): "
                + ", ".join(a["name"] for a in ticket_images) + "]"
            )

        lines.append("")

        if ticket["conversations"]:
            lines.append(f"THREAD ({ticket['conversation_count']} replies):")
            lines.append("-" * 60)

            for i, convo in enumerate(ticket["conversations"], 1):
                direction = " CUSTOMER" if convo["is_customer_reply"] else " AGENT"
                note_tag  = " [PRIVATE NOTE]" if convo["is_private_note"] else ""
                lines.append(
                    f"\n[{i}] {direction}{note_tag} "
                    f"| {convo['author_email']} | {convo['created_at']}"
                )
                lines.append(convo["body_text"] or "(empty)")

                convo_images = [a for a in (convo.get("attachments") or []) if a.get("is_image")]
                if convo_images:
                    lines.append(
                        "  [Images: " + ", ".join(a["name"] for a in convo_images) + "]"
                    )

        customer_images = ticket.get("customer_images") or []
        if customer_images:
            lines.append("\n" + "-" * 60)
            lines.append(f"CUSTOMER IMAGES ({len(customer_images)} total):")
            for img in customer_images:
                size_kb = round(img.get("size", 0) / 1024, 1)
                src_label = img.get("source", "")
                lines.append(
                    f"   {img['name']} "
                    f"({img['content_type']}, {size_kb} KB) "
                    f"[{src_label}]  {img.get('url', 'embedded')}"
                )

        lines.append("\n" + "=" * 60)
        ticket["thread_summary"] = "\n".join(lines)
        return ticket

    # 
    # AGENT RUNNER HELPERS (used by agent_runner.py)
    # 

    def add_private_note(self, ticket_id: int, note: str) -> bool:
        """
        Add a private (internal) note to a ticket.
        Used by agent_runner to log what the AI decided and why.
        Agents can see this note in Freshdesk but the customer cannot.
        """
        result = self._make_request(
            "POST",
            f"/tickets/{ticket_id}/notes",
            payload={"body": note, "private": True},
        )
        if result and result.get("id"):
            logger.info(f"Private note added to ticket #{ticket_id}")
            return True
        logger.warning(f"Failed to add private note to ticket #{ticket_id}")
        return False

    def update_ticket_tags(self, ticket_id: int, add_tags: list[str]) -> bool:
        """
        Add tags to a ticket without removing existing ones.
        Used by agent_runner to mark tickets as:
          'ai-auto-sent', 'ai-human-review', 'ai-escalated', 'ai-auto-closed'
        """
        # Fetch existing tags first
        raw = self._make_request("GET", f"/tickets/{ticket_id}")
        if not raw:
            return False

        existing = raw.get("tags", []) or []
        merged   = list(set(existing + add_tags))

        result = self._make_request(
            "PUT",
            f"/tickets/{ticket_id}",
            payload={"tags": merged},
        )
        if result:
            logger.info(f"Tags updated for ticket #{ticket_id}: {merged}")
            return True
        logger.warning(f"Failed to update tags for ticket #{ticket_id}")
        return False

    def close_ticket(self, ticket_id: int) -> bool:
        """
        Mark a ticket as closed (status=5).
        Used by agent_runner for auto-close of system emails.
        """
        result = self._make_request(
            "PUT",
            f"/tickets/{ticket_id}",
            payload={"status": 5},
        )
        if result:
            logger.info(f"Ticket #{ticket_id} closed")
            return True
        logger.warning(f"Failed to close ticket #{ticket_id}")
        return False