"""Local setup and portal checks for the DVK Finance CRM pilot."""

import argparse
import asyncio
import ctypes
from functools import lru_cache
from itertools import cycle
import os
import socket
from time import monotonic
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bitrix_lead_activity import create_activity, prepare_activity


PORTAL = 'dvkfinance.bitrix24.ru'
WEBHOOK = re.compile(rf'https://{re.escape(PORTAL)}/rest/[1-9][0-9]*/[a-zA-Z0-9_-]+/?')
GENERATOR_PATH = re.compile(r'(/rest/[1-9][0-9]*/[a-zA-Z0-9_-]+/)[a-zA-Z0-9_.]+\.json')
STATE = Path(__file__).resolve().parent.parent / 'data'
SECRET = STATE / 'bitrix-webhook.dpapi'
TEST_STATE = STATE / 'bitrix-test-163777.json'
NOTIFY_STATE = STATE / 'bitrix-test-163777-notify.json'
LEAD_ID = 163777
OWNER_ID = 1479
INN = '7811580651'
INN_FIELD = 'UF_CRM_1635846289'
TITLE = 'Тест связи Telegram → Битрикс'
EVENT_KEY = 'b17a0000000000000000000000163777'


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.c_void_p)]


def windows_protect(data, *, encrypt):
    source = ctypes.create_string_buffer(data)
    blob = Blob(len(data), ctypes.cast(source, ctypes.c_void_p))
    output = Blob()
    crypto = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    operation = crypto.CryptProtectData if encrypt else crypto.CryptUnprotectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                          ctypes.POINTER(Blob)]
    operation.restype = wintypes.BOOL
    if not operation(ctypes.byref(blob), None, None, None, None, 1, ctypes.byref(output)):
        raise OSError('Windows не смог обработать секрет для текущего пользователя.')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel.LocalFree(output.data)


def webhook_url(value):
    value = value.strip()
    try:
        parts = urlsplit(value)
        match = GENERATOR_PATH.fullmatch(parts.path)
        if parts.scheme == 'https' and parts.netloc == PORTAL and match and not parts.fragment:
            value = f'https://{PORTAL}{match[1]}'
    except ValueError:
        pass
    if not WEBHOOK.fullmatch(value):
        raise ValueError('Вставь ссылку вебхука с портала ДВК Финанс.')
    return value.rstrip('/') + '/'


def setup():
    import tkinter as tk
    from tkinter import messagebox

    window = tk.Tk()
    window.title('Подключение Битрикс24 · вставка из буфера')
    window.resizable(False, False)
    tk.Label(window, text='Вставь новую ссылку вебхука №107.\n'
             'Можно копировать и из «Вебхук для вызова REST API», и из «URL».\n'
             'Windows сохранит её в зашифрованном виде.',
             justify='left', padx=18, pady=12).pack()
    entry = tk.Entry(window, width=60, show='*')
    entry.pack(padx=18)
    entry.focus_set()
    status = tk.StringVar(value='')
    tk.Label(window, textvariable=status, padx=18).pack()

    def paste():
        try:
            value = webhook_url(window.clipboard_get())
        except (tk.TclError, ValueError):
            status.set('В буфере нет ссылки вебхука ДВК Финанс.')
            return
        entry.delete(0, tk.END)
        entry.insert(0, value)
        status.set('Ссылка вставлена. Нажми «Подключить».')

    def save():
        if not entry.get().strip():
            status.set('Поле пустое. Нажми «Вставить из буфера».')
            return
        try:
            value = webhook_url(entry.get())
            encrypted = windows_protect(value.encode(), encrypt=True)
            STATE.mkdir(exist_ok=True)
            temporary = SECRET.with_suffix('.tmp')
            temporary.write_bytes(encrypted)
            temporary.replace(SECRET)
        except (OSError, ValueError) as exc:
            messagebox.showerror('Подключение Битрикс24', str(exc), parent=window)
            return
        entry.delete(0, tk.END)
        window.destroy()

    buttons = tk.Frame(window)
    buttons.pack(pady=12)
    tk.Button(buttons, text='Вставить из буфера', command=paste, padx=14).pack(side='left', padx=5)
    tk.Button(buttons, text='Подключить', command=save, padx=14).pack(side='left', padx=5)
    window.bind('<Return>', lambda _event: save())
    window.attributes('-topmost', True)
    window.after(1500, lambda: window.attributes('-topmost', False))
    window.mainloop()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BitrixReadUnavailable(ValueError):
    pass


