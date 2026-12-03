"""Determine the actual CRM contact history of linked warm-up cards."""

from daily_selection import PRODUCT_FIELD, cutoff, instant, pages, read_activity

class IncompleteContactHistory(ValueError):
    pass


POLICY = 'actual-contact-v1'
BAD_LEAD = 'UC_4WTCIG'
TRASH_DEAL = 'UC_J3R27E'
FIELDS = ['ID', 'COMPANY_ID', 'LEAD_ID', 'CATEGORY_ID', 'STAGE_ID',
          'STAGE_SEMANTIC_ID', 'MOVED_TIME', PRODUCT_FIELD]


def related(call, *, lead_id=0, company_id=0):
    leads = {lead_id} if lead_id else set()
    companies = {company_id} if company_id else set()
    deals = {}
    seen_leads, seen_companies = set(), set()
    while leads - seen_leads or companies - seen_companies:
        for identifier in sorted(companies - seen_companies):
            seen_companies.add(identifier)
            leads.update(int(row['ID']) for row in pages(
                call, 'crm.lead.list', {'=COMPANY_ID': identifier}, ['ID']))
            for row in pages(call, 'crm.deal.list', {'=COMPANY_ID': identifier}, FIELDS):
                deals[int(row['ID'])] = row
        for identifier in sorted(leads - seen_leads):
            seen_leads.add(identifier)
            for row in pages(call, 'crm.deal.list', {'=LEAD_ID': identifier}, FIELDS):
                deals[int(row['ID'])] = row
        for row in deals.values():
            if int(row.get('LEAD_ID') or 0):
                leads.add(int(row['LEAD_ID']))
            if int(row.get('COMPANY_ID') or 0):
                companies.add(int(row['COMPANY_ID']))
        if len(leads) + len(companies) + len(deals) > 250:
            raise IncompleteContactHistory('CRM contact relation set is too large to verify')
    return leads, companies, list(deals.values())


def customer_activity(activity):
    kind = str(activity.get('TYPE_ID') or '')
    provider = str(activity.get('PROVIDER_ID') or '').upper()
    direction = str(activity.get('DIRECTION') or '')
    completed = activity.get('COMPLETED') == 'Y'
    if kind == '2':
        return completed
    if kind == '4' or provider.startswith(('IMOPENLINES', 'CRM_IMOPENLINES')):
        return direction == '1' or (direction == '2' and completed)
    return False


def recent_contact(call, now, leads, companies, deals):
    since = cutoff(now).isoformat()
    records = (
        [('lead', 1, identifier) for identifier in sorted(leads)]
        + [('company', 4, identifier) for identifier in sorted(companies)]
        + [('deal', 2, int(row['ID'])) for row in deals]
    )
    requests = []
    for entity, entity_id, identifier in records:
        requests.extend([
            ('crm.timeline.comment.list', {
                'filter': {'ENTITY_TYPE': entity, 'ENTITY_ID': identifier},
                'order': {'CREATED': 'DESC', 'ID': 'DESC'},
                'select': ['ENTITY_TYPE', 'ENTITY_ID', 'CREATED'],
            }),
            ('crm.activity.list', {
                'filter': {'BINDINGS': [{'OWNER_TYPE_ID': entity_id, 'OWNER_ID': identifier}],
                           '>=START_TIME': since, '<=START_TIME': now.isoformat()},
                'select': ['ID', 'TYPE_ID', 'PROVIDER_ID', 'COMPLETED', 'DIRECTION'],
                'order': {'ID': 'DESC'},
            }),
        ])
    results = iter(read_activity(call, requests, batch=True))
    for entity, _, identifier in records:
        comments, activities = next(results), next(results)
        if not isinstance(comments, list) or not isinstance(activities, list):
            raise IncompleteContactHistory('CRM contact evidence unavailable')
        if any(row.get('ENTITY_TYPE') != entity or int(row['ENTITY_ID']) != identifier for row in comments):
            raise IncompleteContactHistory('Unexpected CRM timeline entities')
        if any(instant(row['CREATED']) >= cutoff(now) for row in comments):
            return 'recent CRM comment'
        if any(customer_activity(row) for row in activities):
            return 'recent customer activity'
        if len(activities) >= 50:
            raise IncompleteContactHistory('CRM activity response may be incomplete')
    return None


def generic_draft(first_name):
    manager = first_name or 'Ирина'
    return (f'Здравствуйте! {manager}, ДВК Финанс. '
            'Подскажите, актуально ли сейчас финансирование или банковская гарантия для вашей компании?')
