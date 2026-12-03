"""Generate and recheck today's automatic queue on the trusted center."""

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import tempfile

from daily_selection import select_company, select_daily


ZONE = timezone(timedelta(hours=4))
log = logging.getLogger(__name__)


def preparation_window(now):
    local = now.astimezone(ZONE)
    return local.weekday() < 5 and (local.hour, local.minute) >= (6, 30)


def automatic_window(now):
    local = now.astimezone(ZONE)
    return local.weekday() < 5 and (9, 30) <= (local.hour, local.minute) < (18, 0)


class DailyFollowups:
    def __init__(self, call, claims, known, *, owner=None, first_name=None, now=lambda: datetime.now(ZONE)):
        self.call = call
        self.owner, self.first_name = owner, first_name
        self.claims = claims
        self.known = {(job['inn'], job['username'].casefold()): job['peer'] for job in known.values()}
        self.now = now
        self.date = None
        self.jobs = {}
        self.snapshot = None
        self.excluded = set()
        self.balance_completed = lambda _: False

    async def loop(self):
        while True:
            now = self.now()
            if preparation_window(now) and now.date() != self.date:
                try:
                    if self.restore(now):
                        log.info('Daily Bitrix queue restored: %s eligible, owner=%s', len(self.jobs), self.owner)
                        continue
                    claimed = {path.name for path in self.claims.iterdir() if path.is_file()}
                    jobs, reasons = await asyncio.to_thread(select_daily, self.call, now, claimed, self.owner, self.first_name)
                    self.jobs = {job['id']: self.with_known_peer(job) for job in jobs}
                    self.date = now.date()
                    log.info('Daily Bitrix queue prepared: %s eligible, owner=%s, reasons=%s', len(jobs), self.owner, dict(reasons))
                except Exception as exc:
                    log.warning('Daily Bitrix queue unavailable (%s), owner=%s', type(exc).__name__, self.owner)
            await asyncio.sleep(300)

    def restore(self, now):
        from warmup_contacts import POLICY
        if self.snapshot is None or not self.balance_completed(now):
            return False
        try:
            saved = json.loads(self.snapshot.read_text('utf-8'))
        except (OSError, ValueError):
            return False
        if (not isinstance(saved, dict) or saved.get('policy') != POLICY
                or saved.get('date') != now.date().isoformat() or saved.get('owner') != self.owner):
            return False
        jobs = saved.get('jobs')
        if (not isinstance(jobs, dict) or any(
                not isinstance(job, dict) or job.get('id') != key
                or len(key) != 32 or any(c not in '0123456789abcdef' for c in key)
                for key, job in jobs.items())):
            return False
        self.jobs = jobs
        self.date = now.date()
        return True

    def save(self, now):
        from warmup_contacts import POLICY
        if self.snapshot is None or self.date != now.date():
            return
        self.snapshot.parent.mkdir(exist_ok=True)
        record = {'policy': POLICY, 'date': now.date().isoformat(), 'owner': self.owner,
                  'jobs': self.jobs}
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.snapshot.parent, mode='w',
                                             encoding='utf-8', delete=False) as file:
                temporary = file.name
                json.dump(record, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self.snapshot)
        finally:
            if temporary is not None and os.path.exists(temporary):
                os.unlink(temporary)

    def pending(self):
        now = self.now()
        if not automatic_window(now):
            return None
        return self.prepared_pending(now)

    def prepared_pending(self, now):
        if now.date() != self.date:
            return None
        return {key: job for key, job in self.jobs.items()
                if key not in self.excluded and not (self.claims/key).exists()}

    def with_known_peer(self, job):
        peer = self.known.get((job['inn'], job['username'].casefold()))
        return {**job, 'peer': peer} if peer is not None else job

    def check(self, job):
        try:
            if job.get('lead_id'):
                from lead_selection import select_lead
                card = self.call('crm.lead.get', {'id': job['lead_id']})
                _, latest = select_lead(self.call, card, self.now(), self.owner, self.first_name)
                return latest is not None and self.with_known_peer(latest) == job
            card = self.call('crm.company.get', {'id': job['company_id']})
            _, latest = select_company(self.call, card, self.now(), self.owner, self.first_name)
            return latest is not None and self.with_known_peer(latest) == job
        except (OSError, ValueError, KeyError, TypeError):
            return False