READ_METHODS = {
    'crm.company.get', 'crm.company.list', 'crm.lead.get', 'crm.lead.list',
    'crm.deal.list', 'crm.requisite.list', 'crm.timeline.comment.list',
    'crm.activity.list', 'crm.stagehistory.list',
}
TEMPORARY_ERRORS = {'QUERY_LIMIT_EXCEEDED', 'OPERATION_TIME_LIMIT', 'TOO_MANY_REQUESTS',
                    'INTERNAL_SERVER_ERROR', 'SERVICE_UNAVAILABLE'}


def post(base, method, fields, *, timeout=20):
    commands = fields.get('cmd') if method == 'batch' else None
    read_only = method in READ_METHODS or (
        isinstance(commands, dict) and commands
        and all(isinstance(command, str) and command.split('?', 1)[0] in READ_METHODS
                for command in commands.values())
    )
    if not read_only:
        return post_once(base, method, fields, timeout=timeout)
    from time import sleep
    for delay in (0, 1, 4):
        if delay:
            sleep(delay)
        try:
            return post_once(base, method, fields, timeout=timeout)
        except BitrixReadUnavailable:
            if delay == 4:
                raise


@lru_cache(maxsize=1)
def _bound_bitrix_client(address):
    import httpx
    return httpx.Client(
        transport=httpx.HTTPTransport(local_address=address, trust_env=False),
        trust_env=False,
    )


