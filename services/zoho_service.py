# services/zoho_service.py
"""
Zoho Mail Service - Handles Zoho Mail API operations
Uses OAuth2 with refresh token flow
"""

import requests
import logging
from datetime import datetime
from typing import Optional

from config import Config

logger = logging.getLogger(__name__)


class ZohoMailService:
    """
    Handles Zoho Mail API operations.
    
    Setup:
    1. Go to Zoho API Console  Create Server-based app
    2. Get client_id, client_secret
    3. Generate refresh_token via OAuth flow
    4. Set ZOHO_ACCOUNT_ID from Zoho Mail settings
    """

    def __init__(self):
        self._access_token = None
        self._token_expiry = None
        
        # Regional Support
        self.region = Config.ZOHO_REGION or "com"
        self.auth_url = f"https://accounts.zoho.{self.region}/oauth/v2/token"
        self.api_base = f"https://mail.zoho.{self.region}/api"

        self.is_configured = all([
            Config.ZOHO_CLIENT_ID,
            Config.ZOHO_CLIENT_SECRET,
            Config.ZOHO_REFRESH_TOKEN,
            Config.ZOHO_ACCOUNT_ID
        ])
        if not self.is_configured:
            logger.warning("Zoho Mail credentials missing  Zoho integration will be inactive until .env is updated.")
        else:
            self.account_email = self._get_account_email_addr()
            logger.info(f"Zoho Mail service initialized for {self.account_email}")

    def _get_account_email_addr(self) -> str:
        """Fetch the account email address from Zoho API"""
        try:
            url = f"{self.api_base}/accounts/{Config.ZOHO_ACCOUNT_ID}"
            response = requests.get(url, headers=self._headers())
            data = response.json()
            
            # The API returns an array of email addresses. We want the primary one.
            emails = data.get("data", {}).get("emailAddress", [])
            for email in emails:
                if email.get("isPrimary"):
                    return email.get("mailId", "")
            
            # Fallback to the first email if no primary found
            if emails:
                return emails[0].get("mailId", "")
                
            return data.get("data", {}).get("accountName", "")
        except Exception as e:
            logger.error(f"Failed to fetch Zoho account email: {e}")
            return ""

    # 
    # AUTHENTICATION
    # 

    def _get_access_token(self) -> str:
        """
        Get valid access token using refresh token.
        Zoho access tokens expire every 1 hour.
        """
        # Return cached token if still valid
        if self._access_token and self._token_expiry:
            if datetime.utcnow().timestamp() < self._token_expiry:
                return self._access_token

        # Refresh the token
        params = {
            "refresh_token": Config.ZOHO_REFRESH_TOKEN,
            "client_id": Config.ZOHO_CLIENT_ID,
            "client_secret": Config.ZOHO_CLIENT_SECRET,
            "grant_type": "refresh_token",
        }

        response = requests.post(self.auth_url, params=params)
        data = response.json()

        if "access_token" not in data:
            logger.error(f"Zoho token refresh failed: {data}")
            raise Exception(f"Zoho auth failed: {data.get('error', 'Unknown')}")

        self._access_token = data["access_token"]
        # Access token valid for 3600 seconds, cache for 3500
        self._token_expiry = datetime.utcnow().timestamp() + 3500

        logger.info("Zoho access token refreshed")
        return self._access_token

    def _headers(self) -> dict:
        return {
            "Authorization": f"Zoho-oauthtoken {self._get_access_token()}",
            "Content-Type": "application/json",
        }

    # 
    # READ EMAILS
    # 

    def get_unread_emails(self, max_results: int = 10) -> list[dict]:
        """
        Fetch unread emails from Zoho Mail inbox.
        
        Returns list of parsed email dicts.
        """
        try:
            url = f"{self.api_base}/accounts/{Config.ZOHO_ACCOUNT_ID}/messages/view"
            params = {
                "limit": max_results,
                "start": 0,
                "folderId": "INBOX",
                "status": "unread",
            }

            response = requests.get(url, headers=self._headers(), params=params)
            data = response.json()

            if "data" not in data:
                logger.warning(f"Zoho: No data in response: {data}")
                return []

            emails = []
            for msg in data["data"]:
                parsed = self._parse_email(msg)
                if parsed:
                    emails.append(parsed)

            logger.info(f"Zoho: Fetched {len(emails)} unread emails")
            return emails

        except Exception as e:
            logger.error(f"Zoho fetch error: {e}")
            return []

    def _parse_email(self, msg: dict) -> Optional[dict]:
        """Parse Zoho message into standard email dict"""
        try:
            # Fetch full message content
            msg_id = msg.get("messageId", "")
            content = self._get_message_content(msg_id)

            return {
                "id": msg_id,
                "thread_id": msg.get("threadId", msg_id),
                "subject": msg.get("subject", "(No Subject)"),
                "sender": msg.get("fromAddress", "Unknown"),
                "sender_email": msg.get("fromAddress", ""),
                "body": content,
                "snippet": msg.get("summary", ""),
                "date": msg.get("receivedTime", ""),
                "labels": [],
                "received_at": datetime.utcnow().isoformat(),
                "source": "zoho",
            }
        except Exception as e:
            logger.error(f"Zoho parse error: {e}")
            return None

    def _get_message_content(self, msg_id: str) -> str:
        """Fetch full email content by message ID"""
        try:
            url = f"{self.api_base}/accounts/{Config.ZOHO_ACCOUNT_ID}/messages/{msg_id}/content"
            response = requests.get(url, headers=self._headers())
            data = response.json()
            return data.get("data", {}).get("content", "")
        except Exception as e:
            logger.error(f"Zoho content fetch error: {e}")
            return ""

    # 
    # SEND EMAIL
    # 

    def send_reply(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: str = None,
        attachments: list = None
    ) -> dict:
        """
        Send reply via Zoho Mail API.
        
        Returns:
            {'success': bool, 'message_id': str, 'error': str}
        """
        try:
            url = f"{self.api_base}/accounts/{Config.ZOHO_ACCOUNT_ID}/messages"

            payload = {
                "fromAddress": "",  # Will use account default
                "toAddress": to,
                "subject": subject if subject.startswith("Re:") else f"Re: {subject}",
                "content": body,
                "mailFormat": "plaintext",
            }

            if thread_id:
                payload["threadId"] = thread_id

            response = requests.post(
                url,
                headers=self._headers(),
                json=payload
            )
            data = response.json()

            if response.status_code == 200 and data.get("status", {}).get("code") == 200:
                msg_id = data.get("data", {}).get("messageId", "")
                logger.info(f"Zoho email sent: {msg_id}")
                return {"success": True, "message_id": msg_id, "error": None}
            else:
                error = data.get("data", {}).get("errorMessage", "Unknown error")
                logger.error(f"Zoho send failed: {error}")
                return {"success": False, "message_id": None, "error": error}

        except Exception as e:
            logger.error(f"Zoho send exception: {e}")
            return {"success": False, "message_id": None, "error": str(e)}

    def mark_as_read(self, msg_id: str):
        """Mark Zoho email as read"""
        try:
            url = f"{self.api_base}/accounts/{Config.ZOHO_ACCOUNT_ID}/updatemessage"
            payload = {
                "mode": "markAsRead",
                "messageId": [msg_id],
            }
            requests.put(url, headers=self._headers(), json=payload)
        except Exception as e:
            logger.error(f"Zoho mark read error: {e}")