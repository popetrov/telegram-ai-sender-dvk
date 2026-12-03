"""Collect current CRM follow-up candidates without sending or changing CRM."""

from collections import Counter
from datetime import datetime
import json
import logging
from time import monotonic
from calendar import monthrange
import re
import uuid
from urllib.parse import urlencode

from bitrix_followup_crm import FIELD, INN_FIELDS, OWNER, PRODUCT_FIELD, PRODUCTS, instant


DEAL_FIELDS = ['ID', 'COMPANY_ID', 'ASSIGNED_BY_ID', 'DATE_CREATE', 'MOVED_TIME', 'CLOSED',
               'STAGE_ID', 'STAGE_SEMANTIC_ID', PRODUCT_FIELD, 'CATEGORY_ID','LAST_ACTIVITY_TIME']
USERNAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{3,31}')
INN = re.compile(r'[0-9]{10}(?:[0-9]{2})?')


def pages(call, method, filters, fields):
    for start in range(0, 10_000, 50):
        rows = call(method, {'filter': filters, 'select': fields, 'order': {'ID': 'ASC'}, 'start': start})
        if not isinstance(rows, list):
            raise ValueError(f'{method}: expected a list')
        yield from rows
        if len(rows) < 50:
            return
    raise ValueError(f'{method}: exceeded page limit')


def cutoff(now):
    year, month = divmod(now.year * 12 + now.month - 3, 12)
    month += 1
    return now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))


def draft(product, outcome, first_name=None):
    intro = f'Здравствуйте! {first_name}, ДВК Финанс.' if first_name else 'Здравствуйте! Ирина, ДВК Финанс.'
    if product == 'БГ':
        history = ('Ранее мы работали с вами по банковской гарантии.' if outcome == 'S'
                   else 'Ранее с вами обсуждали банковскую гарантию.')
        question = ('Подскажите, есть ли сейчас новый контракт или закупка, где нужна гарантия? '
                    'Если да, пришлите сумму и срок — посмотрю варианты.')
    else:
        history = ('Ранее мы работали с вами по кредиту.' if outcome == 'S'
                   else 'Ранее с вами обсуждали финансирование.')
        question = ('Подскажите, нужно ли сейчас финансирование на оборотку или под новый проект? '
                    'Если актуально, напишите, на какую сумму и срок ориентируетесь.')
    return ' '.join((intro, history, question))


