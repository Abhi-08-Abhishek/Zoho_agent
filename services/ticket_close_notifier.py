"""
services/ticket_close_notifier.py

Handles Freshdesk webhook for ticket resolved/closed events.
When a ticket closes  notifies the customer on the channel they used.

SETUP REQUIRED (one-time):
  Freshdesk Admin  Settings  Integrations  Webhooks
   Add webhook for "Ticket Resolved" and "Ticket Closed" events
   URL: http://your-server:5000/webhook/ticket-closed
   Method: POST, Format: JSON

WHAT IT DOES:
  1. Receives Freshdesk webhook payload
  2. Reads ticket source (email / whatsapp / portal)
  3. If WhatsApp (source=7): sends WhatsApp message via Twilio
  4. If Email (source=1): sends closing email via Freshdesk API
  5. Logs all actions

TWILIO SETUP (for WhatsApp notify):
  - Get Twilio account: twilio.com
  - Enable WhatsApp Sandbox or Business number
  - Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM in .env

REPLY FORMAT:
  "Hi [Name]  Your support request (#[ID]) has been resolved by The Dress Outlet team.
  If you need further help, just reply to this message. "
"""

import logging
import os
import sys
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))

logger = logging.getLogger(__name__)

# Source codes
SOURCE_EMAIL   = 1
SOURCE_PORTAL  = 2
SOURCE_PHONE   = 3
SOURCE_WHATSAPP = 7  # Freshchat/WhatsApp

# Closing message template  friendly, brand-appropriate
CLOSE_MESSAGE_TEMPLATE = (
    "Hi {name} \n\n"
    "Your support request (*#{ticket_id}*) has been resolved by The Dress Outlet team.\n\n"
    "If you need further help, just reply to this message and we'll be happy to assist. \n\n"
    " The Dress Outlet Team"
)


