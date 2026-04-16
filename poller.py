"""
poller.py

Polling-based alternative to webhooks.

Runs in a loop  every POLL_INTERVAL_SECONDS it:
  1. Fetches new tickets from Freshdesk (created since last run)
  2. Skips tickets already processed (tracked in data/poller_state.json)
  3. Runs each new ticket through agent_runner (AI classify + act)
  4. Saves state so tickets aren't processed twice

Usage:
    python poller.py              # poll every 5 minutes (default)
    python poller.py --interval 2 # poll every 2 minutes
    python poller.py --once        # run once and exit (good for Task Scheduler)

No webhook, no ngrok, no public URL needed.
"""

import os
import sys
import json
import time
import logging
import argparse
from datetime import datetime, timedelta, timezone

#  Path setup 
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

from services.freshdesk_services import FreshdeskService
import agent_runner

#  Config 
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", 300))   # 5 min default
LOOK_BACK_HOURS       = int(os.getenv("POLL_LOOK_BACK_HOURS", 2))      # how far back on first run
STATE_FILE            = os.path.join(os.path.dirname(__file__), "data", "poller_state.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] poller: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("poller")


#  State helpers 

def load_state() -> dict:
    """Load poller state: last_run timestamp + set of processed ticket IDs."""
    if not os.path.exists(STATE_FILE):
        return {"last_run": None, "processed_ids": []}
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
        return data
    except Exception as e:
        logger.warning(f"Could not load state file: {e}  starting fresh")
        return {"last_run": None, "processed_ids": []}


def save_state(last_run: str, processed_ids: set):
    """Persist poller state to disk."""
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({
                "last_run":      last_run,
                "processed_ids": list(processed_ids),
                "updated_at":    datetime.now(timezone.utc).isoformat(),
            }, f, indent=2)
    except Exception as e:
        logger.error(f"Could not save state: {e}")


#  Core poll logic 

def poll_once(fd: FreshdeskService, state: dict) -> dict:
    """
    Run one poll cycle.

    Returns updated state dict with new last_run and processed_ids.
    """
    processed_ids = set(state.get("processed_ids", []))
    last_run      = state.get("last_run")

    # On first run: look back LOOK_BACK_HOURS so we don't miss recent tickets
    if last_run:
        since = datetime.fromisoformat(last_run)
    else:
        since = datetime.now(timezone.utc) - timedelta(hours=LOOK_BACK_HOURS)
        logger.info(f"First run  looking back {LOOK_BACK_HOURS}h since {since.strftime('%H:%M UTC')}")

    now_str = datetime.now(timezone.utc).isoformat()

    #  Fetch new/open tickets 
    try:
        tickets = fd.get_tickets(
            status="open",
            max_pages=3,
            per_page=50,
            include_conversations=False,
        )
    except Exception as e:
        logger.error(f"Freshdesk fetch failed: {e}")
        return state   # keep old state, retry next cycle

    if not tickets:
        logger.info("No open tickets found.")
        return {**state, "last_run": now_str}

    #  Filter: only tickets created since last run + not yet processed 
    new_tickets = []
    for t in tickets:
        t_id        = str(t.get("id"))
        created_raw = t.get("created_at", "")

        if t_id in processed_ids:
            continue

        # Parse created_at
        try:
            created_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        except Exception:
            continue

        if created_at >= since:
            new_tickets.append(t)

    if not new_tickets:
        logger.info(f"No new tickets since {since.strftime('%Y-%m-%d %H:%M UTC')} ({len(tickets)} total open)")
        return {**state, "last_run": now_str}

    logger.info(f"Found {len(new_tickets)} new ticket(s) to process")

    #  Process each ticket 
    newly_processed = set()
    for t in new_tickets:
        t_id    = int(t.get("id"))
        subject = t.get("subject", "(no subject)")[:60]

        logger.info(f"Processing ticket #{t_id}: {subject}")
        try:
            result = agent_runner.run(t_id)
            action = result.get("action", "?")
            done   = result.get("done", False)
            error  = result.get("error")

            if error:
                logger.warning(f"  #{t_id}  ERROR: {error}")
            else:
                status = " done" if done else " needs human"
                logger.info(f"  #{t_id}  {action.upper()} ({status})")

            newly_processed.add(str(t_id))

        except Exception as e:
            logger.error(f"  #{t_id}  Unexpected error: {e}")
            # Don't add to processed  retry next cycle
            continue

    #  Update state 
    updated_ids = processed_ids.union(newly_processed)

    # Keep only last 500 IDs to prevent state file from growing forever
    if len(updated_ids) > 500:
        updated_ids = set(list(updated_ids)[-500:])

    save_state(now_str, updated_ids)
    logger.info(f"Done. Processed {len(newly_processed)} ticket(s) this cycle.")

    return {"last_run": now_str, "processed_ids": list(updated_ids)}


#  Entry point 

def main():
    parser = argparse.ArgumentParser(description="Freshdesk ticket poller")
    parser.add_argument(
        "--interval", type=int, default=POLL_INTERVAL_SECONDS,
        help=f"Poll interval in seconds (default: {POLL_INTERVAL_SECONDS})",
    )
    parser.add_argument(
        "--once", action="store_true",
        help="Run one poll cycle then exit (for Task Scheduler / cron)",
    )
    args = parser.parse_args()

    fd    = FreshdeskService()
    state = load_state()

    if args.once:
        logger.info("Running single poll cycle...")
        poll_once(fd, state)
        logger.info("Done.")
        return

    logger.info(f"Poller started  checking every {args.interval}s. Press Ctrl+C to stop.")

    while True:
        try:
            logger.info(" Poll cycle starting ")
            state = poll_once(fd, state)
        except KeyboardInterrupt:
            logger.info("Poller stopped by user.")
            break
        except Exception as e:
            logger.error(f"Poll cycle crashed: {e}")

        logger.info(f"Sleeping {args.interval}s until next poll...")
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            logger.info("Poller stopped by user.")
            break


if __name__ == "__main__":
    main()
