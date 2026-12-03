"""Queue at most one daily outcome per opted-in Finance manager."""
from datetime import datetime, timedelta, timezone
import json
import re

from owner_notifications import manager_label


ZONE = timezone(timedelta(hours=4))
JOB_ID = re.compile(r'[a-f0-9]{32}')


def queue_results(store, notices, state, accounts, now):
    local = datetime.fromtimestamp(now, ZONE)
    if local.weekday() >= 5 or local.hour < 9:
        return
    start = local.replace(hour=9, minute=30, second=0, microsecond=0)
    end = local.replace(hour=18, minute=0, second=0, microsecond=0)
    if local < start:
        return
    for account in accounts:
        confirmed = set()
        with store.connection() as db:
            rows = db.execute("""SELECT json_extract(payload,'$.data.row') FROM events
                                WHERE account_id=? AND received_at>=?
                                  AND json_extract(payload,'$.data.row.source')='finance_warmup_receipt'""",
                              (account, start.timestamp())).fetchall()
        for (raw,) in rows:
            event = json.loads(raw)
            job = event.get('operation', '')
            if not JOB_ID.fullmatch(job) or not event.get('message_ids'):
                continue
            try:
                claim = json.loads((state / 'bitrix-followup-claims' / job).read_text('utf-8'))
                if (claim['account'] == account and claim['request'] == event['request_id']
                        and start.timestamp() <= claim['created'] < end.timestamp()):
                    confirmed.add(job)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        count = min(40, len(confirmed))
        if count == 40 or local >= end:
            notices.once(f'warmup-final:{local.date()}:{account}',
                         f'Прогрев Финанс. {manager_label(store, account)}: '
                         f'подтверждено {count} из 40.', now)
