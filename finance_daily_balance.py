"""Daily, guarded CRM ownership top-up for the five approved Finance managers."""
import asyncio,collections,json,logging,os,uuid,sqlite3
from datetime import datetime,timezone,timedelta
from time import monotonic
from daily_center import automatic_window, preparation_window
from daily_selection import pages,select_company,FIELD,INN_FIELDS
from lead_selection import select_lead,LIST_FIELDS,INN_FIELD
from warmup_contacts import IncompleteContactHistory,POLICY
ZONE=timezone(timedelta(hours=4));log=logging.getLogger(__name__)
TEAM={1479:1648232494,1723:5832898367,1875:7929063936,1783:9054751799,2025:8987005471}

def queue_status(brokers,now):
 from bitrix_followup_transport import DAILY_AUTO_LIMIT, daily_claims, contact_allowed
 result={}
 for b in brokers.values():
  records=daily_claims(b.claims,now.timestamp(),b.account)
  rejected=b.rejected_claims(records,now.timestamp())
  pending=sum(contact_allowed(job) for job in (b.daily.prepared_pending(now) or {}).values())
  capacity=max(0,DAILY_AUTO_LIMIT-len(records.keys()-rejected))
  result[b.daily.owner]=dict(pending=pending,claimed=len(records),today=min(pending,capacity),missing=max(0,capacity-pending))
 return result

def deficits(brokers,now):
 return {owner:row['missing'] for owner,row in queue_status(brokers,now).items()}

def suppressed(store):
 latest={}
 with store.connection() as db:
  for account,payload,at in db.execute("SELECT account_id,payload,received_at FROM events WHERE instr(payload,'\"clients\"')>0 OR instr(payload,'\"dialogue_threads\"')>0"):
   data=json.loads(payload).get('data',{});table=data.get('table');row=data.get('row',{})
   if table not in {'clients','dialogue_threads'}:continue
   key=(account,table,str(row['id']))
   if key not in latest or latest[key][0]<=at:latest[key]=(at,row)
 blocked={(a,r.get('peer_id')) for (a,t,_),(_,r) in latest.items() if t=='dialogue_threads' and (r.get('state') in {'opt_out','closed','human'} or r.get('outgoing_allowed')==0)}
 inns=set();handles=set()
 for (a,t,_),(_,r) in latest.items():
  if t=='clients' and (a,r.get('telegram_id')) in blocked:
   if r.get('inn'):inns.add(str(r['inn']))
   if r.get('username'):handles.add(r['username'].strip().lstrip('@').lower())
 return inns,handles

def filter_suppressed_jobs(broker, blocked_inns, blocked_handles):
 return {
  key:job for key,job in broker.daily.jobs.items()
  if (broker.claims/key).exists()
  or (job['inn'] not in blocked_inns
      and job['username'].strip().lstrip('@').casefold() not in blocked_handles)
 }


