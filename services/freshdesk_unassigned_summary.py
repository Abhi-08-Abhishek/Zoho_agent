"""
freshdesk_unassigned_summary.py

Fetches unassigned tickets from the last 2 hours from Freshdesk
and posts a summary to a designated Slack channel.
Typically triggered by an OpenClaw cron job.

Phase 2 additions:
  - Cron failure alerting: crash  immediate Slack alert
  - TTL cleanup: notified_unassigned.json keeps last 7 days only
  - System email pre-filter: skip automated emails before Claude call
"""

import os
import sys
import logging
import json
import time
import base64
import urllib.request
from datetime import datetime, timedelta, timezone

# Add the root directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.freshdesk_services import FreshdeskService
from services.ai_service import AIService
from services.duplicate_detector import DuplicateDetector
from workflows.router import is_system_email
from dotenv import load_dotenv

# Path to the state file for deduplication
STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "notified_unassigned.json")

# Lock file — prevents two cron runs from firing simultaneously
LOCK_FILE  = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", ".fd_summary.lock")

# Rate limit safety — Freshdesk allows 40 req/min
# We need ~5-8 calls per run. Require at least 10 remaining before proceeding.
_RATE_LIMIT_MIN = 10
_RATE_LIMIT_WAIT = 35  # seconds to wait before retry when budget is low

# Load .env from the root workspace directory
load_dotenv(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env"))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("freshdesk_unassigned_notifier")

#  TTL: how long to keep ticket IDs in state file 
NOTIFIED_TTL_DAYS = 7


#  State file helpers 

def load_notified_ids() -> set:
    """
    Load IDs of tickets already sent to Slack.
    Automatically removes entries older than NOTIFIED_TTL_DAYS.
    """
    if not os.path.exists(STATE_FILE):
        return set()
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)

        # Support both old format (list of IDs) and new format (id  timestamp)
        raw = data.get("notified_ids", [])
        timestamps = data.get("notified_timestamps", {})

        if not timestamps:
            # Old format  no timestamps, return IDs as-is (no TTL possible)
            return set(str(i) for i in raw)

        # New format  apply TTL
        cutoff = datetime.now(timezone.utc) - timedelta(days=NOTIFIED_TTL_DAYS)
        valid_ids = set()
        for tid, ts_str in timestamps.items():
            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if ts > cutoff:
                    valid_ids.add(str(tid))
            except Exception:
                valid_ids.add(str(tid))  # keep if unparseable

        expired = len(timestamps) - len(valid_ids)
        if expired > 0:
            logger.info(f"TTL cleanup: removed {expired} expired ticket IDs (>{NOTIFIED_TTL_DAYS} days old)")

        return valid_ids

    except Exception as e:
        logger.error(f"Failed to load state file: {e}")
        return set()


def save_notified_ids(ids: set, new_ids: set = None):
    """
    Save the updated list of notified ticket IDs with timestamps.
    new_ids: IDs being added in this run (will get current timestamp)
    """
    try:
        # Load existing timestamps
        existing_timestamps = {}
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r") as f:
                    existing_data = json.load(f)
                    existing_timestamps = existing_data.get("notified_timestamps", {})
            except Exception:
                pass

        now_str = datetime.now(timezone.utc).isoformat()

        # Add timestamps for new IDs
        if new_ids:
            for tid in new_ids:
                existing_timestamps[str(tid)] = now_str

        # Remove timestamps for IDs no longer in valid set
        cleaned_timestamps = {k: v for k, v in existing_timestamps.items() if k in ids}

        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w") as f:
            json.dump({
                "updated_at": now_str,
                "notified_ids": list(ids),           # kept for backwards compatibility
                "notified_timestamps": cleaned_timestamps,
            }, f, indent=2)

    except Exception as e:
        logger.error(f"Failed to save state file: {e}")


# ── Rate limit guard ─────────────────────────────────────────────────────

