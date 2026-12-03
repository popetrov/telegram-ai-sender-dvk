"""Match a Bitrix24 lead by INN and prepare an activity for its current owner."""

from datetime import datetime
import re

INN = re.compile(r'(?:[0-9]{10}|[0-9]{12})')
CUSTOM_FIELD = re.compile(r'UF_CRM_[A-Z0-9_]+')


def find_dialogue_inn(db, thread):
    """Resolve the client through the confirmed outbound message that anchored the dialogue."""
    if thread.get('anchor_kind', 'outgoing') != 'outgoing':
        raise ValueError('Для входящего диалога нужно подтвердить связь с клиентом.')
    rows = db.execute('''
        SELECT DISTINCT c.inn FROM clients c
        JOIN messages m ON m.client_id=c.id
        WHERE c.manager_id=? AND c.telegram_id=? AND c.product=?
            AND m.status='sent' AND m.telegram_message_id=?
    ''', (thread['manager_id'], thread['peer_id'], thread['product'],
          thread['first_message_id'])).fetchall()
    if len(rows) != 1 or not isinstance(rows[0][0], str) or not INN.fullmatch(rows[0][0]):
        raise ValueError('У исходной отправки нет единственного подтверждённого ИНН.')
    return rows[0][0]


def _positive_id(value):
    if isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,17}', value):
        value = int(value)
    if type(value) is not int or not 0 < value < 10**18:
        raise ValueError('Ожидался числовой идентификатор Битрикс24.')
    return value


def _validate_match_fields(inn, inn_field):
    if not isinstance(inn, str) or not INN.fullmatch(inn):
        raise ValueError('Для поиска нужен ИНН из карточки клиента.')
    if not isinstance(inn_field, str) or not CUSTOM_FIELD.fullmatch(inn_field):
        raise ValueError('Укажите код поля ИНН в карточке лида Битрикс24.')


async def discover_inn_field(call):
    """Identify the portal's INN field during setup without changing any card."""
    result = await call('crm.item.fields', {'entityTypeId': 1, 'useOriginalUfNames': 'Y'})
    fields = result.get('fields') if isinstance(result, dict) else None
    if not isinstance(fields, dict):
        raise ValueError('Битрикс24 не вернул описание полей лида.')
    matches = [
        code for code, metadata in fields.items()
        if CUSTOM_FIELD.fullmatch(code) and isinstance(metadata, dict)
        and str(metadata.get('title')).strip().casefold() == 'инн'
    ]
    if len(matches) != 1 or fields[matches[0]].get('isMultiple') is not False:
        raise ValueError('Нужно подтвердить код единственного поля ИНН для лида.')
    return matches[0]


async def find_open_lead(call, *, inn, inn_field):
    """Return an ID only when the CRM returns exactly one verified open match."""
    _validate_match_fields(inn, inn_field)
    leads = await call('crm.lead.list', {
        'filter': {'=' + inn_field: inn, '=STATUS_SEMANTIC_ID': 'P'},
        'select': ['ID', inn_field, 'STATUS_SEMANTIC_ID'],
        'start': 0,
    })
    if not isinstance(leads, list):
        raise ValueError('Битрикс24 вернул неожиданный результат поиска.')
    if not leads:
        raise ValueError('По ИНН не найдено ни одного лида в работе.')
    # Bitrix24 uses fixed 50-result pages. Two matches already require review.
    if len(leads) != 1:
        raise ValueError('По ИНН найдено несколько лидов в работе.')
    lead = leads[0]
    if (not isinstance(lead, dict) or str(lead.get(inn_field)).strip() != inn
            or lead.get('STATUS_SEMANTIC_ID') != 'P'):
        raise ValueError('Найденный лид не прошёл проверку ИНН и стадии.')
    return _positive_id(lead.get('ID'))


async def resolve_open_lead(call, *, inn, inn_field):
    lead_id = await find_open_lead(call, inn=inn, inn_field=inn_field)
    lead = await call('crm.lead.get', {'id': lead_id})
    if not isinstance(lead, dict) or _positive_id(lead.get('ID')) != lead_id:
        raise ValueError('Битрикс24 вернул другой лид.')
    if lead.get('STATUS_SEMANTIC_ID') != 'P':
        raise ValueError('Для дела нужен лид в работе.')
    if str(lead.get(inn_field)).strip() != inn:
        raise ValueError('ИНН лида изменился после поиска.')
    return lead_id, _positive_id(lead.get('ASSIGNED_BY_ID'))


async def prepare_activity(call, *, inn, inn_field, signal, detail, deadline, event_key):
    """Resolve the live lead owner and prepare a request without writing to CRM.

    call(method, params) returns the REST result or raises on an API error.
    event_key is the stable, opaque delivery key from the durable queue.
    """
    if not isinstance(deadline, datetime) or deadline.utcoffset() is None:
        raise ValueError('Для срока дела нужен часовой пояс.')
    if not isinstance(event_key, str) or not re.fullmatch(r'[a-f0-9]{32,64}', event_key):
        raise ValueError('Некорректный ключ сигнала.')
    if not isinstance(signal, str) or not signal.strip() or len(signal) > 100:
        raise ValueError('Некорректный заголовок сигнала.')
    if not isinstance(detail, str) or not detail.strip() or len(detail) > 3000:
        raise ValueError('Некорректное описание сигнала.')

    lead_id, responsible_id = await resolve_open_lead(call, inn=inn, inn_field=inn_field)
    plain_detail = detail.strip().replace('[', '［').replace(']', '］')
    return {
        'ownerTypeId': 1,
        'ownerId': lead_id,
        'responsibleId': responsible_id,
        'deadline': deadline.isoformat(timespec='seconds'),
        'title': 'Telegram · ' + ' '.join(signal.split()),
        'description': f'{plain_detail}\n\nКод сигнала DVK-{event_key}',
    }


async def create_activity(call, fields):
    """Submit once. A missing response requires reconciliation before retry."""
    result = await call('crm.activity.todo.add', fields)
    if not isinstance(result, dict):
        raise ValueError('Битрикс24 не подтвердил идентификатор дела.')
    return _positive_id(result.get('id'))
