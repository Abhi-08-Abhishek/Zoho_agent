import requests, json
from datetime import datetime, timezone, timedelta
from base64 import b64encode

import os
from dotenv import load_dotenv

# Load .env
load_dotenv()

FRESHDESK_DOMAIN = os.getenv('FRESHDESK_DOMAIN', 'thedressoutlet.freshdesk.com')
FRESHDESK_API_KEY = os.getenv('FRESHDESK_API_KEY')

cutoff_utc = datetime.now(timezone.utc) - timedelta(hours=2)

auth = b64encode(f'{FRESHDESK_API_KEY}:X'.encode()).decode()
headers = {'Authorization': f'Basic {auth}', 'Content-Type': 'application/json'}

search_url = f'https://{FRESHDESK_DOMAIN}/api/v2/search/tickets'
query = 'agent_id:null AND status:2'
search_params = {'query': query, 'page': 1}

resp = requests.get(search_url, headers=headers, params=search_params, timeout=30)
print(f'Search status: {resp.status_code}')
if resp.status_code == 200:
    data = resp.json()
    total = data.get('total', 0)
    print(f'Total unassigned (open/pending): {total}')
    tickets = data.get('results', [])
    filtered = []
    for t in tickets:
        for ts_str in [t.get('created_at',''), t.get('updated_at','')]:
            if ts_str:
                ts = datetime.fromisoformat(ts_str.replace('Z','+00:00'))
                if ts >= cutoff_utc:
                    filtered.append(t)
                    break
    print(f'Filtered to last 2h: {len(filtered)}')
    for t in filtered:
        print(json.dumps({
            'id': t.get('id'),
            'subject': t.get('subject'),
            'status': t.get('status'),
            'priority': t.get('priority'),
            'created_at': t.get('created_at'),
            'updated_at': t.get('updated_at'),
            'type': t.get('type'),
            'source': t.get('source')
        }, indent=2))
else:
    print(resp.text[:1000])
