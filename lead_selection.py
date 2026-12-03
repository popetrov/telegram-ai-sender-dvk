"""Select dormant leads using the main CRM comment for product context."""

from collections import Counter
import logging
from time import monotonic
import re
import uuid

from daily_selection import FIELD, USERNAME, INN, cutoff, draft, instant, pages

INN_FIELD = 'UF_CRM_1635846289'
FIELDS = ['ID', 'TITLE', 'ASSIGNED_BY_ID', 'STATUS_SEMANTIC_ID',
          'DATE_CREATE', 'COMPANY_ID', 'STATUS_ID', 'COMMENTS', FIELD, INN_FIELD]


LIST_FIELDS = [field for field in FIELDS if field != 'COMMENTS']


def product_from_comment(comment):
    text = re.sub(r'<[^>]+>', ' ', str(comment or ''))
    mentions = list(re.finditer(
        r'\bбг\b|банковск\w*\s+гарант\w*|кредит\w*|финансирован\w*', text, re.I))
    if not mentions:
        return None
    # CRM notes are normally maintained with the newest note first.
    first = mentions[0].group().lower()
    return 'БГ' if first == 'бг' or first.startswith('банковск') else 'Кредит'


def select_lead(call, card, now, owner, first_name):
    from ofp_warmup import excluded
    if excluded(call, card, int(card.get('COMPANY_ID') or 0)):
        return 'OFP excluded', None
    if int(card.get('ASSIGNED_BY_ID') or 0) != owner:
        return 'owner changed', None
    from warmup_contacts import BAD_LEAD, TRASH_DEAL, recent_contact, related
    if card.get('STATUS_ID') == BAD_LEAD:
        return 'low-quality lead', None
    username = str(card.get(FIELD) or '').strip().lstrip('@')
    inn = str(card.get(INN_FIELD) or '').strip()
    if not USERNAME.fullmatch(username) or not INN.fullmatch(inn):
        return 'lead missing contact', None
    if instant(card['DATE_CREATE']) >= cutoff(now):
        return 'lead created recently', None
    identifier = int(card['ID'])
    leads, companies, deals = related(call, lead_id=identifier, company_id=int(card.get('COMPANY_ID') or 0))
    if any(int(row.get('CATEGORY_ID') or 0) == 0 and row.get('STAGE_ID') == TRASH_DEAL for row in deals):
        return 'OP trash', None
    reason = recent_contact(call, now, leads, companies, deals)
    if reason:
        return reason, None
    if 'COMMENTS' in card:
        comment = card['COMMENTS']
    else:
        details = call('crm.lead.list', {
            'filter': {'=ID': identifier, '=ASSIGNED_BY_ID': owner},
            'select': ['ID', 'COMMENTS'],
        })
        if not isinstance(details, list):
            raise ValueError('Lead comment read returned an invalid result')
        if len(details) != 1 or int(details[0]['ID']) != identifier:
            return 'lead changed during comment read', None
        comment = details[0].get('COMMENTS')
    product = product_from_comment(comment)
    if product:
        text = draft(product, 'F', first_name)
    else:
        text = (f'Здравствуйте! {first_name}, ДВК Финанс. '
                'Подскажите, актуально ли сейчас финансирование или банковская гарантия '
                'для вашей компании?')
    key = uuid.uuid5(uuid.NAMESPACE_URL, f'dvk/bitrix-followup/lead/{identifier}').hex
    return 'lead prepared', dict(id=key, inn=inn, lead_id=identifier, company_id=0,
                                deal_id=0, company=card['TITLE'], product=product or 'Кредит',
                                outcome='F', username=username, text=text)


def lead_pages(call, owner):
    cursor = 0
    for _ in range(1000):
        rows = call('crm.lead.list', {
            'filter': {'=ASSIGNED_BY_ID': owner, '!' + FIELD: False, '>ID': cursor},
            'select': LIST_FIELDS, 'order': {'ID': 'ASC'}, 'start': 0,
        })
        if not isinstance(rows, list):
            raise ValueError('Invalid lead page')
        for card in rows:
            identifier = int(card['ID'])
            if identifier <= cursor:
                raise ValueError('Lead pagination did not advance')
            cursor = identifier
            yield card
        if len(rows) < 50:
            return
    raise ValueError('Lead scan exceeded its safety limit')


def select_leads(call, now, claimed, owner, first_name):
    from warmup_contacts import IncompleteContactHistory
    jobs, reasons = [], Counter()
    cards = lead_pages(call, owner)
    started = monotonic()
    for index, card in enumerate(cards, 1):
        if index % 50 == 0:
            logging.getLogger(__name__).info(
                'Warm-up scan owner=%s type=lead processed=%s elapsed_s=%.0f',
                owner, index - 1, monotonic() - started)
        try:
            reason, job = select_lead(call, card, now, owner, first_name)
        except IncompleteContactHistory:
            reason, job = 'contact history incomplete', None
        reasons[reason] += 1
        if job and job['id'] not in claimed:
            jobs.append(job)
    return jobs, reasons
