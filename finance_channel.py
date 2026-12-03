"""Assign Finance releases to verified Finance directory records."""

import json
import logging
import re


log = logging.getLogger(__name__)


def load_channel(state, store):
    path = state/'finance-update-channel.json'

    def offer(account, subject):
        if not path.is_file():
            return None
        try:
            config = json.loads(path.read_text('utf-8'))
            release, audience = config['release'], config['pilot_accounts']
            if (set(release) != {'name','version','sha256'} or release['name'] != 'dvk-finance'
                    or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', release['version'])
                    or not re.fullmatch(r'[a-f0-9]{64}', release['sha256'])
                    or not isinstance(audience, list) or not all(type(value) is int for value in audience)):
                raise ValueError('Invalid Finance channel configuration')
            if account not in audience:
                return None
            with store.connection() as db:
                row = db.execute('''SELECT m.subject, m.company_id, d.number, d.department, d.company_name
                                    FROM managers m JOIN manager_directory d USING (account_id)
                                    WHERE m.account_id=?''', (account,)).fetchone()
            if (row is None or row['subject'] != subject or row['company_id'] != 'dvk'
                    or subject != f"manager_{int(row['number']):03d}:{account}"
                    or row['department'].strip().casefold() != 'финанс'
                    or row['company_name'].strip().casefold() != 'двк'):
                return None
            return release
        except (KeyError, ValueError, TypeError, OSError) as exc:
            log.warning('Finance assignment unavailable (%s)', type(exc).__name__)
            return None

    return offer
