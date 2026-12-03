"""Center-side read-only eligibility check for the five-company pilot."""

from calendar import monthrange
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re

from bitrix_followup_transport import Broker
from bitrix_pilot import post, webhook_url, windows_protect


OWNER = 1479
FIELD = 'UF_CRM_DVK_TG_USERNAME'
INN_FIELDS = ('UF_CRM_618BA48BDABBF', 'UF_CRM_1709184827419')
PRODUCT_FIELD = 'UF_CRM_606DBE050314B'
PRODUCTS = {'325': 'БГ', '327': 'БГ', '329': 'БГ', '331': 'БГ', '333': 'БГ',
            '335': 'Кредит', '341': 'Кредит'}


def instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('CRM time zone missing')
    return result


def eligible(call, job, now):
    company_id = job['company_id']
    company = call('crm.company.get', {'id': company_id})
    if (int(company['ID']) != company_id
            or str(company.get(FIELD) or '').strip().lstrip('@').casefold() != job['username'].casefold()
            or 'нет сопд' in str(company.get('TITLE') or '').casefold()):
        return False
    inns = {str(company.get(k) or '').strip() for k in INN_FIELDS} - {''}
    if not inns:
        rows = call('crm.requisite.list', {'filter': {'ENTITY_TYPE_ID': 4, 'ENTITY_ID': company_id},
                                          'select': ['ENTITY_ID', 'RQ_INN']})
        if len(rows) >= 50 or any(int(row['ENTITY_ID']) != company_id for row in rows):
            return False
        inns = {str(row.get('RQ_INN') or '').strip() for row in rows} - {''}
    if inns != {job['inn']}:
        return False
    month_index = now.year * 12 + now.month - 4
    year, month = month_index // 12, month_index % 12 + 1
    cutoff = now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))
    deals = call('crm.deal.list', {
        'filter': {'=COMPANY_ID': company_id},
        'select': ['ID','COMPANY_ID','ASSIGNED_BY_ID','DATE_CREATE','MOVED_TIME','STAGE_ID',
                   'STAGE_SEMANTIC_ID','CLOSED',PRODUCT_FIELD],
    })
    if not isinstance(deals, list) or not deals or len(deals) >= 50:
        return False
    if any(int(d['COMPANY_ID']) != company_id or instant(d['DATE_CREATE']) >= cutoff for d in deals):
        return False
    closed = [d for d in deals if d['CLOSED'] == 'Y' and d['STAGE_SEMANTIC_ID'] in ('S','F')]
    if not closed or any(d['CLOSED'] != 'Y' and int(d['ASSIGNED_BY_ID']) != OWNER for d in deals):
        return False
    last = max(closed, key=lambda d: (instant(d['MOVED_TIME']), int(d['ID'])))
    if (int(last['ID']) != job['deal_id'] or int(last['ASSIGNED_BY_ID']) != OWNER
            or PRODUCTS.get(str(last.get(PRODUCT_FIELD))) != job['product']
            or last['STAGE_SEMANTIC_ID'] != job['outcome']
            or instant(last['MOVED_TIME']) >= cutoff):
        return False
    hist = call('crm.stagehistory.list', {'entityTypeId': 2, 'filter': {'OWNER_ID': job['deal_id']},
                                        'order': {'ID': 'DESC'}, 'select': ['STAGE_ID','CREATED_TIME']})
    items = hist['items']
    if not items or items[0]['STAGE_ID'] != last['STAGE_ID'] or instant(items[0]['CREATED_TIME']) >= cutoff:
        return False
    for deal in deals:
        did = int(deal['ID'])
        comments = call('crm.timeline.comment.list', {
            'filter': {'ENTITY_TYPE': 'deal', 'ENTITY_ID': did},
            'order': {'CREATED': 'DESC', 'ID': 'DESC'}, 'select': ['CREATED','ENTITY_ID','ENTITY_TYPE'],
        })
        if not isinstance(comments, list):
            return False
        dates = [instant(r['CREATED']) for r in comments]
        if (dates != sorted(dates, reverse=True)
                or any(r.get('ENTITY_TYPE') != 'deal' or int(r['ENTITY_ID']) != did for r in comments)
                or any(date >= cutoff for date in dates)):
            return False
        calls = call('crm.activity.list', {
            'filter': {'BINDINGS': [{'OWNER_TYPE_ID': 2, 'OWNER_ID': did}],
                       'TYPE_ID': 2, 'COMPLETED': 'Y', '>=START_TIME': cutoff.isoformat(),
                       '<=START_TIME': now.isoformat()},
            'select': ['ID'],
        })
        if calls != []:
            return False
    return True


def load_broker(state, store, signing, encryption):
    setup_path = state / 'bitrix-followup-pilot.json'
    if not setup_path.is_file():
        return None
    setup = json.loads(setup_path.read_text(encoding='utf-8'))
    if setup.get('schema') != 1 or not 1 <= len(setup['jobs']) <= 5:
        raise ValueError('Invalid follow-up pilot setup')
    account, manager, company = setup['account'], setup['manager'], setup['company']
    if (type(account) is not int or account <= 0 or not re.fullmatch(r'manager_[0-9]+', manager)
            or not isinstance(company, str) or not company):
        raise ValueError('Invalid pilot assignment')
    jobs = {}
    for job in setup['jobs']:
        if (not isinstance(job, dict) or set(job) != {'id','inn','company_id','deal_id','username',
                                                     'peer','company','product','outcome','text'}
                or not re.fullmatch(r'[a-f0-9]{32}', job['id']) or job['id'] in jobs
                or not re.fullmatch(r'(?:[0-9]{10}|[0-9]{12})', job['inn'])
                or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', job['username'])
                or any(type(job[k]) is not int or job[k] <= 0 for k in ('peer','company_id','deal_id'))
                or job['product'] not in {'БГ','Кредит'} or job['outcome'] not in {'S','F'}
                or not 1 <= len(job['company']) <= 200 or not 1 <= len(job['text']) <= 600):
            raise ValueError('Invalid follow-up job')
        jobs[job['id']] = job
    if len({j['peer'] for j in jobs.values()}) != len(jobs) or len({j['inn'] for j in jobs.values()}) != len(jobs):
        raise ValueError('Duplicate follow-up recipient')
    secret = Path(setup['webhook_secret']).resolve()
    claims = state / 'bitrix-followup-claims'
    claims.mkdir(exist_ok=True)

    def check(job):
        try:
            base = webhook_url(windows_protect(secret.read_bytes(), encrypt=False).decode())
            return eligible(lambda m, f: post(base, m, f), job,
                            datetime.now(timezone(timedelta(hours=4))))
        except (OSError, ValueError, KeyError, TypeError):
            return False

    broker = Broker(store, signing, encryption, jobs, claims, check,
                    account=account, manager=manager, company=company)
    if setup.get('daily_auto') is True:
        from daily_center import DailyFollowups
        def call(method, fields):
            base = webhook_url(windows_protect(secret.read_bytes(), encrypt=False).decode())
            return post(base, method, fields)
        broker.daily = DailyFollowups(call, claims, jobs)
    return broker