def query_pairs(value, prefix=''):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from query_pairs(item, f'{prefix}[{key}]' if prefix else key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from query_pairs(item, f'{prefix}[{index}]')
    else:
        yield prefix, value


def read_activity(call, requests, *, batch):
    if not batch:
        for method, fields in requests:
            yield call(method, fields)
        return
    for start in range(0, len(requests), 30):
        group = requests[start:start+30]
        commands = {f'q{i}':method+'?'+urlencode(list(query_pairs(fields)))
                    for i,(method,fields) in enumerate(group)}
        result = call('batch', {'halt':0,'cmd':commands})
        rows = result.get('result', {})
        for i,(method,fields) in enumerate(group):
            answer = rows.get(f'q{i}')
            yield answer if isinstance(answer, list) else call(method,fields)


def select_company(call, card, now, owner=None, first_name=None):
    company_id = int(card['ID'])
    if owner is not None:
        from ofp_warmup import excluded
        if excluded(call, card, company_id):
            return 'OFP excluded', None
    username = str(card.get(FIELD) or '').strip().lstrip('@')
    if owner is not None and int(card.get('ASSIGNED_BY_ID') or 0) != owner:
        return 'owner changed', None
    if not USERNAME.fullmatch(username):
        return 'нет username', None
    company_inns = {str(card.get(field) or '').strip() for field in INN_FIELDS} - {''}
    if not company_inns:
        req = pages(call, 'crm.requisite.list', {'ENTITY_TYPE_ID': 4, 'ENTITY_ID': company_id},
                    ['ID', 'ENTITY_ID', 'RQ_INN'])
        company_inns = {str(row.get('RQ_INN') or '').strip()
                        for row in req if int(row['ENTITY_ID']) == company_id} - {''}
    if len(company_inns) != 1 or not INN.fullmatch(next(iter(company_inns))):
        return 'неоднозначный ИНН', None
    inn = next(iter(company_inns))
    if owner is not None:
        from warmup_contacts import TRASH_DEAL, generic_draft, recent_contact, related
        if card.get('DATE_CREATE') and instant(card['DATE_CREATE']) >= cutoff(now):
            return 'company created recently', None
        leads, companies, deals = related(call, company_id=company_id)
        if any(int(row.get('CATEGORY_ID') or 0) == 0 and row.get('STAGE_ID') == TRASH_DEAL for row in deals):
            return 'OP trash', None
        reason = recent_contact(call, now, leads, companies, deals)
        if reason:
            return reason, None
        closed = [row for row in deals if row.get('STAGE_SEMANTIC_ID') in {'S', 'F'}]
        last = max(closed, key=lambda row: (instant(row['MOVED_TIME']), int(row['ID']))) if closed else None
        deal_id = int(last['ID']) if last else 0
        identity = (f'dvk/bitrix-followup/pilot-2026-11/{OWNER}/{deal_id}' if deal_id
                    else f'dvk/bitrix-followup/company/{company_id}')
        product = PRODUCTS.get(str(last.get(PRODUCT_FIELD))) if last else None
        outcome = last['STAGE_SEMANTIC_ID'] if last else 'F'
        return 'prepared', dict(id=uuid.uuid5(uuid.NAMESPACE_URL, identity).hex,
                                inn=inn, company_id=company_id, company=card['TITLE'],
                                deal_id=deal_id, product=product or 'Кредит', outcome=outcome,
                                username=username, text=draft(product, outcome, first_name) if product
                                else generic_draft(first_name))
    deals = list(pages(call, 'crm.deal.list', {'=COMPANY_ID': company_id}, DEAL_FIELDS))
    if not deals or any(int(deal['COMPANY_ID']) != company_id for deal in deals):
        return 'сделки не подтверждены', None
    if owner is not None:
        if any(int(d['CATEGORY_ID']) == 0 and d['STAGE_ID'] == 'UC_J3R27E' for d in deals):
            return 'OP trash', None
        deals = [d for d in deals if int(d['CATEGORY_ID']) != 0]
        if not deals:
            return 'no eligible pipeline', None
    boundary = cutoff(now)
    if owner is not None and any(d.get(k) and instant(d[k]) >= boundary for d in deals for k in ('MOVED_TIME','LAST_ACTIVITY_TIME')):
        return 'recent activity', None
    if any(instant(deal['DATE_CREATE']) >= boundary for deal in deals):
        return 'новая сделка', None
    closed = [deal for deal in deals if deal['CLOSED'] == 'Y' and deal['STAGE_SEMANTIC_ID'] in ('S', 'F')]
    if not closed or (owner is None and any(deal['CLOSED'] != 'Y' and int(deal['ASSIGNED_BY_ID']) != OWNER for deal in deals)):
        return 'нет подходящей завершённой сделки', None
    last = max(closed, key=lambda deal: (instant(deal['MOVED_TIME']), int(deal['ID'])))
    product = PRODUCTS.get(str(last.get(PRODUCT_FIELD)))
    if not product or (owner is None and int(last['ASSIGNED_BY_ID']) != OWNER) or instant(last['MOVED_TIME']) >= boundary:
        return 'последняя сделка не подходит', None
    deal_id = int(last['ID'])
    history = call('crm.stagehistory.list', {'entityTypeId': 2, 'filter': {'OWNER_ID': deal_id},
                                           'order': {'ID': 'DESC'}, 'select': ['STAGE_ID', 'CREATED_TIME']})
    items = history['items']
    if not items or items[0]['STAGE_ID'] != last['STAGE_ID'] or instant(items[0]['CREATED_TIME']) >= boundary:
        return 'не подтверждена давность завершения', None
    requests = []
    for deal in deals:
        identifier = int(deal['ID'])
        requests.extend([
            ('crm.timeline.comment.list', {'filter': {'ENTITY_TYPE': 'deal', 'ENTITY_ID': identifier},
             'order': {'CREATED': 'DESC', 'ID': 'DESC'}, 'select': ['ENTITY_TYPE','ENTITY_ID','CREATED']}),
            ('crm.activity.list', {'filter': {'BINDINGS': [{'OWNER_TYPE_ID': 2, 'OWNER_ID': identifier}],
             **({'TYPE_ID': 2} if owner is None else {}), 'COMPLETED': 'Y',
             '>=START_TIME': boundary.isoformat(), '<=START_TIME': now.isoformat()}, 'select': ['ID']}),
        ])
    results = iter(read_activity(call, requests, batch=owner is not None))
    for deal in deals:
        identifier = int(deal['ID'])
        comments, calls = next(results), next(results)
        if not isinstance(comments, list):
            return 'comments unavailable', None
        dates = [instant(row['CREATED']) for row in comments]
        if (dates != sorted(dates, reverse=True)
                or any(row['ENTITY_TYPE'] != 'deal' or int(row['ENTITY_ID']) != identifier for row in comments)):
            return 'comments not confirmed', None
        if dates and dates[0] >= boundary:
            return 'recent comment', None
        if calls != []:
            return 'recent completed activity or unavailable', None
    outcome = last['STAGE_SEMANTIC_ID']
    # Match the pilot's existing claim identifiers for previously selected deals.
    identifier = uuid.uuid5(uuid.NAMESPACE_URL, f'dvk/bitrix-followup/pilot-2026-11/{OWNER}/{deal_id}').hex
    return 'подготовлено', dict(id=identifier, inn=inn, company_id=company_id, company=card['TITLE'],
                              deal_id=deal_id, product=product, outcome=outcome, username=username,
                              text=draft(product, outcome, first_name))


def reuse_recent_reads(call):
    """Reuse only identical reads within one preparation pass."""
    cached = {}
    methods = {'crm.lead.list', 'crm.deal.list', 'crm.requisite.list', 'batch'}

    def read(method, fields):
        if method not in methods:
            return call(method, fields)
        signature = (method, json.dumps(fields, sort_keys=True, separators=(',', ':')))
        current = monotonic()
        entry = cached.get(signature)
        if entry is not None and current - entry[0] <= 120:
            return entry[1]
        result = call(method, fields)
        if len(cached) >= 4096:
            cached.clear()
        cached[signature] = (monotonic(), result)
        return result

    return read


def select_daily(call, now: datetime, claimed, owner=None, first_name=None):
    if owner is not None:
        call = reuse_recent_reads(call)
        cards = pages(call, 'crm.company.list', {'=ASSIGNED_BY_ID':owner,'!'+FIELD:False},
                      ['ID','TITLE','ASSIGNED_BY_ID','DATE_CREATE',FIELD,*INN_FIELDS])
        reasons, candidates = Counter(), []
        from warmup_contacts import IncompleteContactHistory
        company_contacts = set()
        started = monotonic()
        for index, card in enumerate(cards, 1):
            if index % 50 == 0:
                logging.getLogger(__name__).info(
                    'Warm-up scan owner=%s type=company processed=%s elapsed_s=%.0f',
                    owner, index - 1, monotonic() - started)
            try:
                reason, job = select_company(call, card, now, owner, first_name)
            except IncompleteContactHistory:
                reason, job = 'contact history incomplete', None
            if job:
                company_contacts.add((job['inn'], job['username'].casefold()))
            if job and job['id'] not in claimed:
                candidates.append(job)
            reasons[reason] += 1
        from lead_selection import select_leads
        leads, lead_reasons = select_leads(call, now, claimed, owner, first_name)
        reasons.update(lead_reasons)
        company_inns = {inn for inn, username in company_contacts}
        company_handles = {username for inn, username in company_contacts}
        candidates.extend(job for job in leads if job['inn'] not in company_inns
                          and job['username'].casefold() not in company_handles)
        inns = Counter(job['inn'] for job in candidates)
        handles = Counter(job['username'].casefold() for job in candidates)
        return [job for job in candidates if inns[job['inn']]==1 and handles[job['username'].casefold()]==1], reasons
    owned = list(pages(call, 'crm.deal.list', {'=ASSIGNED_BY_ID': OWNER}, ['ID', 'COMPANY_ID', 'ASSIGNED_BY_ID']))
    if any(int(row['ASSIGNED_BY_ID']) != OWNER for row in owned):
        raise ValueError('Bitrix returned deals outside the assigned manager')
    ids = sorted({int(row['COMPANY_ID']) for row in owned if int(row.get('COMPANY_ID') or 0) > 0})
    reasons, candidates = Counter(), []
    for start in range(0, len(ids), 40):
        batch = set(ids[start:start+40])
        cards = list(pages(call, 'crm.company.list', {'@ID': sorted(batch)}, ['ID', 'TITLE', FIELD, *INN_FIELDS]))
        if any(int(card['ID']) not in batch for card in cards):
            raise ValueError('Bitrix returned an unrelated company')
        for card in cards:
            reason, job = select_company(call, card, now)
            if job and job['id'] in claimed:
                reason, job = 'ранее обработано', None
            reasons[reason] += 1
            if job:
                candidates.append(job)
    conflicts = Counter(row['inn'] for row in candidates)
    users = Counter(row['username'].casefold() for row in candidates)
    unambiguous = [row for row in candidates if conflicts[row['inn']] == 1 and users[row['username'].casefold()] == 1]
    reasons['конфликт компании или username'] += len(candidates) - len(unambiguous)
    return unambiguous, reasons
