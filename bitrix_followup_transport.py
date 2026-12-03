"""Addressed, encrypted pull and single-use CRM dispatch permits for the pilot."""

import asyncio
import base64
import io
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from access_lease import canonical
from sync_protocol import MAX_PACKET, b64, decrypt, encrypt, event_digest, public_text


REQUEST = 'DVK_BITRIX_FOLLOWUP_V1'
RESPONSE = 'DVK_BITRIX_FOLLOWUP_RESULT_V1'
log = logging.getLogger(__name__)


def contact_allowed(job):
    username = str(job.get('username') or '').strip().lstrip('@').casefold()
    from ofp_warmup import blocked
    return not blocked(job) and username != 'victor_nikishkin' and str(job.get('peer')) != '464900452'


def make_request(public, subject, action, job=None):
    private = X25519PrivateKey.generate()
    data = dict(protocol=REQUEST, subject=subject, action=action, job=job,
                request_id=uuid.uuid4().hex, created=int(time.time()),
                reply_key=public_text(private))
    return data, private, encrypt(public, data)


def read_result(packet, request, private, signing):
    signed = decrypt(private, packet)
    data = signed['payload']
    signing.verify(base64.b64decode(signed['signature'], validate=True), canonical(data))
    if (data.get('protocol') != RESPONSE or data.get('request_digest') != event_digest(request)
            or type(data.get('created')) is not int or abs(time.time() - data['created']) > 60):
        raise ValueError('Ответ центра устарел или относится к другому запросу.')
    return data['result']


DAILY_AUTO_LIMIT = 40
DUBAI = timezone(timedelta(hours=4))


def matches_reservation(path, account, request_id, digest):
    try:
        reservation = json.loads(path.read_text('utf-8'))
        return (reservation['account'] == account
                and reservation['request'] == request_id
                and reservation['digest'] == digest
                and datetime.fromtimestamp(reservation['created'], DUBAI).date()
                == datetime.now(DUBAI).date())
    except (OSError, ValueError, OverflowError, KeyError, TypeError):
        return False


def daily_claims(claims, now, account):
    today = datetime.fromtimestamp(now, DUBAI).date()
    records = {}
    for path in claims.iterdir():
        if not path.is_file():
            continue
        record = json.loads(path.read_text(encoding='utf-8'))
        day = datetime.fromtimestamp(record['created'], DUBAI).date()
        # Existing pilot reservations were made through Irina's sender.
        if day == today and record.get('account', 1648232494) == account:
            records[path.name] = record
    return records


def auto_quota_available(claims, now, account, reconcile=None):
    try:
        records = daily_claims(claims, now, account)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False
    if len(records) < DAILY_AUTO_LIMIT:
        return True
    if reconcile is None:
        return False
    return len(records.keys() - reconcile(records)) < DAILY_AUTO_LIMIT