class TicketCloseNotifier:
    """
    Sends closing notifications to customers when their Freshdesk ticket is resolved.
    Chooses channel based on how the customer originally contacted us.
    """

    def __init__(self):
        self.freshdesk_domain  = os.getenv("FRESHDESK_DOMAIN")
        self.freshdesk_api_key = os.getenv("FRESHDESK_API_KEY")
        self.twilio_sid        = os.getenv("TWILIO_ACCOUNT_SID", "")
        self.twilio_token      = os.getenv("TWILIO_AUTH_TOKEN", "")
        self.twilio_from       = os.getenv("TWILIO_WHATSAPP_FROM", "")  # e.g. whatsapp:+14155238886

    # 
    # MAIN ENTRY  called from Flask/FastAPI route
    # 

    def handle_ticket_closed(self, payload: dict) -> dict:
        """
        Process a Freshdesk webhook payload for ticket closed/resolved event.

        Freshdesk webhook payload structure:
        {
            "freshdesk_webhook": {
                "ticket_id": 12345,
                "ticket_status": "resolved",
                "requester_name": "Jane Doe",
                "requester_email": "jane@example.com",
                "requester_phone": "+1234567890",
                "ticket_source": 7,     <- source code
                "ticket_subject": "Where is my order?",
                ...
            }
        }

        Returns: { "ok": bool, "action": str, "message": str }
        """
        # Freshdesk wraps payload in "freshdesk_webhook" key
        data = payload.get("freshdesk_webhook", payload)

        ticket_id    = data.get("ticket_id") or data.get("id")
        status       = data.get("ticket_status", "").lower()
        source_code  = int(data.get("ticket_source", 0) or 0)
        name         = data.get("requester_name", "there")
        email        = data.get("requester_email", "")
        phone        = data.get("requester_phone", "") or data.get("contact_phone", "")

        if not ticket_id:
            return {"ok": False, "action": "skip", "message": "No ticket_id in payload"}

        if status not in ("resolved", "closed"):
            return {"ok": True, "action": "skip", "message": f"Ignoring status: {status}"}

        logger.info(f"Ticket #{ticket_id} closed (source={source_code}, email={email}, phone={phone})")

        message_text = CLOSE_MESSAGE_TEMPLATE.format(
            name=name.split()[0] if name else "there",
            ticket_id=ticket_id,
        )

        # Route based on original channel
        if source_code == SOURCE_WHATSAPP and phone:
            return self._send_whatsapp(phone, message_text, ticket_id)

        elif source_code in (SOURCE_EMAIL, SOURCE_PORTAL) and email:
            return self._send_email_via_freshdesk(ticket_id, message_text, email)

        elif source_code == SOURCE_PHONE and phone:
            # Phone calls  just log, no auto-reply
            logger.info(f"Ticket #{ticket_id} was phone  no auto-reply sent")
            return {"ok": True, "action": "skip", "message": "Phone tickets  no auto-reply"}

        else:
            logger.warning(f"Ticket #{ticket_id}: no contact info to notify (source={source_code})")
            return {"ok": False, "action": "skip", "message": "No contact info available"}

    # 
    # WHATSAPP via Twilio
    # 

    def _send_whatsapp(self, phone: str, message: str, ticket_id) -> dict:
        """Send WhatsApp message via Twilio."""
        if not self.twilio_sid or not self.twilio_token or not self.twilio_from:
            logger.warning(f"Twilio not configured  skipping WhatsApp notify for ticket #{ticket_id}")
            return {
                "ok": False,
                "action": "whatsapp_skipped",
                "message": "Twilio not configured. Add TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WHATSAPP_FROM to .env",
            }

        # Normalize phone  Twilio needs whatsapp:+1234567890 format
        clean_phone = phone.strip().replace(" ", "").replace("-", "")
        if not clean_phone.startswith("+"):
            clean_phone = "+" + clean_phone
        to_number = f"whatsapp:{clean_phone}"

        try:
            url = f"https://api.twilio.com/2010-04-01/Accounts/{self.twilio_sid}/Messages.json"
            resp = requests.post(
                url,
                auth=(self.twilio_sid, self.twilio_token),
                data={
                    "From": self.twilio_from,
                    "To": to_number,
                    "Body": message,
                },
                timeout=15,
            )
            resp.raise_for_status()
            result = resp.json()
            logger.info(f"WhatsApp sent to {clean_phone} for ticket #{ticket_id}  SID: {result.get('sid')}")
            return {
                "ok": True,
                "action": "whatsapp_sent",
                "message": f"WhatsApp sent to {clean_phone}",
                "twilio_sid": result.get("sid"),
            }
        except requests.HTTPError as e:
            logger.error(f"Twilio error for ticket #{ticket_id}: {e.response.text}")
            return {"ok": False, "action": "whatsapp_failed", "message": str(e)}
        except Exception as e:
            logger.error(f"WhatsApp send error for ticket #{ticket_id}: {e}")
            return {"ok": False, "action": "whatsapp_failed", "message": str(e)}

    # 
    # EMAIL via Freshdesk reply API
    # 

    def _send_email_via_freshdesk(self, ticket_id, message: str, email: str) -> dict:
        """Send closing reply via Freshdesk ticket reply API."""
        import base64

        credentials = base64.b64encode(f"{self.freshdesk_api_key}:X".encode()).decode()
        url = f"https://{self.freshdesk_domain}/api/v2/tickets/{ticket_id}/reply"
        headers = {
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/json",
        }
        payload = {"body": message.replace("\n", "<br>")}

        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=15)
            resp.raise_for_status()
            logger.info(f"Email reply sent for ticket #{ticket_id} to {email}")
            return {"ok": True, "action": "email_sent", "message": f"Email reply sent to {email}"}
        except Exception as e:
            logger.error(f"Freshdesk email reply failed for ticket #{ticket_id}: {e}")
            return {"ok": False, "action": "email_failed", "message": str(e)}