class DailyBalancer:
 def __init__(self,brokers,state,store,notice):
  self.brokers={b.daily.owner:b for b in brokers.values() if b.daily and TEAM.get(b.daily.owner)==b.account}
  self.state=state;self.store=store;self.notice=notice
  from finance_channel import load_channel
  self.finance_route=load_channel(state,store)
  self.marker=state/'finance-daily-balance.json';self.journal=state/'finance-daily-balance.jsonl'
  self.last_topup={}
 def refresh_skips(self,active,now):
  start=now.astimezone(ZONE).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
  for broker in active.values():
   with self.store.connection() as db:
    rows=db.execute("""SELECT DISTINCT json_extract(payload,'$.data.row.operation')
                        FROM events WHERE account_id=? AND received_at>=?
                         AND json_extract(payload,'$.data.row.recorded_at')>=?
                         AND json_extract(payload,'$.data.row.source')='finance_warmup_job'
                         AND json_extract(payload,'$.data.row.reason_code')
                             IN ('address_unavailable','account_mismatch','contact_excluded')""",
                    (broker.account,start,start)).fetchall()
   broker.daily.excluded={job for (job,) in rows if job in broker.daily.jobs}
 def save(self,result):
  tmp=self.marker.with_name(self.marker.name+'.'+uuid.uuid4().hex+'.tmp')
  with tmp.open('x',encoding='utf-8') as f:json.dump(result,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
  os.replace(tmp,self.marker)
 def journal_row(self,row):
  with self.journal.open('a',encoding='utf-8') as f:f.write(json.dumps(row,ensure_ascii=False)+'\n');f.flush();os.fsync(f.fileno())
 def reconcile_journal(self,active,now):
  if not self.journal.exists():return
  last={}
  for line in self.journal.read_text('utf-8').splitlines():
   row=json.loads(line)
   if row['date']==now.date().isoformat():last[(row['entity'],row['id'])]=row
  affected=set()
  for row in last.values():
   if row['target'] not in active:continue
   affected.add(row['target'])
   if row['status'] in {'intent','unconfirmed'}:
    b=active[row['target']];card=b.daily.call('crm.'+row['entity']+'.get',{'id':row['id']})
    if int(card.get('ASSIGNED_BY_ID') or 0) not in {row['original_owner'],row['target']}:raise RuntimeError('CRM ownership changed during recovery')
  # A response may have been lost after CRM applied the write. Recount before any new move.
  for owner in affected:
   b=active[owner]
   from daily_selection import select_daily
   jobs,_=select_daily(b.daily.call,now,{p.name for p in b.claims.iterdir() if p.is_file()},owner,b.daily.first_name)
   b.daily.jobs.update({j['id']:b.daily.with_known_peer(j) for j in jobs})
 def completed(self, now):
  try:
   record=json.loads(self.marker.read_text('utf-8'))
  except (OSError, ValueError):
   return False
  return record.get('date')==now.date().isoformat() and record.get('policy')==POLICY
 def run_once(self,now):
  if not preparation_window(now):return None
  day=now.date().isoformat()
  active={o:b for o,b in self.brokers.items() if b.allowed(b.account) and self.finance_route(b.account,b.subject)}
  if not active or any(b.daily.date!=now.date() for b in active.values()):return None
  shortlist=self.state/'finance-audit-topup-request.json'
  if shortlist.exists():
   from finance_audit_topup import apply_shortlist
   self.refresh_skips(active,now)
   result=apply_shortlist(self,active,now,shortlist)
   if result is not None:
    target=self.state/'finance-audit-topup-result.json'
    temp=target.with_suffix('.tmp')
    temp.write_text(json.dumps(result,ensure_ascii=False),encoding='utf8')
    os.replace(temp,target)
    shortlist.unlink()
    log.info('Finance audit top-up complete: %s',result)
    return result
  topup=self.completed(now)
  request=self.state/'finance-topup-request.json'
  forced=topup and request.exists() and json.loads(request.read_text('utf8')).get('date')==day
  if forced and not automatic_window(now):return None
  if forced:self.refresh_skips(active,now)
  if topup and not forced:
   if not automatic_window(now):return None
   audience={int(value) for value in os.getenv('DVK_REPORTS_PILOT_ACCOUNTS','').split(',') if value.strip()}
   active={o:b for o,b in active.items() if b.account in audience}
   self.refresh_skips(active,now)
   active={o:b for o,b in active.items() if b.daily.excluded
           and now.timestamp()-self.last_topup.get(o,0)>=1800
           and deficits({o:b},now)[o]}
   if not active:return None
   self.last_topup.update({o:now.timestamp() for o in active})
  if not forced:self.reconcile_journal(active,now)
  blocked_inns,blocked_handles=suppressed(self.store)
  if not topup:
   for broker in active.values():
    broker.daily.jobs=filter_suppressed_jobs(broker,blocked_inns,blocked_handles)
  needed=deficits(active,now);initial=needed.copy();moved=collections.Counter()
  if any(needed.values()):
   call=next(iter(active.values())).daily.call
   cards=[]
   for kind,fields in [('company',['ID','TITLE','ASSIGNED_BY_ID',FIELD,*INN_FIELDS]),('lead',LIST_FIELDS)]:
    cursor=0
    while True:
     rows=call('crm.'+kind+'.list',{'filter':{'!'+FIELD:False,'>ID':cursor},
              'select':fields,'order':{'ID':'ASC'},'start':-1})
     if not isinstance(rows,list):raise ValueError('Expected a Bitrix donor list')
     if not rows:break
     ids=[int(row['ID']) for row in rows]
     if ids!=sorted(set(ids)) or ids[0]<=cursor:raise ValueError('Bitrix donor IDs did not advance')
     cards.extend((kind,row) for row in rows)
     cursor=ids[-1]
   counts=collections.Counter(str(r.get(FIELD) or '').strip().lstrip('@').lower() for _,r in cards)
   existing_handles={str(r.get(FIELD) or '').strip().lstrip('@').lower() for _,r in cards if int(r.get('ASSIGNED_BY_ID') or 0) in TEAM}
   existing_inns={str(r.get(f) or '').strip() for _,r in cards if int(r.get('ASSIGNED_BY_ID') or 0) in TEAM for f in [*INN_FIELDS,INN_FIELD]}-{''}
   started=monotonic()
   log.info('Finance balance donor scan started: records=%s',len(cards))
   for index,(kind,card) in enumerate(cards,1):
    if not any(needed.values()):break
    if index%100==0:
     log.info('Finance balance donor scan: processed=%s elapsed_s=%.0f verified=%s',
              index-1,monotonic()-started,sum(moved.values()))
    owner=int(card.get('ASSIGNED_BY_ID') or 0);handle=str(card.get(FIELD) or '').strip().lstrip('@').lower()
    from ofp_warmup import OWNERS
    if owner in TEAM or owner in OWNERS or handle=='victor_nikishkin' or not handle or counts[handle]!=1 or handle in existing_handles or handle in blocked_handles:continue
    target=max(needed,key=needed.get);broker=active[target];method='crm.'+kind
    fresh=call(method+'.get',{'id':card['ID']})
    if int(fresh.get('ASSIGNED_BY_ID') or 0)!=owner or fresh.get(FIELD)!=card.get(FIELD):continue
    try:
     reason,job=(select_company(call,fresh,now,owner,broker.daily.first_name) if kind=='company' else select_lead(call,fresh,now,owner,broker.daily.first_name))
    except IncompleteContactHistory:
     continue
    from bitrix_followup_transport import contact_allowed
    if not job or not contact_allowed(job) or job['inn'] in blocked_inns or job['inn'] in existing_inns or (broker.claims/job['id']).exists():continue
    from ofp_warmup import excluded
    if excluded(call,fresh,int(fresh['ID'] if kind=='company' else fresh.get('COMPANY_ID') or 0)):continue
    # Recheck recipient access immediately before the only CRM write.
    if not broker.allowed(broker.account) or not self.finance_route(broker.account,broker.subject):continue
    record=dict(date=day,entity=kind,id=int(card['ID']),original_owner=owner,target=target,username=job['username'],inn=job['inn'],job_id=job['id'])
    self.journal_row(dict(record,status='intent'))
    failure=None
    try:call(method+'.update',{'id':card['ID'],'fields':{'ASSIGNED_BY_ID':target},'params':{'REGISTER_SONET_EVENT':'N'}})
    except Exception as exc:failure=exc
    after=call(method+'.get',{'id':card['ID']})
    if int(after.get('ASSIGNED_BY_ID') or 0)!=target or after.get(FIELD)!=fresh.get(FIELD):
     self.journal_row(dict(record,status='unconfirmed'));raise RuntimeError('CRM ownership readback failed') from failure
    self.journal_row(dict(record,status='verified'));needed[target]-=1;moved[target]+=1
    b=active[target]
    b.daily.jobs[job['id']]=b.daily.with_known_peer(job)
    existing_inns.add(job['inn']);existing_handles.add(handle)
   for owner in moved:
    b=active[owner];claimed={p.name for p in b.claims.iterdir() if p.is_file()}
    from daily_selection import select_daily
    jobs,_=select_daily(b.daily.call,now,claimed,owner,b.daily.first_name)
    # Keep already-claimed today's identities for the local-calendar duplicate guard.
    b.daily.jobs.update({j['id']:b.daily.with_known_peer(j) for j in jobs})
    b.daily.jobs=filter_suppressed_jobs(b,blocked_inns,blocked_handles)
  status=queue_status(active,now)
  result=dict(date=day,policy=POLICY,initial=initial,moved=dict(moved),remaining={owner:row['missing'] for owner,row in status.items()})
  for broker in active.values():
   broker.daily.save(now)
  if not topup:self.save(result)
  if forced:
   result_path=self.state/'finance-topup-result.json'
   temp_result=result_path.with_suffix('.tmp')
   temp_result.write_text(json.dumps(result),encoding='utf8')
   os.replace(temp_result,result_path)
   request.unlink()
  log.info('Daily Finance balance complete: moved=%s missing=%s',dict(moved),result['remaining'])
  lines=['Очереди прогрева Финанс на '+day+' (Саратов).']
  for o,b in active.items():
   row=status[o]
   lines.append(f"{b.daily.first_name}: в очереди {row['pending']}, можно взять сегодня {row['today']}, уже зарезервировано {row['claimed']}.")
  if not topup:self.notice.once('finance-balance:'+day,'\n'.join(lines))
  return result
 async def loop(self):
  while True:
   try:await asyncio.to_thread(self.run_once,datetime.now(ZONE))
   except Exception as exc:
    log.warning('Daily Finance balance deferred (%s)',type(exc).__name__)
    self.notice.error('добор прогрева Финанс',exc)
   await asyncio.sleep(300)