class Broker:
    def __init__(self, store, signing, encryption, jobs, claims, check_crm, *, account, manager, company):
        self.account, self.subject, self.company = account, f"{manager}:{account}", company
        self.store, self.signing, self.encryption = store, signing, encryption
        self.jobs, self.claims, self.check_crm = jobs, claims, check_crm
        self.daily = None
        self.auto_ready = lambda: True

    def allowed(self, account):
        if account != self.account or not self.store.permission(account, self.subject)[0]:
            return False
        return any(r['account_id'] == self.account and r['subject'] == self.subject
                   and r['company_id'] == self.company for r in self.store.list_managers())

    def rejected_claims(self, records, now):
        if not records or self.daily is None:
            return set()
        from warmup_rejections import confirmed_rejections

        local_day = datetime.fromtimestamp(now, DUBAI)
        since = local_day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return confirmed_rejections(
            self.store, self.account, self.subject, self.company, records, self.daily.jobs, since,
        )

    async def handle(self, packet, account):
        if not self.allowed(account):
            raise PermissionError('Account is outside the Bitrix pilot')
        request = decrypt(self.encryption, packet)
        if (not isinstance(request, dict)
                or set(request) != {'protocol','subject','action','job','request_id','created','reply_key'}
                or request['protocol'] != REQUEST or request['subject'] != self.subject
                or type(request['created']) is not int or abs(time.time() - request['created']) > 90
                or not isinstance(request['request_id'], str) or len(request['request_id']) != 32
                or len(base64.b64decode(request['reply_key'], validate=True)) != 32):
            raise ValueError('Invalid follow-up request')
        result = {'ok': False}
        if request['action'] == 'list' and request['job'] is None and not self.daily:
            result = {'ok': True, 'jobs': [job for key, job in self.jobs.items()
                                          if contact_allowed(job) and not (self.claims / key).exists()]}
        elif request['action'] == 'list_auto' and request['job'] is None and self.daily and self.auto_ready():
            pending = self.daily.pending()
            if pending is not None:
                from ofp_warmup import filter_fresh
                try:
                    jobs = await asyncio.to_thread(filter_fresh, self.daily.call,
                                                   [job for job in pending.values() if contact_allowed(job)])
                except (OSError, ValueError, KeyError, TypeError):
                    jobs = []
                result = {'ok': True, 'jobs': jobs}
        elif request['action'] == 'calendar_priority' and request['job'] is None:
            if not self.daily or self.daily.pending() is not None:
                jobs = self.daily.jobs.values() if self.daily else self.jobs.values()
                result = {'ok': True, 'jobs': [
                    {key: job[key] for key in ('id','peer','inn','username') if key in job}
                    for job in jobs if contact_allowed(job)
                ]}
        elif request['action'] in ('claim', 'claim_auto') and isinstance(request['job'], dict):
            ref = request['job']
            key = ref.get('id')
            jobs, check = (self.jobs if not self.daily else {}), self.check_crm
            if request['action'] == 'claim_auto':
                jobs = (self.daily.jobs if self.daily and self.auto_ready()
                        and self.daily.pending() is not None else {})
                if self.daily:
                    check = self.daily.check
                    if key in self.daily.excluded:
                        jobs = {}
            job = jobs.get(key) if isinstance(key, str) else None
            if job and contact_allowed(job) and ref == {'id': key, 'digest': event_digest(job)}:
                path = self.claims / key
                digest = ref['digest']
                request_id = request['request_id']
                if await asyncio.to_thread(check, job) and self.allowed(account):
                    try:
                        now = int(time.time())
                        if request['action'] == 'claim_auto' and (
                                not self.auto_ready() or self.daily.pending() is None):
                            raise PermissionError('Automatic window closed')
                        if path.exists():
                            if request['action'] == 'claim_auto' and matches_reservation(
                                    path, account, request_id, digest):
                                result = {'ok': True, 'job': key}
                            raise FileExistsError('Already reserved')
                        if request['action'] == 'claim_auto' and (
                                not auto_quota_available(
                                    self.claims, now, account,
                                    lambda records: self.rejected_claims(records, now),
                                )):
                            raise FileExistsError('Daily quota exhausted')
                        with path.open('x', encoding='utf-8') as file:
                            json.dump({'created': now, 'account': account, 'request': request_id,
                                       'digest': digest}, file)
                    except (FileExistsError, PermissionError):
                        pass
                    else:
                        result = {'ok': True, 'job': key}
        if request['action'] in {'list_auto', 'claim_auto'}:
            log.info('Warm-up request account=%s action=%s allowed=%s jobs=%s',
                     account, request['action'], result['ok'], len(result.get('jobs', ())))
        response = dict(protocol=RESPONSE, request_digest=event_digest(request),
                        created=int(time.time()), result=result)
        signed = dict(payload=response, signature=b64(self.signing.sign(canonical(response))))
        return encrypt(request['reply_key'], signed)


def register_receiver(application, broker):
    from telegram.ext import MessageHandler, filters

    gate = asyncio.Semaphore(2)

    async def process(update, context):
        try:
            msg = update.effective_message
            if (update.effective_chat.type != 'private' or not broker.allowed(update.effective_user.id)
                    or not msg.document.file_size or msg.document.file_size > MAX_PACKET):
                return
            file = await msg.document.get_file()
            async with gate:
                raw = await file.download_as_bytearray()
                answer = await broker.handle(raw, update.effective_user.id)
            stream = io.BytesIO(answer)
            stream.name = 'bitrix-followup-result.dvk'
            await msg.reply_document(stream, caption=RESPONSE, disable_notification=True, do_quote=True)
            log.info('Warm-up response delivered to Telegram account=%s', update.effective_user.id)
        except Exception as exc:
            log.warning('Bitrix follow-up request stopped account=%s (%s)',
                        getattr(update.effective_user, 'id', None), type(exc).__name__)

    async def receive(update, context):
        application.create_task(process(update, context), update=update)

    application.add_handler(
        MessageHandler(filters.Document.ALL & filters.CaptionRegex('^' + REQUEST + '$'), receive),
        group=-1,
    )


async def call_center(client, authority, encryption, signing, lock, access, subject, action, job=None):
    access()
    request, private, packet = make_request(encryption, subject, action, job)
    async with lock:
        access()
        stream = io.BytesIO(packet)
        stream.name = 'bitrix-followup.dvk'
        async with client.conversation(authority, timeout=90, exclusive=True) as conversation:
            sent = await client.send_file(authority, stream, caption=REQUEST, force_document=True, silent=True)
            async with asyncio.timeout(90):
                while True:
                    reply = await conversation.get_response(sent)
                    if reply.raw_text != RESPONSE or not reply.document or reply.reply_to_msg_id != sent.id:
                        continue
                    if reply.document.size > MAX_PACKET:
                        raise ValueError('Ответ центра слишком большой.')
                    packet = await client.download_media(reply, file=bytes)
                    result = read_result(packet, request, private, signing)
                    access()
                    return result
