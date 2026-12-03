"""Apply a dated, read-only Bitrix audit shortlist through the Finance balancer."""
import collections
import json
from pathlib import Path

from bitrix_followup_transport import contact_allowed
from daily_selection import FIELD, select_company
from finance_daily_balance import TEAM, deficits, suppressed
from lead_selection import select_lead
from ofp_warmup import OWNERS, excluded
from warmup_contacts import IncompleteContactHistory


def apply_shortlist(balancer, active, now, path):
    plan = json.loads(path.read_text('utf8'))
    if plan['date'] != now.date().isoformat():
        return
    blocked_inns, blocked_handles = suppressed(balancer.store)
    guards = set()
    for broker in active.values():
        for job in broker.daily.jobs.values():
            guards.update(identity(job))
    moved = collections.Counter()
    skipped = collections.Counter()
    needed = {o:n for o,n in deficits(active,now).items() if n}
    spare_transfer = plan.get('spare_transfer') is True
    if spare_transfer:
        needed = {owner:min(3, count) for owner,count in needed.items() if owner in {1479, 2025}}
    for item in plan['pending']:
        source = item['owner']
        if not needed:
            break
        if spare_transfer and source not in {1723, 1783}:
            continue
        if (source in TEAM and source not in needed and not spare_transfer) or source in OWNERS:
            continue
        proposed = item['job']
        if (guards & identity(proposed) or not contact_allowed(proposed)
                or proposed['inn'] in blocked_inns
                or proposed['username'].casefold() in blocked_handles
                or (next(iter(active.values())).claims/proposed['id']).exists()):
            skipped['already_used_or_stopped'] += 1
            continue
        owner = source if source in needed else max(needed,key=needed.get)
        b = active[owner]
        endpoint = 'crm.'+item['kind']
        try:
            fresh = b.daily.call(endpoint+'.get', {'id':item['card_id']})
            if int(fresh['ASSIGNED_BY_ID']) != source:
                skipped['owner_changed'] += 1
                continue
            pick = select_company if item['kind']=='company' else select_lead
            reason, job = pick(b.daily.call, fresh, now, source, b.daily.first_name)
            company = int(fresh['ID'] if item['kind']=='company' else fresh.get('COMPANY_ID') or 0)
            if job and owner != source and excluded(b.daily.call,fresh,company):
                skipped['ofp'] += 1
                continue
        except IncompleteContactHistory:
            skipped['history_incomplete'] += 1
            continue
        except (ValueError, KeyError, TypeError, OSError):
            skipped['crm_read_unverified'] += 1
            continue
        if not job:
            skipped[reason] += 1
            continue
        job = b.daily.with_known_peer(job)
        keys = identity(job)
        if (guards & keys or not contact_allowed(job) or job['inn'] in blocked_inns
                or job['username'].casefold() in blocked_handles or (b.claims/job['id']).exists()):
            skipped['duplicate_or_stop'] += 1
            continue
        if not b.allowed(b.account) or not balancer.finance_route(b.account,b.subject):
            skipped['access'] += 1
            continue
        if owner!=source:
            entry = dict(date=plan['date'],entity=item['kind'],id=item['card_id'],original_owner=source,
                         target=owner,username=job['username'],inn=job['inn'],job_id=job['id'])
            balancer.journal_row(dict(entry,status='intent'))
            try:
                b.daily.call(endpoint+'.update',{'id':item['card_id'],'fields':{'ASSIGNED_BY_ID':owner},'params':{'REGISTER_SONET_EVENT':'N'}})
            finally:
                after = b.daily.call(endpoint+'.get',{'id':item['card_id']})
                if int(after['ASSIGNED_BY_ID']) != owner or after.get(FIELD)!=fresh.get(FIELD):
                    balancer.journal_row(dict(entry,status='unconfirmed'))
                    raise RuntimeError('Shortlist reassignment readback failed')
                balancer.journal_row(dict(entry,status='verified'))
        b.daily.jobs[job['id']]=job
        b.daily.save(now)
        guards.update(keys)
        moved[owner]+=1
        balancer.refresh_skips({owner:b},now)
        left=deficits({owner:b},now)[owner]
        if spare_transfer:
            left=min(left, needed[owner]-1)
        if left:
            needed[owner]=left
        else:
            needed.pop(owner,None)
    return {'added':dict(moved),'remaining':deficits(active,now),'skipped':dict(skipped)}


def identity(job):
    keys={('inn',job['inn']),('username',job['username'].casefold()),('job',job['id'])}
    if job.get('peer'):
        keys.add(('peer',job['peer']))
    return keys


