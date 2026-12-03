import json
from pathlib import Path
OWNERS = {15, 21, 29, 113}

def excluded(call, card, company):
    if int(card.get('ASSIGNED_BY_ID') or 0) in OWNERS:
        return True
    if not company:
        return False
    rows = call('crm.deal.list', {'filter': {'=COMPANY_ID': company, '@ASSIGNED_BY_ID': sorted(OWNERS)}, 'select': ['ID'], 'start': -1})
    if not isinstance(rows, list):
        raise ValueError('Invalid OFP deal lookup')
    return bool(rows)

def blocked(job):
    state = Path(__file__).resolve().parent/'data'/'access_authority'
    company = int(job.get('company_id') or 0)
    lead = int(job.get('lead_id') or 0)
    inventory = state/'ofp-warmup-exclusions.json'
    if inventory.exists():
        data = json.loads(inventory.read_text('utf8'))
        if company in data['companies'] or job.get('id') in data['jobs']:
            return True
    journal = state/'finance-daily-balance.jsonl'
    if not journal.exists():
        return False
    with journal.open(encoding='utf8') as stream:
        return any(row.get('original_owner') in OWNERS and (row['id'] == (company if row['entity']=='company' else lead) or row['job_id']==job.get('id')) for row in map(json.loads,stream))


def filter_fresh(call, jobs):
    from daily_selection import query_pairs
    from urllib.parse import urlencode
    candidates = list(jobs)
    accepted = []
    for offset in range(0, len(candidates), 20):
        group = candidates[offset:offset+20]
        requests = {}
        for i, job in enumerate(group):
            entity = 'lead' if job.get('lead_id') else 'company'
            key = job.get('lead_id') or job.get('company_id')
            if key:
                requests[f'q{i}'] = f'crm.{entity}.get?id={int(key)}'
        if not requests:
            continue
        cards = call('batch', {'halt': 0, 'cmd': requests}).get('result', {})
        commands = {}
        eligible = []
        for i, job in enumerate(group):
            card = cards.get(f'q{i}')
            if not isinstance(card, dict) or int(card.get('ASSIGNED_BY_ID') or 0) in OWNERS:
                continue
            company = int(card.get('COMPANY_ID') or 0) if job.get('lead_id') else int(card['ID'])
            if company:
                fields = {'filter': {'=COMPANY_ID': company, '@ASSIGNED_BY_ID': sorted(OWNERS)}, 'select': ['ID'], 'start': -1}
                commands[f'q{i}'] = 'crm.deal.list?' + urlencode(list(query_pairs(fields)))
            eligible.append((i, job))
        deals = call('batch', {'halt': 0, 'cmd': commands}).get('result', {}) if commands else {}
        accepted.extend(job for i, job in eligible if f'q{i}' not in commands or deals.get(f'q{i}') == [])
    return accepted

