"""Telegram document transport; data is encrypted before leaving the installation."""
import asyncio
import io
import json
import logging
import os
import time
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import base64
from access_runtime import transport_lock, cleanup_service_messages
from sync_protocol import (MAX_PACKET, decrypt, encrypt, receipt, event_digest, verify_receipt, event_parts)
from sync_data import next_transfer, acknowledge_transfer, TABLES
from center_monitor_audit import audit, identity as monitor_identity

log = logging.getLogger(__name__)


def register_receiver(application, store, signing_key, encryption_key, notices=None, *, accounts=None):
    from telegram.ext import MessageHandler, filters
    from monitor_capabilities import register
    register(application,store,signing_key)
    upload_failed = False
    upload_seen = False

    async def receive(update, context):
        nonlocal upload_failed, upload_seen
        if update.effective_chat.type != 'private' or update.effective_message.caption != 'DVK_SYNC_V1':
            return
        account = update.effective_user.id
        if accounts is not None and account not in accounts:
            return
        identity, monitor = monitor_identity(None, None)
        document = update.effective_message.document
        if document.file_size is None or document.file_size > MAX_PACKET:
            audit('sync_upload_rejected', account, stage='size', **identity)
            return
        stage = 'get_file'
        try:
            async with asyncio.timeout(75):
                remote = await document.get_file(connect_timeout=15, read_timeout=30, pool_timeout=10)
                stage = 'download'
                content = await remote.download_as_bytearray(connect_timeout=15, read_timeout=45, pool_timeout=10)
            stage = 'decrypt_and_validate'
            payload = decrypt(encryption_key, content)
            subject, event_id, data = payload['subject'], payload['event_id'], payload['data']
            identity, monitor = monitor_identity(data, event_id)
            if (not isinstance(subject, str) or not isinstance(event_id, str) or len(event_id) != 32
                    or any(c not in '0123456789abcdef' for c in event_id)
                    or not isinstance(data, dict) or not isinstance(data.get('installation'), str)
                    or data.get('data', {}).get('table') not in (*TABLES, 'sync_fragment', 'sync_batch')):
                raise ValueError('Invalid sync data')
            digest = event_digest(data)
            if data.get('data',{}).get('table')=='monitor_events':
                from incident_monitor import validate_event
                validate_event(data['data'].get('row'))
            stage = 'save'
            store.receive(update.effective_user.id, subject, event_id, digest, data)
            if monitor:
                audit('monitor_upload_accepted', account, stage='save', **identity)
            if notices is not None:
                stage = 'notice'
                from incident_monitor import center_notice
                center_notice(store,notices,update.effective_user.id,event_id,data)
            stage = 'receipt'
            await update.effective_message.reply_text('DVK_RECEIPT ' + json.dumps(
                receipt(signing_key, subject, event_id, digest), separators=(',', ':')), disable_notification=True)
            if monitor:
                audit('monitor_upload_ack_sent', account, stage='receipt', **identity)
            if upload_failed or not upload_seen:
                log.info('Encrypted data transfer working; records saved and acknowledged')
            upload_failed, upload_seen = False, True
        except Exception as exc:
            kind = 'monitor_upload' if monitor else 'sync_upload'
            outcome = 'failed' if stage in ('notice', 'receipt') else 'rejected'
            audit(f'{kind}_{outcome}', account, stage=stage, error=exc, **identity)
            # Never put client records, tokens or decrypted data into logs.
            from owner_notifications import manager_label
            log.warning('Upload interrupted: %s; stage=%s (%s)',manager_label(store,update.effective_user.id),stage,type(exc).__name__)
            upload_failed = True
            if notices is not None:
                # Requests from unassigned accounts are ordinary onboarding, not alarms.
                managers = store.list_managers()
                account_id = update.effective_user.id
                if any(m['account_id'] == account_id and m['company_id'] for m in managers):
                    notices.error('приём данных', exc, account_id)

    upload_slots = asyncio.Semaphore(4)
    accounts_in_flight = set()

    async def receive_for_account(update, context, account):
        try:
            async with upload_slots:
                await receive(update, context)
        finally:
            accounts_in_flight.discard(account)

    async def dispatch(update, context):
        message = update.effective_message
        if update.effective_chat.type != 'private' or message.caption != 'DVK_SYNC_V1':
            return
        account = update.effective_user.id
        if accounts is not None and account not in accounts:
            return
        # The client retains unacknowledged uploads. A second packet for the same
        # account can be retried without letting it occupy another worker.
        if account in accounts_in_flight:
            return
        accounts_in_flight.add(account)
        application.create_task(receive_for_account(update, context, account), update=update)

    application.add_handler(MessageHandler(filters.Document.ALL, dispatch))


async def start(client):
    authority = os.getenv('ACCESS_BOT_USERNAME', '').strip().lstrip('@')
    encryption = os.getenv('SYNC_PUBLIC_KEY', '').strip()
    public = os.getenv('ACCESS_PUBLIC_KEY', '').strip()
    if not authority or not encryption or not public:
        raise RuntimeError('Для передачи данных владельцу задайте SYNC_PUBLIC_KEY и параметры центра в .env')
    key = Ed25519PublicKey.from_public_bytes(base64.b64decode(public, validate=True))
    me = await client.get_me()
    subject = f"{os.environ['MANAGER_ID'].strip()}:{me.id}"

    async def poll():
        from database import get_connection
        notice_retry_at=0
        while True:
            try:
                if time.monotonic()>=notice_retry_at:
                    notice_retry_at=time.monotonic()+60
                    try:
                        from legal_research import flush_notices
                        async with transport_lock:
                            await flush_notices(client,authority,subject,key)
                    except Exception as exc:
                        log.warning('Research notice pending (%s); normal sync continues',type(exc).__name__)
                with get_connection() as db:
                    transfer = next_transfer(db)
                if transfer is None:
                    await asyncio.sleep(5)
                    continue
                event_ids, event_id, data = transfer
                for wire_id, wire_data in event_parts(event_id, data):
                    packet = encrypt(encryption, dict(subject=subject, event_id=wire_id, data=wire_data),
                                     compress=wire_data['data']['table'] == 'sync_batch')
                    stream = io.BytesIO(packet)
                    stream.name = 'encrypted.dvk'
                    async with transport_lock:
                        async with client.conversation(authority, timeout=180, exclusive=True) as conversation:
                            sent = await client.send_file(authority, stream, caption='DVK_SYNC_V1', force_document=True, silent=True)
                            async with asyncio.timeout(180):
                                while True:
                                    response = await conversation.get_response(sent)
                                    if not (response.raw_text or '').startswith('DVK_RECEIPT '):
                                        continue
                                    try:
                                        envelope = json.loads(response.raw_text[len('DVK_RECEIPT '):])
                                        verify_receipt(key, envelope, subject, wire_id, event_digest(wire_data))
                                        break
                                    except Exception:
                                        continue
                    await asyncio.sleep(2)
                with get_connection() as db:
                    acknowledge_transfer(db, event_ids)
                log.info('Sync confirmed: %d business records', len(event_ids))
                await asyncio.sleep(2)
            except Exception as exc:
                log.warning('Sync unavailable (%s); durable outbox retained', type(exc).__name__)
                await asyncio.sleep(60)
    return asyncio.create_task(poll(), name='owner-data-sync')