@lru_cache(maxsize=1)
def _bitrix_endpoints(_minute):
    # Use the portal's own DNS pool and keep the original hostname for TLS.
    try:
        records = socket.getaddrinfo(PORTAL, 443, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        records = ()
    return cycle(tuple(dict.fromkeys(record[4][0] for record in records)) or (PORTAL,))


def _read_bound_response(base, method, fields, timeout, address):
    import httpx

    url = httpx.URL(base + method)
    if url.host != PORTAL or url.scheme != 'https':
        raise ValueError('Unexpected Bitrix portal')
    try:
        endpoint = next(_bitrix_endpoints(int(monotonic() // 60)))
        with _bound_bitrix_client(address).stream(
            'POST', url.copy_with(host=endpoint), json=fields,
            headers={'Accept': 'application/json', 'Host': PORTAL},
            extensions={'sni_hostname': PORTAL}, timeout=timeout,
        ) as response:
            if 300 <= response.status_code < 400:
                raise ValueError('Unexpected Bitrix redirect')
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                body.extend(chunk)
                if len(body) > 2_000_000:
                    raise BitrixReadUnavailable(f'Bitrix response too large: {method}')
            return bytes(body)
    except httpx.TransportError as exc:
        raise BitrixReadUnavailable(f'Bitrix transport: {method}, {type(exc).__name__}') from None


def post_once(base, method, fields, *, timeout=20):
    address = os.environ.get('DVK_BITRIX_LOCAL_ADDRESS')
    if address:
        try:
            payload = json.loads(_read_bound_response(base, method, fields, timeout, address))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise BitrixReadUnavailable(f'Bitrix response: {method}, {type(exc).__name__}') from None
    else:
        payload = _read_default_response(base, method, fields, timeout)
    return _bitrix_result(payload, method)


def _read_default_response(base, method, fields, timeout):
    request = Request(base + method, data=json.dumps(fields).encode(),
                      headers={'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        try:
            with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
                body = response.read(2_000_000)
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                raise ValueError('Битрикс24 вернул перенаправление.') from None
            with exc:
                body = exc.read(2_000_000)
        payload = json.loads(body)
    except (URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError):
        raise BitrixReadUnavailable('Не удалось получить ответ API Битрикс24.') from None
    return payload


def _bitrix_result(payload, method):
    if isinstance(payload, dict) and 'result' in payload and 'error' not in payload:
        return payload['result']
    error = payload.get('error') if isinstance(payload, dict) else None
    if not isinstance(error, str) or not re.fullmatch(r'[A-Za-z0-9_]{1,64}', error):
        error = 'UNEXPECTED_RESPONSE'
    if error in TEMPORARY_ERRORS:
        raise BitrixReadUnavailable(f'Bitrix temporary response: {method}, {error}')
    raise ValueError(f'Битрикс24, {method}: {error}')


async def verify_activity(call, activity_id):
    activity = await call('crm.activity.get', {'id': activity_id})
    expected = {'ID': str(activity_id), 'OWNER_ID': str(LEAD_ID), 'OWNER_TYPE_ID': '1',
                'RESPONSIBLE_ID': str(OWNER_ID)}
    if (not isinstance(activity, dict)
            or any(str(activity.get(key)) != value for key, value in expected.items())
            or activity.get('SUBJECT') != TITLE
            or EVENT_KEY not in str(activity.get('DESCRIPTION'))):
        raise ValueError('Битрикс24 вернул дело с другими реквизитами.')
    print(f'Дело №{activity_id} проверено в лиде №{LEAD_ID}, ответственный №{OWNER_ID}.')


async def recover_activity(call):
    activities = await call('crm.activity.list', {
        'filter': {'=OWNER_ID': LEAD_ID, '=OWNER_TYPE_ID': 1, '=SUBJECT': TITLE,
                   '%DESCRIPTION': EVENT_KEY},
        'select': ['ID', 'DESCRIPTION'],
    })
    if (not isinstance(activities, list) or len(activities) != 1
            or not isinstance(activities[0], dict)
            or EVENT_KEY not in str(activities[0].get('DESCRIPTION'))):
        raise ValueError('Тест уже запускался. Однозначного подтверждения дела пока нет.')
    activity_id = str(activities[0].get('ID'))
    if not re.fullmatch(r'[1-9][0-9]{0,17}', activity_id):
        raise ValueError('Битрикс24 не вернул корректный номер тестового дела.')
    return int(activity_id)


def record_activity(activity_id):
    temporary = TEST_STATE.with_suffix('.tmp')
    temporary.write_text(json.dumps({'activity_id': activity_id}), encoding='utf-8')
    temporary.replace(TEST_STATE)


async def notify_test(call):
    lead = await call('crm.lead.get', {'id': LEAD_ID})
    if (not isinstance(lead, dict) or str(lead.get('ID')) != str(LEAD_ID)
            or str(lead.get(INN_FIELD)) != INN or lead.get('STATUS_SEMANTIC_ID') != 'P'
            or str(lead.get('ASSIGNED_BY_ID')) != str(OWNER_ID)):
        raise ValueError('Карточка или ответственный изменились до уведомления.')
    try:
        with NOTIFY_STATE.open('x', encoding='utf-8') as state:
            json.dump({'status': 'pending'}, state)
    except FileExistsError:
        existing = json.loads(NOTIFY_STATE.read_text(encoding='utf-8'))
        notification_id = existing.get('notification_id')
        if type(notification_id) is not int or notification_id <= 0:
            raise ValueError('Уведомление уже запрашивалось. Повтор остановлен.') from None
        print(f'Уведомление №{notification_id} уже создано для сотрудника №{OWNER_ID}.')
        return
    notification_id = await call('im.notify.personal.add', {'USER_ID': OWNER_ID, 'MESSAGE': TITLE})
    if type(notification_id) is not int or notification_id <= 0:
        raise ValueError('Битрикс24 не подтвердил создание уведомления.')
    temporary = NOTIFY_STATE.with_suffix('.tmp')
    temporary.write_text(json.dumps({'notification_id': notification_id}), encoding='utf-8')
    temporary.replace(NOTIFY_STATE)
    print(f'Уведомление №{notification_id} создано для сотрудника №{OWNER_ID}.')


async def run(base, *, write_test, notify=False):
    async def call(method, fields):
        return await asyncio.to_thread(post, base, method, fields)

    scopes = await call('scope', {})
    if not isinstance(scopes, list) or not {'crm', 'im'}.issubset(scopes):
        raise ValueError('У вебхука должны быть права CRM и Чат и уведомления.')
    fields = await prepare_activity(
        call, inn=INN, inn_field=INN_FIELD, signal='Тест связи', detail='Проверка интеграции.',
        deadline=datetime.now(timezone.utc) + timedelta(hours=1), event_key=EVENT_KEY,
    )
    if fields['ownerId'] != LEAD_ID or fields['responsibleId'] != OWNER_ID:
        raise ValueError('Лид или ответственный изменились. Тест остановлен.')
    print(f'CRM и уведомления доступны. ИНН ведёт к лиду №{LEAD_ID}, ответственный №{OWNER_ID}.')
    if not write_test:
        return
    fields['title'] = TITLE
    try:
        with TEST_STATE.open('x', encoding='utf-8') as state:
            json.dump({'status': 'pending'}, state)
    except FileExistsError:
        record = json.loads(TEST_STATE.read_text(encoding='utf-8'))
        activity_id = record.get('activity_id')
        if type(activity_id) is not int:
            activity_id = await recover_activity(call)
            await verify_activity(call, activity_id)
            record_activity(activity_id)
        else:
            await verify_activity(call, activity_id)
    else:
        activity_id = await create_activity(call, fields)
        record_activity(activity_id)
        await verify_activity(call, activity_id)
    if notify:
        await notify_test(call)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('setup', 'check', 'test', 'test-and-notify'))
    action = parser.parse_args().action
    try:
        if action == 'setup':
            setup()
        else:
            if not SECRET.is_file():
                raise ValueError('Ссылка вебхука ещё не подключена.')
            base = webhook_url(windows_protect(SECRET.read_bytes(), encrypt=False).decode())
            asyncio.run(run(base, write_test=action != 'check', notify=action == 'test-and-notify'))
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
