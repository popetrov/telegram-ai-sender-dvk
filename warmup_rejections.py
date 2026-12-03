"""Reconcile an automatic reservation with a definitive Telegram rejection."""

from collections import defaultdict
from datetime import datetime
import json


def job_key(row):
    return (
        str(row.get('username') or '').strip().lstrip('@').casefold(),
        str(row.get('inn') or '').strip(),
        row.get('text'),
    )


def epoch(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def confirmed_rejections(store, account, subject, company, claims, jobs, since):
    """Return claim IDs with one matched failed operation and no success evidence."""
    active = {key: rec for key, rec in claims.items() if key in jobs}
    if not active:
        return set()
    targets = defaultdict(list)
    for key in active:
        targets[job_key(jobs[key])].append(key)

    clients, messages, failures, successes = {}, {}, defaultdict(list), set()
    with store.connection() as db:
        rows = db.execute("""
            SELECT payload FROM events
            WHERE account_id=? AND subject=? AND company_id=?
              AND (
                json_extract(payload,'$.data.table')='clients'
                OR (received_at>=? AND json_extract(payload,'$.data.table') IN ('messages','monitor_events'))
              )
            ORDER BY rowid
        """, (account, subject, company, since))
        for raw, in rows:
            envelope = json.loads(raw)
            data = envelope['data']
            row = data.get('row', {})
            table = data['table']
            if table == 'clients':
                clients[envelope['installation'], row.get('id')] = row
            elif table == 'messages':
                messages[envelope['installation'], row.get('id')] = row
            else:
                evidence = row.get('evidence')
                if not isinstance(evidence, dict) or not evidence.get('op_id'):
                    continue
                kind = row.get('kind')
                if kind == 'send_result':
                    successes.add(evidence['op_id'])
                elif (kind == 'forensic_operation' and row.get('operation') == 'SendMessageRequest'
                      and evidence.get('trigger') == 'campaign'
                      and evidence.get('origin_table') == 'messages'
                      and evidence.get('error_type') == 'PeerFloodError'):
                    failures[evidence.get('origin_id'), evidence.get('peer_id')].append(
                        (evidence['op_id'], row.get('recorded_at')))

    successful_jobs, candidates = set(), defaultdict(set)
    for (installation, message_id), row in messages.items():
        client = clients.get((installation, row.get('client_id')))
        if not client or type(client.get('telegram_id')) is not int or client['telegram_id'] <= 0:
            continue
        matches = targets.get(job_key({**client, 'text': row.get('text')}), ())
        if len(matches) != 1:
            continue
        job = matches[0]
        if row.get('status') == 'sent' or row.get('telegram_message_id') or row.get('sent_at'):
            successful_jobs.add(job)
            continue
        sent_at = epoch(row.get('created_at'))
        reserved_at = active[job]['created']
        if (row.get('status') != 'uncertain' or row.get('send_error') != 'PeerFloodError'
                or sent_at is None or not reserved_at <= sent_at <= reserved_at + 120):
            continue
        for op, stamp in failures.get((message_id, client['telegram_id']), ()):
            if type(stamp) is int and sent_at <= stamp <= sent_at + 120 and op not in successes:
                candidates[job].add(op)

    # A single failed RPC must not account for more than one reservation.
    single = {job: next(iter(ops)) for job, ops in candidates.items()
              if len(ops) == 1 and job not in successful_jobs}
    counts = defaultdict(int)
    for op in single.values():
        counts[op] += 1
    return {job for job, op in single.items() if counts[op] == 1}
