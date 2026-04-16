"""
slack_watcher.py  Freshdesk Ticket Digest Watcher
Polls all joined Slack channels for the /freshdesk-ticket slash command.

Trigger format:
  /freshdesk-ticket <YY-MM-DD> [limit]

Examples:
  /freshdesk-ticket 24-03-26         date=2024-03-26, limit=20 (default)
  /freshdesk-ticket 24-03-26 30      date=2024-03-26, limit=30
  /freshdesk-ticket 24-03-26 50      date=2024-03-26, limit=50

Workflow:
  1. Parse command  validate date + limit
  2. Post acknowledgement to Slack
  3. Run FreshdeskDigestAgent (fetch  classify  load  summarise)
  4. Agent posts structured results back to Slack automatically
"""

import json
import logging
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

#  Load .env from the same directory as this file 
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

#  Add this directory to path so services/ and agents/ resolve 
sys.path.insert(0, os.path.dirname(__file__))

#  Config 
SLACK_TOKEN   = os.getenv("SLACK_BOT_TOKEN") or os.getenv("SLACK_API_TOKEN")
STATE_FILE    = os.path.join(os.path.dirname(__file__), ".freshdesk_watcher_state.json")
TRIGGER_CMD   = "/freshdesk-ticket"
DEFAULT_LIMIT = 20
MAX_LIMIT     = 100

#  Logging 
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("freshdesk_watcher")

#  PID lockfile  prevents multiple instances running simultaneously 
_LOCK_FILE = os.path.join(os.path.dirname(__file__), ".freshdesk_watcher.lock")


def _acquire_lock():
    """
    Write our PID to the lock file.
    If a lock file already exists and that process is still running, exit.
    """
    if os.path.exists(_LOCK_FILE):
        try:
            with open(_LOCK_FILE) as f:
                old_pid = int(f.read().strip())
            # Check if that process is still alive
            import psutil
            if psutil.pid_exists(old_pid):
                print(f" Another watcher is already running (PID {old_pid}). Exiting.")
                sys.exit(1)
            else:
                print(f"[Lock] Stale lock for PID {old_pid}  removing.")
        except Exception:
            pass   # corrupt lock file  overwrite it

    with open(_LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))
    logger.info(f"Lock acquired (PID {os.getpid()})")


def _release_lock():
    """Remove the lock file on exit."""
    try:
        if os.path.exists(_LOCK_FILE):
            os.remove(_LOCK_FILE)
    except Exception:
        pass


def _seed_existing_messages():
    """
    On startup, mark all messages currently in Slack channel histories as
    already-processed. This ensures only NEW commands (sent after startup)
    are acted on  old messages in history are never re-triggered.
    """
    state     = load_state()
    existing  = set(state.get("processed_ts", []))
    new_seeds = set()

    for ch in (_WATCH_CHANNELS or []):
        try:
            resp = _slack_get("conversations.history", {"channel": ch, "limit": 50})
            for msg in resp.get("messages", []):
                ts = msg.get("ts", "")
                if ts and ts not in existing:
                    new_seeds.add(ts)
        except Exception:
            pass
        time.sleep(1.5)   # stay well under Slack Tier-3 rate limit during seed

    if new_seeds:
        merged = existing | new_seeds
        state["processed_ts"] = list(merged)[-1000:]
        save_state(state)
        logger.info(f"Startup seed: marked {len(new_seeds)} existing messages as seen")

_WATCH_CHANNELS = []


# 
# STATE MANAGEMENT
# 

def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            return json.load(open(STATE_FILE))
        except Exception:
            pass
    return {"processed_ts": [], "processed_dates": {}}


def save_state(state: dict):
    json.dump(state, open(STATE_FILE, "w"), indent=2)


# 
# SLACK HELPERS  (using requests  handles chunked/large responses reliably)
# 

import requests as _requests

_slack_session = _requests.Session()
_slack_session.headers.update({"Authorization": f"Bearer {SLACK_TOKEN}"})