def _check_rate_limit() -> dict:
    """
    Make a single lightweight probe to Freshdesk and return rate limit info.
    Returns: { remaining: int, total: int, ok: bool }
    """
    domain  = os.getenv("FRESHDESK_DOMAIN", "")
    api_key = os.getenv("FRESHDESK_API_KEY", "")
    if not domain or not api_key:
        return {"remaining": 999, "total": 40, "ok": True}  # can’t check, proceed

    try:
        creds   = base64.b64encode(f"{api_key}:X".encode()).decode()
        url     = f"https://{domain}/api/v2/tickets?per_page=1&page=1"
        req     = urllib.request.Request(
            url,
            headers={"Authorization": f"Basic {creds}", "Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            remaining = int(r.headers.get("X-RateLimit-Remaining", 40))
            total     = int(r.headers.get("X-RateLimit-Total",     40))
            return {"remaining": remaining, "total": total, "ok": True}
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return {"remaining": 0, "total": 40, "ok": False, "error": "429"}
        return {"remaining": 0, "total": 40, "ok": False, "error": str(e.code)}
    except Exception as ex:
        logger.warning(f"Rate limit probe failed: {ex}")
        return {"remaining": 999, "total": 40, "ok": True}  # proceed on unknown


# ── Lock guard ───────────────────────────────────────────────────────

def _acquire_lock() -> bool:
    """
    Write a lock file with current PID + timestamp.
    Returns True if lock acquired, False if another run is active.
    Stale locks older than 10 minutes are automatically cleared.
    """
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    now = datetime.now(timezone.utc)

    if os.path.exists(LOCK_FILE):
        try:
            with open(LOCK_FILE) as f:
                data = json.load(f)
            locked_at = datetime.fromisoformat(data.get("locked_at", ""))
            age_seconds = (now - locked_at).total_seconds()
            if age_seconds < 600:  # 10 minute stale threshold
                logger.warning(f"Lock held by PID {data.get('pid')} since {data.get('locked_at')} ({int(age_seconds)}s ago) — skipping run")
                return False
            else:
                logger.info(f"Stale lock found ({int(age_seconds)}s old) — clearing and proceeding")
        except Exception:
            pass  # corrupt lock — clear it

    with open(LOCK_FILE, "w") as f:
        json.dump({"pid": os.getpid(), "locked_at": now.isoformat()}, f)
    return True


def _release_lock():
    try:
        if os.path.exists(LOCK_FILE):
            os.remove(LOCK_FILE)
    except Exception:
        pass


# ── Slack helper ─────────────────────────────────────────────────────

def slack_post(text, channel, token):
    import requests
    url = "https://slack.com/api/chat.postMessage"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {"channel": channel, "text": text, "mrkdwn": True}
    try:
        resp = requests.post(url, json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"Slack post error: {e}")
        return {"ok": False, "error": str(e)}


def _post_failure_alert(token: str, channel: str, error: str, run_time: str):
    """Post a cron failure alert to Slack so silent failures don't go unnoticed."""
    msg = (
        f" *Freshdesk Cron Runner FAILED*\n"
        f"\n"
        f"*Time:*  {run_time}\n"
        f"*Error:* `{error[:300]}`\n"
        f"_Unassigned ticket notifications were NOT sent this run. "
        f"Manual check required._"
    )
    slack_post(msg, channel, token)


#  Main cron function 

def run_summary(hours=2):
    token    = os.getenv("SLACK_BOT_TOKEN")
    channel  = os.getenv("AUTO_NOTIFICATION_SLACK_CHANNEL")
    domain   = os.getenv("FRESHDESK_DOMAIN")
    run_time = datetime.now().strftime("%Y-%m-%d %H:%M IST")

    if not token or not channel:
        logger.error("SLACK_BOT_TOKEN or AUTO_NOTIFICATION_SLACK_CHANNEL not set.")
        return

    # ── Lock guard: prevent concurrent runs ───────────────────
    if not _acquire_lock():
        logger.info("Another run is already active — skipping this trigger.")
        return

    try:
        # ── Rate limit guard: probe before starting ──────────────
        rl = _check_rate_limit()
        logger.info(f"Freshdesk rate limit: {rl.get('remaining')}/{rl.get('total')} remaining")

        if not rl["ok"] and rl.get("error") == "429":
            # Already rate limited — wait one window then retry once
            logger.warning(f"Rate limited on probe — waiting {_RATE_LIMIT_WAIT}s before retry")
            time.sleep(_RATE_LIMIT_WAIT)
            rl = _check_rate_limit()
            if not rl["ok"]:
                msg = (
                    f":warning: *Freshdesk Unassigned Check — Rate Limited* ({run_time})\n"
                    f"API returned HTTP 429 twice. Skipping this run.\n"
                    f"_Check manually:_ https://{domain}/helpdesk/tickets?filter_name=unresolved"
                )
                slack_post(msg, channel, token)
                logger.error("Rate limited twice — aborting run")
                return

        if rl.get("remaining", 40) < _RATE_LIMIT_MIN:
            logger.warning(f"Only {rl.get('remaining')} calls remain — waiting {_RATE_LIMIT_WAIT}s for quota refresh")
            time.sleep(_RATE_LIMIT_WAIT)

        # ── Main logic ────────────────────────────────
        _run_inner(hours, token, channel, domain, run_time)

    except Exception as e:
        # Cron failure alert
        logger.exception(f"Cron runner crashed: {e}")
        _post_failure_alert(token, channel, str(e), run_time)

    finally:
        _release_lock()


def _run_inner(hours: int, token: str, channel: str, domain: str, run_time: str):
    """
    Inner function  all real logic here.
    Wrapped by run_summary() which catches crashes and alerts Slack.
    """
    fd       = FreshdeskService()
    fd_ai    = AIService()
    detector = DuplicateDetector()

    # 1. Fetch tickets from the last X hours
    all_tickets = fd.get_unassigned_recent_tickets(hours=hours)

    if not all_tickets:
        logger.info(f"No unassigned tickets found in the last {hours} hours.")
        return

    # 2. Filter out already notified tickets (deduplication)
    notified_ids = load_notified_ids()
    new_tickets  = [t for t in all_tickets if str(t.get("id")) not in notified_ids]

    if not new_tickets:
        logger.info(f"All {len(all_tickets)} unassigned tickets were already notified.")
        return

    # 3. Pre-filter system emails BEFORE calling Claude
    #    (saves API cost + keeps agent queue clean)
    real_tickets   = []
    system_tickets = []

    for t in new_tickets:
        if is_system_email(t):
            system_tickets.append(t)
            logger.info(f"System email filtered: #{t.get('id')}  {t.get('subject', '')[:60]}")
        else:
            real_tickets.append(t)

    if system_tickets:
        logger.info(f"Filtered {len(system_tickets)} system email(s)  skipping AI + Slack for these")

    if not real_tickets:
        logger.info("No real customer tickets after system email filter.")
        # Still mark system ticket IDs as notified so they don't re-appear
        all_new_ids = {str(t.get("id")) for t in new_tickets}
        new_state   = notified_ids.union(all_new_ids)
        save_notified_ids(new_state, new_ids=all_new_ids)
        return

    # 4. Build Slack message (only real customer tickets)
    count  = len(real_tickets)
    header = f"*{count} NEW Unassigned Ticket(s)* found!"
    lines  = []
    processed_ids = []

    for t in real_tickets[:10]:  # Top 10 new ones
        t_id    = str(t.get("id"))
        subject = t.get("subject", "(no subject)")
        link    = f"https://{domain}/a/tickets/{t_id}"

        #  Hydrate requester name/email if missing (Search API omits requester) 
        name  = t.get("requester_name", "")
        email = t.get("requester_email", "")
        rid   = t.get("requester_id")
        if (not name or name in ("Unknown Customer", "Unknown", "")) and rid:
            try:
                contact = fd.get_contact_by_id(rid)
                if contact:
                    t["requester_name"]  = contact.get("name") or email.split("@")[0].capitalize() or f"Customer #{rid}"
                    t["requester_email"] = contact.get("email") or email
                    name = t["requester_name"]
            except Exception:
                pass
        if not name or name in ("Unknown Customer", "Unknown", ""):
            name = email.split("@")[0].capitalize() if email else f"Customer #{rid}"

        try:
            ai_result     = fd_ai.classify_ticket(t)
            intent        = ai_result.get("intent", "other").replace("_", " ").title()
            urgency_score = ai_result.get("urgency_score", 1)
            summary       = ai_result.get("summary", "")

            # Store AI results on ticket dict so the urgent fast-path can read them
            t["ai_urgency_score"] = urgency_score
            t["ai_intent"]        = ai_result.get("intent", "other")
            t["ai_summary"]       = summary

            emoji_char = {1: "", 2: "", 3: ""}.get(urgency_score, "")

            lines.append(
                f"{emoji_char} *#{t_id}* | {intent} | from *{name}*\n"
                f"   <{link}|{subject}>\n"
                f"   _{summary}_"
            )
        except Exception as e:
            logger.warning(f"AI failed for ticket #{t_id}: {e}")
            t["ai_urgency_score"] = 1
            t["ai_intent"]        = "other"
            t["ai_summary"]       = ""
            lines.append(f" *#{t_id}*: <{link}|{subject}> (from {name})")

        processed_ids.append(t_id)

    # Add system ticket IDs to processed so they don't re-appear
    for t in system_tickets:
        processed_ids.append(str(t.get("id")))

    footer = (
        f"\n\n View all: "
        f"{os.getenv('DASHBOARD_BASE_URL', 'http://localhost:5000')}"
        f"/freshdesk/digest?date={datetime.now().strftime('%Y-%m-%d')}"
    )

    full_message = f":rotating_light: {header}\n\n" + "\n\n".join(lines) + footer

    # 5. Post to Slack
    logger.info(f"Posting summary of {count} real tickets to Slack channel {channel}")
    resp = slack_post(full_message, channel, token)

    # 6. Mark IDs as notified (only on success)
    if resp.get("ok"):
        new_ids   = set(processed_ids)
        new_state = notified_ids.union(new_ids)
        save_notified_ids(new_state, new_ids=new_ids)
        logger.info(f"Stored {len(processed_ids)} ticket IDs as notified")
    else:
        logger.error(f"Slack post failed  state not updated: {resp.get('error')}")

    # 7. Urgent ticket fast path
    #    Escalate any urgency=3 tickets immediately (separate from summary)
    try:
        urgent = [
            t for t in real_tickets
            if t.get("ai_urgency_score") == 3
        ]
        for t in urgent:
            t_id    = str(t.get("id"))
            subject = t.get("subject", "(no subject)")
            name    = t.get("requester_name", "Unknown")
            link    = f"https://{domain}/a/tickets/{t_id}"
            intent  = t.get("ai_intent", "unknown").replace("_", " ").title()
            summary = t.get("ai_summary", "")
            urgent_msg = (
                f":red_circle: *URGENT  Action Required Now*\n"
                f"\n"
                f"*Ticket:* <{link}|#{t_id}>\n"
                f"*From:* {name}\n"
                f"*Subject:* {subject[:80]}\n"
                f"*Intent:* {intent}\n"
                f"*Summary:* _{summary}_\n"
                f"\n"
                f"_Open the ticket immediately and respond._"
            )
            slack_post(urgent_msg, channel, token)
            logger.info(f"Urgent fast-path ping sent for ticket #{t_id}")
    except Exception as e:
        logger.error(f"Urgent fast-path failed (non-fatal): {e}")

    # 8. Cross-channel duplicate scan + AI management
    logger.info("Running cross-channel duplicate scan...")
    try:
        all_recent = fd.get_unassigned_recent_tickets(hours=48)
        dup_groups = detector.find_duplicate_groups(all_recent)

        if not dup_groups:
            logger.info("No cross-channel duplicates found.")
        else:
            logger.info(f"Found {len(dup_groups)} duplicate group(s)  running AI management...")

            ai_actions  = []   # results from AI management
            skip_groups = []   # groups where AI acted (don't alert again)

            for group in dup_groups:
                try:
                    results = detector.handle_duplicate_group(group, fd)
                    ai_actions.extend(results)

                    # If ALL actions in this group were handled, skip manual alert
                    if all(r["done"] for r in results):
                        skip_groups.append(group)
                except Exception as e:
                    logger.error(f"AI duplicate management failed for group: {e}")

            # Post AI actions summary to Slack
            if ai_actions:
                action_lines = ["*AI Duplicate Manager  Actions Taken*", "" * 36]
                for r in ai_actions:
                    icon = {
                        "auto_close": ":white_check_mark:",
                        "keep_both":  ":bookmark_tabs:",
                        "link_only":  ":link:",
                        "error":      ":warning:",
                    }.get(r["action"], ":grey_question:")
                    label = {
                        "auto_close": f"Closed #{r['ticket_b']} as duplicate of #{r['ticket_a']}",
                        "keep_both":  f"Kept both #{r['ticket_a']} and #{r['ticket_b']} (different issues)",
                        "link_only":  f"Linked #{r['ticket_a']} and #{r['ticket_b']} for monitoring",
                        "error":      f"Failed on #{r['ticket_a']}/#{r['ticket_b']}",
                    }.get(r["action"], r["action"])
                    action_lines.append(f"{icon} {label}")
                    action_lines.append(f"  _Reason: {r['reason']}_")

                slack_post("\n".join(action_lines), channel, token)
                logger.info(f"AI duplicate actions posted to Slack: {len(ai_actions)} action(s)")

            # Post manual alert only for groups AI couldn't fully handle
            remaining = [g for g in dup_groups if g not in skip_groups]
            if remaining:
                dup_message = detector.build_slack_alert(remaining)
                if dup_message:
                    slack_post(dup_message, channel, token)
                    logger.info(f"Manual duplicate alert posted: {len(remaining)} group(s) need human review")

    except Exception as e:
        logger.error(f"Duplicate scan failed (non-fatal): {e}")


if __name__ == "__main__":
    hours_arg = 2
    if len(sys.argv) > 1:
        try:
            hours_arg = int(sys.argv[1])
        except ValueError:
            pass
    run_summary(hours=hours_arg)
