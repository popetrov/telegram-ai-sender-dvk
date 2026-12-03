import asyncio
import json
from pathlib import Path

from bitrix_followup_crm import load_broker, post, webhook_url, windows_protect
from bitrix_followup_transport import Broker
from daily_center import DailyFollowups


class Team:
    def __init__(self, brokers):
        self.brokers = {broker.account: broker for broker in brokers}
        self.daily = self
        self.balancer = None

    def allowed(self, account):
        broker = self.brokers.get(account)
        return broker is not None and broker.allowed(account)

    def matches(self, account, subject):
        return self.allowed(account) and self.brokers[account].subject == subject

    async def handle(self, packet, account):
        return await self.brokers[account].handle(packet, account)

    async def loop(self):
        async with asyncio.TaskGroup() as tasks:
            for broker in self.brokers.values():
                if broker.daily is not None:
                    tasks.create_task(broker.daily.loop())
            if self.balancer is not None:
                tasks.create_task(self.balancer.loop())


def load_team(state, store, signing, encryption):
    original = load_broker(state, store, signing, encryption)
    setup = json.loads((state/'bitrix-followup-pilot.json').read_text('utf8'))
    secret = Path(setup['webhook_secret'])

    def call(method, fields):
        base = webhook_url(windows_protect(secret.read_bytes(), encrypt=False).decode())
        return post(base, method, fields)

    if original.daily is not None:
        original.daily.owner = 1479
        original.daily.first_name = 'Ирина'
    brokers = [original]
    for owner, account, manager, first_name in [(1875, 7929063936, 'manager_002', 'Николай'), (1723, 5832898367, 'manager_010', 'Виктория'), (2025, 8987005471, 'manager_091', 'Анастасия'), (1783, 9054751799, 'manager_092', 'Наталия')]:
        broker = Broker(store, signing, encryption, {}, original.claims, lambda _: False,
                        account=account, manager=manager, company='dvk')
        broker.daily = DailyFollowups(call, original.claims, original.jobs, owner=owner, first_name=first_name)
        if not broker.allowed(account):
            continue  # Exclude this account without disabling queues for authorized managers.
        brokers.append(broker)
    team = Team(brokers)
    from finance_daily_balance import DailyBalancer
    from owner_notifications import OwnerNotifications
    team.balancer = DailyBalancer(team.brokers, state, store, OwnerNotifications(store))
    for broker in team.brokers.values():
        daily = broker.daily
        if daily is not None:
            daily.snapshot = state / 'warmup-queues' / f'{daily.owner}.json'
            daily.balance_completed = team.balancer.completed
        broker.auto_ready = lambda daily=daily: daily is not None and team.balancer.completed(daily.now())
    return team
