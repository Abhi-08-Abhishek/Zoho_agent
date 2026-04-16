# services/gmail_service.py
"""
Gmail Service - Handles all Gmail API operations
Uses OAuth2 with credentials.json + token.json
"""

import os
import json
import base64
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
from datetime import datetime
from typing import Optional

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from config import Config

logger = logging.getLogger(__name__)


class GmailService:
    """
    Handles Gmail API authentication and all email operations.
    
    Flow:
    1. Check for token.json (existing auth)
    2. If missing/expired, run OAuth flow using credentials.json
    3. Save new token.json for future use
    """

    def __init__(self):
        self.service = None
        self.credentials = None
        self._authenticate()

    # 
    # AUTHENTICATION
    # 

    def _authenticate(self):
        """
        Authenticate with Gmail API.
        - Loads existing token.json if available
        - Refreshes token if expired
        - Runs full OAuth flow if no token exists
        """
        creds = None

        # Load existing token
        if os.path.exists(Config.GMAIL_TOKEN_FILE):
            creds = Credentials.from_authorized_user_file(
                Config.GMAIL_TOKEN_FILE,
                Config.GMAIL_SCOPES
            )
            logger.info("Loaded existing token.json")

        # Refresh or re-authenticate
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                logger.info("Refreshing expired token...")
                try:
                    creds.refresh(Request())
                except Exception as e:
                    logger.error(f"Token refresh failed: {e}")
                    raise
            else:
                # Check if credentials.json exists before attempting OAuth
                if not os.path.exists(Config.GMAIL_CREDENTIALS_FILE):
                    raise FileNotFoundError(
                        f"credentials.json not found at {Config.GMAIL_CREDENTIALS_FILE}. "
                        "Download it from Google Cloud Console and place it in the project root."
                    )
                logger.info("Running OAuth flow - browser will open...")
                flow = InstalledAppFlow.from_client_secrets_file(
                    Config.GMAIL_CREDENTIALS_FILE,
                    Config.GMAIL_SCOPES
                )
                creds = flow.run_local_server(port=0)

            # Save refreshed/new token
            with open(Config.GMAIL_TOKEN_FILE, "w") as token_file:
                token_file.write(creds.to_json())
                logger.info("Saved token.json")

        self.credentials = creds
        self.service = build("gmail", "v1", credentials=creds)
        self.account_email = self._get_account_email_addr()
        logger.info(f"Gmail service authenticated successfully as {self.account_email}")

    def _get_account_email_addr(self) -> str:
        """Fetch the email address of the authenticated user"""
        try:
            profile = self.service.users().getProfile(userId="me").execute()
            return profile.get("emailAddress", "")
        except Exception as e:
            logger.error(f"Failed to fetch Gmail account email: {e}")
            return ""

    # 
    # HISTORY TRACKING
    # 

    def _load_history(self) -> dict:
        """Load gmail_history.json to track processed emails"""
        default = {"processed_ids": [], "last_history_id": None, "last_checked": None}
        if os.path.exists(Config.GMAIL_HISTORY_FILE):
            with open(Config.GMAIL_HISTORY_FILE, "r") as f:
                data = json.load(f)
            # Migrate old format or ensure all keys exist
            default.update({k: v for k, v in data.items() if k in default})
            return default
        return default

    def _save_history(self, history: dict):
        """Save updated history to gmail_history.json"""
        history["last_checked"] = datetime.utcnow().isoformat()
        with open(Config.GMAIL_HISTORY_FILE, "w") as f:
            json.dump(history, f, indent=2)

    def _mark_processed(self, email_id: str):
        """Add email ID to processed list"""
        history = self._load_history()
        if email_id not in history["processed_ids"]:
            history["processed_ids"].append(email_id)
            self._save_history(history)

    def is_processed(self, email_id: str) -> bool:
        """Check if email was already processed"""
        history = self._load_history()
        return email_id in history["processed_ids"]

    # 
    # READ EMAILS
    # 

    def get_unread_emails(self, max_results: int = 10) -> list[dict]:
        """
        Fetch unread emails from inbox.
        
        Returns list of parsed email dicts:
        {
            id, thread_id, subject, sender, sender_email,
            body, date, snippet, labels
        }
        """
        try:
            results = self.service.users().messages().list(
                userId="me",
                q="is:unread in:inbox",
                maxResults=max_results
            ).execute()

            messages = results.get("messages", [])
            emails = []

            for msg_ref in messages:
                email_data = self._parse_email(msg_ref["id"])
                if email_data:
                    emails.append(email_data)

            # Sort newest first (matches Gmail inbox order)
            emails.sort(key=lambda e: e.get("internal_ts", 0), reverse=True)
            logger.info(f"Fetched {len(emails)} unread emails")
            return emails

        except HttpError as e:
            logger.error(f"Gmail API error fetching emails: {e}")
            return []

    def _parse_email(self, msg_id: str) -> Optional[dict]:
        """
        Parse a Gmail message into a clean dict.
        Handles both plain text and HTML emails.
        """
        try:
            message = self.service.users().messages().get(
                userId="me",
                id=msg_id,
                format="full"
            ).execute()

            headers = message["payload"].get("headers", [])
            header_map = {h["name"].lower(): h["value"] for h in headers}

            # Extract sender details
            sender_raw = header_map.get("from", "Unknown")
            sender_name, sender_email = self._parse_sender(sender_raw)

            # Extract body
            body = self._extract_body(message["payload"])

            # Use Gmail's internalDate (ms epoch) for accurate received time
            internal_ts = int(message.get("internalDate", 0)) / 1000
            received_at = datetime.utcfromtimestamp(internal_ts).isoformat() if internal_ts else datetime.utcnow().isoformat()

            return {
                "id": msg_id,
                "thread_id": message.get("threadId"),
                "subject": header_map.get("subject", "(No Subject)"),
                "sender": sender_name,
                "sender_email": sender_email,
                "body": body,
                "snippet": message.get("snippet", ""),
                "date": header_map.get("date", ""),
                "labels": message.get("labelIds", []),
                "received_at": received_at,
                "internal_ts": internal_ts,   # for sorting
                "source": "gmail",
            }

        except HttpError as e:
            logger.error(f"Error parsing email {msg_id}: {e}")
            return None

    def _parse_sender(self, sender_raw: str) -> tuple[str, str]:
        """Parse 'Name <email@domain.com>' format"""
        if "<" in sender_raw and ">" in sender_raw:
            name = sender_raw.split("<")[0].strip().strip('"')
            email = sender_raw.split("<")[1].replace(">", "").strip()
        else:
            name = sender_raw
            email = sender_raw
        return name, email

    def _extract_body(self, payload: dict) -> str:
        """
        Recursively extract email body.
        Prefers plain text, falls back to HTML.
        """
        body = ""

        if "parts" in payload:
            for part in payload["parts"]:
                if part["mimeType"] == "text/plain":
                    data = part.get("body", {}).get("data", "")
                    if data:
                        body = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
                        break
                elif part["mimeType"] == "text/html" and not body:
                    data = part.get("body", {}).get("data", "")
                    if data:
                        body = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
                elif part["mimeType"].startswith("multipart/"):
                    body = self._extract_body(part)
                    if body:
                        break
        else:
            data = payload.get("body", {}).get("data", "")
            if data:
                body = base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")

        return body.strip()

    # 
    # SEND EMAIL
    # 

    def send_reply(
        self,
        to: str,
        subject: str,
        body: str,
        thread_id: str,
        attachments: list = None
    ) -> dict:
        """
        Send a reply email.
        
        Args:
            to: Recipient email
            subject: Email subject (add Re: if not present)
            body: Email body text
            thread_id: Gmail thread ID to reply in
            attachments: List of file paths to attach
            
        Returns:
            {'success': bool, 'message_id': str, 'error': str}
        """
        try:
            if attachments:
                message = self._build_multipart_message(to, subject, body, attachments)
            else:
                message = MIMEMultipart()
                message["to"] = to
                message["subject"] = subject if subject.startswith("Re:") else f"Re: {subject}"
                message.attach(MIMEText(body, "plain"))

            # Encode message
            raw = base64.urlsafe_b64encode(message.as_bytes()).decode()

            # Send with thread ID to keep in conversation
            send_body = {"raw": raw}
            if thread_id:
                send_body["threadId"] = thread_id

            result = self.service.users().messages().send(
                userId="me",
                body=send_body
            ).execute()

            logger.info(f"Email sent successfully. Message ID: {result['id']}")
            return {
                "success": True,
                "message_id": result["id"],
                "error": None
            }

        except HttpError as e:
            logger.error(f"Failed to send email: {e}")
            return {
                "success": False,
                "message_id": None,
                "error": str(e)
            }

    def _build_multipart_message(
        self,
        to: str,
        subject: str,
        body: str,
        attachments: list
    ) -> MIMEMultipart:
        """Build email with file attachments"""
        message = MIMEMultipart()
        message["to"] = to
        message["subject"] = subject if subject.startswith("Re:") else f"Re: {subject}"
        message.attach(MIMEText(body, "plain"))

        for filepath in attachments:
            if os.path.exists(filepath):
                with open(filepath, "rb") as f:
                    part = MIMEBase("application", "octet-stream")
                    part.set_payload(f.read())
                    encoders.encode_base64(part)
                    filename = os.path.basename(filepath)
                    part.add_header(
                        "Content-Disposition",
                        f"attachment; filename={filename}"
                    )
                    message.attach(part)

        return message

    def mark_as_read(self, msg_id: str):
        """Remove UNREAD label from email"""
        try:
            self.service.users().messages().modify(
                userId="me",
                id=msg_id,
                body={"removeLabelIds": ["UNREAD"]}
            ).execute()
        except HttpError as e:
            logger.error(f"Failed to mark email as read: {e}")

    def get_email_by_id(self, msg_id: str) -> Optional[dict]:
        """Fetch a single email by ID"""
        return self._parse_email(msg_id)