import requests, json, time
from datetime import datetime, timezone, timedelta
from base64 import b64encode

import os
from dotenv import load_dotenv

# Load .env
load_dotenv()

FRESHDESK_DOMAIN = os.getenv('FRESHDESK_DOMAIN', 'thedressoutlet.freshdesk.com')
FRESHDESK_API_KEY = os.getenv('FRESHDESK_API_KEY')
SLACK_BOT_TOKEN = os.getenv('SLACK_BOT_TOKEN')
SLACK_CHANNEL = os.getenv('AUTO_NOTIFICATION_SLACK_CHANNEL', 'C0ANNPQDHM3')

now_utc = datetime.now(timezone.utc)
cutoff_utc = now_utc - timedelta(hours=2)

auth = b64encode(f'{FRESHDESK_API_KEY}:X'.encode()).decode()
headers = {'Authorization': f'Basic {auth}', 'Content-Type': 'application/json'}

time.sleep(120)

filter_url = f'https://{FRESHDESK_DOMAIN}/api/v2/tickets'
params = {'filter': 'unassigned', 'order_by': 'updated_at', 'order_type': 'desc', 'per_page': 100}
resp = requests.get(filter_url, headers=headers, params=params, timeout=30)
print(f'Status: {resp.status_code}')

if resp.status_code == 200:
    tickets = resp.json()
    print(f'Total unassigned: {len(tickets)}')
    filtered = []
    for t in tickets:
        for ts_str in [t.get('updated_at', ''), t.get('created_at', '')]:
            if ts_str:
                ts = datetime.fromisoformat(ts_str.replace('Z', '+00:00'))
                if ts >= cutoff_utc:
                    filtered.append(t)
                    break
    print(f'Active in last 2h: {len(filtered)}')
    for t in filtered:
        priority_map = {1: 'Low', 2: 'Medium', 3: 'High', 4: 'Urgent'}
        status_map = {2: 'Open', 3: 'Pending', 4: 'Resolved', 5: 'Closed'}
        tid = t['id']
        subject = t.get('subject', '')
        priority = priority_map.get(t.get('priority'), '?')
        status = status_map.get(t.get('status'), '?')
        updated = t.get('updated_at', '')
        print(f'  #{tid} [{priority}] [{status}] {subject} | Updated: {updated}')

    # Build Slack message
    if filtered:
        lines = [f":rotating_light: *Unassigned Freshdesk Tickets — Last 2 Hours* (as of 10:02 AM IST)", f"Found *{len(filtered)}* ticket(s) needing attention:\n"]
        for t in filtered:
            priority_map = {1: 'Low', 2: 'Medium', 3: 'High', 4: 'Urgent'}
            status_map = {2: 'Open', 3: 'Pending', 4: 'Resolved', 5: 'Closed'}
            emoji_map = {1: ':white_circle:', 2: ':large_blue_circle:', 3: ':large_yellow_circle:', 4: ':red_circle:'}
            tid = t['id']
            subject = t.get('subject', 'No subject')
            priority = priority_map.get(t.get('priority'), '?')
            status = status_map.get(t.get('status'), '?')
            p_emoji = emoji_map.get(t.get('priority'), ':white_circle:')
            url = f'https://{FRESHDESK_DOMAIN}/a/tickets/{tid}'
            lines.append(f'{p_emoji} <{url}|#{tid}> — {subject}  [{priority} | {status}]')
        slack_text = '\n'.join(lines)
    else:
        slack_text = ':white_check_mark: *Freshdesk Unassigned Check — Last 2 Hours*\nNo unassigned tickets updated in the last 2 hours. All clear!'

    print('\n--- SLACK MESSAGE ---')
    print(slack_text)

    # Post to Slack
    slack_resp = requests.post(
        'https://slack.com/api/chat.postMessage',
        headers={'Authorization': f'Bearer {SLACK_BOT_TOKEN}', 'Content-Type': 'application/json'},
        json={'channel': SLACK_CHANNEL, 'text': slack_text},
        timeout=15
    )
    print(f'\nSlack post status: {slack_resp.status_code}')
    slack_data = slack_resp.json()
    print(f'Slack ok: {slack_data.get("ok")} | error: {slack_data.get("error", "none")}')

elif resp.status_code == 429:
    retry_after = resp.headers.get('Retry-After', 60)
    print(f'Rate limited. Retry-After: {retry_after}s')
    print('Headers:', dict(resp.headers))
else:
    print(resp.text[:500])