def _slack_get(endpoint: str, params: dict = None, retries: int = 3) -> dict:
    """GET a Slack API endpoint. Retries on 429 and connection errors."""
    url = f"https://slack.com/api/{endpoint}"
    for attempt in range(1, retries + 1):
        try:
            resp = _slack_session.get(url, params=params, timeout=30)

            # Rate limited  respect Retry-After header then retry
            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", 30))
                logger.warning(
                    f"Slack rate limited on {endpoint}  "
                    f"waiting {retry_after}s (attempt {attempt}/{retries})"
                )
                time.sleep(retry_after)
                continue   # retry same attempt

            resp.raise_for_status()
            return resp.json()

        except (_requests.exceptions.ChunkedEncodingError,
                _requests.exceptions.ConnectionError,
                _requests.exceptions.ReadTimeout) as e:
            if attempt < retries:
                logger.warning(f"Slack GET {endpoint} attempt {attempt} failed: {e}  retrying")
                time.sleep(2 * attempt)
            else:
                logger.error(f"Slack GET {endpoint} failed after {retries} attempts: {e}")
                return {"ok": False, "error": str(e)}
        except Exception as e:
            logger.error(f"Slack GET {endpoint} unexpected error: {e}")
            return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "max retries exceeded"}


def slack_post(text: str, channel: str, thread_ts: str = None) -> dict:
    """Post a message to a Slack channel (optionally threaded)."""
    payload = {"channel": channel, "text": text}
    if thread_ts:
        payload["thread_ts"] = thread_ts

    try:
        resp = _slack_session.post(
            "https://slack.com/api/chat.postMessage",
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            logger.error(f"Slack post failed: {data.get('error')}")
        return data
    except Exception as e:
        logger.error(f"Slack post error: {e}")
        return {"ok": False, "error": str(e)}


# 
# CHANNEL DISCOVERY
# 

def discover_channels() -> list[str]:
    """Return IDs of all Slack channels the bot has joined (public + private + DMs)."""
    channels = []

    # Only poll channels (public + private) where the bot is a member.
    # DMs (im) are excluded  too noisy and not needed for CS commands.
    cursor = None
    while True:
        params = {
            "types":            "public_channel,private_channel",
            "limit":            200,
            "exclude_archived": "true",
        }
        if cursor:
            params["cursor"] = cursor
        resp = _slack_get("conversations.list", params)
        if resp.get("ok"):
            for ch in resp.get("channels", []):
                if ch.get("is_member"):
                    channels.append(ch["id"])
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break

    logger.info(f"Watching {len(channels)} channel(s)")
    return channels


# 
# COMMAND PARSER
# 

def parse_command(text: str) -> tuple[str | None, int | None, bool, str | None, str | None]:
    """
    Parse a /freshdesk-ticket command.

    Expected format:
        /freshdesk-ticket YY-MM-DD [limit | all [status]] [reprocess]

    Examples:
        /freshdesk-ticket 24-03-26 30               limit=30, status_filter=None
        /freshdesk-ticket 24-03-26 all open         limit=None (all), status_filter="open"
        /freshdesk-ticket 24-03-26 all pending      limit=None (all), status_filter="pending"
        /freshdesk-ticket 24-03-26 all              limit=None (all), status_filter=None
        /freshdesk-ticket 24-03-26                  limit=20 (default), status_filter=None

    Returns:
        (date_str, limit, force_reprocess, status_filter, error_message)
        date_str is "YYYY-MM-DD" or None on error
        limit is None when "all" mode is requested
        status_filter is one of: "open", "pending", "resolved", "closed", None
    """
    # Strip the trigger keyword and any mention noise
    for kw in [TRIGGER_CMD, "freshdesk-ticket"]:
        if kw in text:
            text = text.split(kw, 1)[-1].strip()
            break

    text_lower = text.lower()

    # Check for reprocess flag
    force_reprocess = any(kw in text_lower for kw in ["reprocess", "--force", "-f", "force"])
    for kw in ["reprocess", "--force", "-f", "force"]:
        text = text.lower().replace(kw, "").strip()
        text_lower = text

    # Detect "all open / all pending / all" mode BEFORE splitting parts
    # so "all open" is treated as a unit
    status_filter = None
    fetch_all     = False

    valid_statuses = {"open", "pending", "resolved", "closed"}

    if "all" in text_lower.split():
        fetch_all = True
        # Check for status keyword after "all"
        words = text_lower.split()
        all_idx = words.index("all")
        if all_idx + 1 < len(words) and words[all_idx + 1] in valid_statuses:
            status_filter = words[all_idx + 1]
        # Remove "all" and status from text so date parsing still works
        text = " ".join(
            w for i, w in enumerate(words)
            if w != "all" and not (i == all_idx + 1 and w in valid_statuses)
        ).strip()

    parts = text.split()

    if not parts:
        return None, None, False, None, (
            " Missing date.\n"
            "Usage: `/freshdesk-ticket YY-MM-DD [limit] [reprocess]`\n"
            "       `/freshdesk-ticket YY-MM-DD all open`\n"
            "Example: `/freshdesk-ticket 24-03-26 30`\n"
            "Example: `/freshdesk-ticket 24-03-26 all open`\n"
            "To reprocess: `/freshdesk-ticket 24-03-26 reprocess`"
        )

    date_raw = parts[0]

    # Accept both YY-MM-DD and YYYY-MM-DD
    try:
        if len(date_raw) == 8:   # YY-MM-DD
            dt = datetime.strptime(date_raw, "%y-%m-%d")
        elif len(date_raw) == 10:  # YYYY-MM-DD
            dt = datetime.strptime(date_raw, "%Y-%m-%d")
        else:
            raise ValueError("bad format")
        date_str = dt.strftime("%Y-%m-%d")
    except ValueError:
        return None, None, False, None, (
            f" Invalid date format: `{date_raw}`\n"
            "Use: `YY-MM-DD` (e.g. `24-03-26`) or `YYYY-MM-DD` (e.g. `2024-03-26`)"
        )

    # Parse limit  None if fetch_all mode, otherwise int
    if fetch_all:
        limit = None
    else:
        limit = DEFAULT_LIMIT
        if len(parts) >= 2:
            try:
                limit = int(parts[1])
                if limit < 1 or limit > MAX_LIMIT:
                    raise ValueError
            except ValueError:
                pass   # not a number  limit stays default

    return date_str, limit, force_reprocess, status_filter, None


# 
# DIGEST RUNNER
# 

def run_digest(channel: str, thread_ts: str, date_str: str, limit: int | None, status_filter: str | None = None) -> dict:
    """
    Instantiate FreshdeskDigestAgent and run the full pipeline.
    Returns summary dict (total, loaded, etc.) or {} on failure.
    Errors are caught and posted back to Slack.
    """
    try:
        from agents.freshdesk_digest_agent import FreshdeskDigestAgent

        # Validate required env vars before starting
        missing = []
        for key in ("FRESHDESK_API_KEY", "FRESHDESK_DOMAIN", "ANTHROPIC_API_KEY"):
            if not os.getenv(key):
                missing.append(key)

        if missing:
            slack_post(
                f" Missing required config: `{'`, `'.join(missing)}`\n"
                f"Add it to `.openclaw/workspace/zoho_agent/.env` and restart.",
                channel,
                thread_ts,
            )
            return {}

        agent = FreshdeskDigestAgent(
            slack_post_fn=slack_post,
            slack_channel=channel,
            slack_thread_ts=thread_ts,
        )
        return agent.run(date_str=date_str, limit=limit, status_filter=status_filter)

    except Exception as e:
        logger.exception(f"Digest agent error: {e}")
        slack_post(
            f" Digest failed with unexpected error: `{e}`\n"
            f"Check the agent logs for details.",
            channel,
            thread_ts,
        )
        return {}


# 
# POLL LOOP
# 

def is_bot_message(msg: dict) -> bool:
    """
    Return True if this message was sent by a bot or is a system message.
    Prevents the watcher from acting on its own replies or Slack app messages.
    """
    # bot_id is set on bot messages; subtype covers system/app messages
    if msg.get("bot_id"):
        return True
    subtype = msg.get("subtype", "")
    if subtype in ("bot_message", "slackbot_response", "channel_join",
                   "channel_leave", "channel_topic", "channel_purpose"):
        return True
    # app-generated messages have no 'user' field
    if not msg.get("user"):
        return True
    return False


def poll():
    global _WATCH_CHANNELS
    state           = load_state()
    processed_ts    = set(state.get("processed_ts", []))
    processed_dates = state.get("processed_dates", {})

    # Discover channels on first run
    if not _WATCH_CHANNELS:
        _WATCH_CHANNELS = discover_channels()

    if not _WATCH_CHANNELS:
        return

    # Poll ALL channels  rate-safe delay between each call
    for channel in _WATCH_CHANNELS:
        try:
            resp = _slack_get(
                "conversations.history",
                {"channel": channel, "limit": 50}
            )
        except Exception as e:
            logger.warning(f"Could not read channel {channel}: {e}")
            continue

        if not resp.get("ok"):
            continue

        for msg in resp.get("messages", []):
            ts   = msg.get("ts", "")
            text = (msg.get("text") or "").lower()

            #  Skip already-seen message timestamps 
            if ts in processed_ts:
                continue

            #  Skip bot / system / app messages 
            if is_bot_message(msg):
                processed_ts.add(ts)   # mark so we don't check again
                continue

            #  Check for trigger keyword 
            if TRIGGER_CMD not in text and "freshdesk-ticket" not in text:
                continue

            # Mark message as processed immediately
            processed_ts.add(ts)

            #  Parse the command 
            date_str, limit, force_reprocess, status_filter, error = parse_command(msg.get("text", ""))

            if error:
                slack_post(error, channel, ts)
                continue

            #  Build dedup key  includes status filter so
            #    "all open" and "15" for the same date don't collide 
            limit_key  = "all" if limit is None else str(limit)
            status_key = status_filter or "any"
            dedup_key  = f"{date_str}:{limit_key}:{status_key}"

            if dedup_key in processed_dates and not force_reprocess:
                prev = processed_dates[dedup_key]
                if prev.get("total") == "running...":
                    logger.info(f"Digest already in progress for {dedup_key}, skipping")
                    continue
                cmd_hint = (
                    f"all {status_filter}" if status_filter
                    else ("all" if limit is None else str(limit))
                )
                slack_post(
                    f" *Already processed*  `/freshdesk-ticket {date_str} {cmd_hint}` "
                    f"was fetched on {prev.get('run_at', 'a previous run')} "
                    f"({prev.get('total', '?')} tickets).\n"
                    f" View digest: {os.getenv('DASHBOARD_BASE_URL', 'http://localhost:5000')}"
                    f"/freshdesk/digest?date={date_str}\n\n"
                    f"_To reprocess: add `reprocess` to the command._",
                    channel,
                    ts,
                )
                continue

            if force_reprocess and dedup_key in processed_dates:
                logger.info(f"Force reprocess: {dedup_key}")
                del processed_dates[dedup_key]

            #  Acknowledge 
            if limit is None:
                ack_scope = f"ALL *{status_filter.upper()}*" if status_filter else "ALL"
            else:
                ack_scope = f"*{limit}*"

            slack_post(
                f" *Freshdesk Digest*  fetching {ack_scope} ticket(s) for *{date_str}*...\n"
                f"I'll post the results here when done.",
                channel,
                ts,
            )

            #  Reserve the slot before running 
            processed_dates[dedup_key] = {
                "run_at":  datetime.now().strftime("%Y-%m-%d %H:%M"),
                "total":   "running...",
                "channel": channel,
            }
            state["processed_dates"] = processed_dates
            save_state(state)

            #  Run digest 
            summary = run_digest(
                channel=channel,
                thread_ts=ts,
                date_str=date_str,
                limit=limit,
                status_filter=status_filter,
            )

            # Update slot with actual result count
            if summary and isinstance(summary, dict):
                processed_dates[dedup_key]["total"] = summary.get("total", "?")
            else:
                processed_dates[dedup_key]["total"] = "done"

        time.sleep(2)   # 2s between channels  stays under Slack Tier-3 limit

    state["processed_ts"]    = list(processed_ts)[-1000:]
    state["processed_dates"] = processed_dates
    save_state(state)


# 
# ENTRY POINT
# 

if __name__ == "__main__":
    if not SLACK_TOKEN:
        print(" SLACK_BOT_TOKEN (or SLACK_API_TOKEN) not set in .env  exiting")
        sys.exit(1)

    _acquire_lock()
    import atexit
    atexit.register(_release_lock)

    # Discover channels first, then seed so old history is never re-triggered
    _WATCH_CHANNELS = discover_channels()
    _seed_existing_messages()

    print("=" * 58)
    print(" Freshdesk Digest Watcher  Started")
    print(f" PID     : {os.getpid()}")
    print(f" Trigger : {TRIGGER_CMD} <YY-MM-DD> [limit]")
    print(f" Default limit : {DEFAULT_LIMIT}  |  Max : {MAX_LIMIT}")
    print(" Dashboard : " + os.getenv("DASHBOARD_BASE_URL", "http://localhost:5000"))
    print("=" * 58)

    try:
        while True:
            try:
                poll()
            except Exception as e:
                logger.error(f"Poll loop error: {e}")
            time.sleep(20)
    finally:
        _release_lock()
