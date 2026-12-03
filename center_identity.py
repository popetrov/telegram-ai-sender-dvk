"""Owner-side Telegram identity/display only; never access authority or client protocol."""
import asyncio,json,re,time
from datetime import datetime
from zoneinfo import ZoneInfo

def initialize(store):
 with store.connection() as db:
  db.execute('''CREATE TABLE IF NOT EXISTS center_telegram_identities(
   account_id INTEGER PRIMARY KEY, username TEXT, observed_at INTEGER NOT NULL, source TEXT NOT NULL)''')

def remember(store,user,*,observed_at=None,source='telegram_update'):
 account=getattr(user,'id',None);username=getattr(user,'username',None)
 if type(account) is not int or account<=0 or account>=2**63 or getattr(user,'is_bot',False):return False
 if username is not None and (not isinstance(username,str) or not re.fullmatch(r'[A-Za-z0-9_]{1,32}',username)):return False
 if source not in ('telegram_update','telegram_get_chat'):return False
 now=int(time.time());seen=min(now,int(now if observed_at is None else observed_at))
 if seen<0:return False
 with store.connection() as db:
  db.execute('''INSERT INTO center_telegram_identities VALUES(?,?,?,?) ON CONFLICT(account_id)
   DO UPDATE SET username=excluded.username,observed_at=excluded.observed_at,source=excluded.source
   WHERE excluded.observed_at>=center_telegram_identities.observed_at''',(account,username,seen,source))
 return True

def identity(store,account):
 result=dict(account_id=account,username=None,username_known=False,observed_at=None)
 if store is None:return result
 with store.connection() as db:
  if db.execute("SELECT 1 FROM sqlite_master WHERE name='center_telegram_identities'").fetchone():
   row=db.execute('SELECT username,observed_at FROM center_telegram_identities WHERE account_id=?',(account,)).fetchone()
   if row:result.update(username=row['username'],username_known=True,observed_at=row['observed_at'])
 return result

def username_text(info):
 if info['username']:return '@'+info['username']
 return 'username не задан' if info['username_known'] else 'username ещё не получен'

def latest_startup(store,account):
 if store is None:return None
 with store.connection() as db:
  tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
  if not {'events','managers'}<=tables:return None
  rows=db.execute('''SELECT e.payload,e.received_at,e.subject FROM events e JOIN managers m ON m.account_id=e.account_id
   AND m.subject=e.subject AND m.company_id=e.company_id
   WHERE e.account_id=? AND json_extract(e.payload,'$.data.table')='monitor_events'
   AND json_extract(e.payload,'$.data.row.kind')='startup'
   ORDER BY CAST(json_extract(e.payload,'$.data.row.recorded_at') AS INTEGER) DESC,e.received_at DESC,e.rowid DESC LIMIT 100''',(account,)).fetchall()
 for row in rows:
  try:
   data=json.loads(row['payload']);event=data['data']['row']
   from incident_monitor import validate_bound_event
   validate_bound_event(data,account,row['subject'])
   if not re.fullmatch(r'[0-9]+[.][0-9]+[.][0-9]+',event.get('version','')):continue
   at=event['recorded_at'];received=row['received_at']
   if type(at) is not int or at<0 or at>received+300:continue
   return dict(version=event['version'],started_at=at,received_at=received,run_id=event['run_id'])
  except (ValueError,TypeError,KeyError):continue
 return None

def stamp(value):return datetime.fromtimestamp(value,ZoneInfo('Asia/Dubai')).strftime('%d.%m.%Y %H:%M:%S')

def version_line(store,account):
 event=latest_startup(store,account)
 return ('Последний полученный запуск: '+event['version']+' · '+stamp(event['started_at'])+' (Дубай).'
         if event else 'Версия последнего запуска ещё не получена.')

def register_capture(application,store):
 if store is None:return
 initialize(store)
 from telegram import Update
 from telegram.ext import TypeHandler
 async def capture(update,context):
  if not update.effective_chat or update.effective_chat.type!='private' or not update.effective_user:return
  # Message dates prevent a delayed old update overwriting a newer username.
  at=None
  if not update.callback_query and update.effective_message and update.effective_message.date:
   at=int(update.effective_message.date.timestamp())
  try:remember(store,update.effective_user,observed_at=at)
  except Exception:
   # Display metadata must never prevent leases, encrypted receipts or onboarding.
   import logging
   logging.getLogger(__name__).warning('Telegram identity display update deferred')
 application.add_handler(TypeHandler(Update,capture),group=-100)

async def refresh_existing(bot,store):
 """Read existing private chats; never contact managers or change membership."""
 for member in store.list_managers():
  try:
   chat=await bot.get_chat(member['account_id'])
   if chat.id==member['account_id'] and chat.type=='private':remember(store,chat,source='telegram_get_chat')
  except Exception:pass # Unknown is kept distinct from a confirmed absent username.
  await asyncio.sleep(.1)

def card(store,account):
 from owner_notifications import manager_label
 with store.connection() as db:
  member=db.execute('SELECT * FROM managers WHERE account_id=?',(account,)).fetchone()
  if not member:raise ValueError('Менеджер не найден.')
  profile=None
  if db.execute("SELECT 1 FROM sqlite_master WHERE name='manager_directory'").fetchone():
   profile=db.execute('SELECT * FROM manager_directory WHERE account_id=?',(account,)).fetchone()
 lines=[manager_label(store,account)]
 who=identity(store,account)
 if who['observed_at'] is not None:lines+=['Username проверен: '+stamp(who['observed_at'])+' (Дубай).']
 if profile:lines+=['Номер: '+profile['number'],'Организация: '+profile['department'],'Компания: '+profile['company_name']]
 lines+=[version_line(store,account)]
 details=latest_startup(store,account)
 if details:lines+=['Журнал запуска получен: '+stamp(details['received_at'])+' (Дубай).']
 with store.connection() as db:
  last=db.execute('SELECT max(received_at) FROM events WHERE account_id=? AND subject=? AND company_id=?',
                  (account,member['subject'],member['company_id'])).fetchone()[0]
  failure=db.execute("""SELECT received_at,json_extract(payload,'$.data.row.error_type') AS error_type
      FROM events WHERE account_id=? AND subject=? AND company_id=?
      AND json_extract(payload,'$.data.row.kind')='update_failed'
      ORDER BY received_at DESC LIMIT 1""",(account,member['subject'],member['company_id'])).fetchone()
 if last:lines+=['Последние данные получены: '+stamp(last)+' (Дубай).']
 if last and (not details or last>details['received_at']):
  lines+=['Свежие данные могут поступать без нового события запуска.']
 if failure and (not details or failure['received_at']>=details['received_at']):
  error=failure['error_type']
  label=(' ('+error+')') if isinstance(error,str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}',error) else ''
  lines+=['Сбой обновления: '+stamp(failure['received_at'])+' (Дубай)'+label+'.']
 return '\n'.join(lines)

def register_cards(application,store,admin_id):
 from telegram.ext import CommandHandler,CallbackQueryHandler
 async def show(update,context):
  if update.effective_user.id!=admin_id or update.effective_chat.type!='private':return
  query=update.callback_query
  if query:
   await query.answer();raw=(query.data or '').split(':')[-1];message=query.message
  else:
   raw=context.args[0] if len(context.args)==1 else '';message=update.effective_message
  try:
   if not raw.isdigit():raise ValueError('Карточка менеджера: /manager ID')
   text=card(store,int(raw))
  except ValueError as e:text=str(e)
  await message.reply_text(text)
 application.add_handler(CommandHandler('manager',show))
 application.add_handler(CallbackQueryHandler(show,pattern=r'^center_manager:[0-9]+$'),group=-7)


def enrich_notice(store,text):
 """Refresh only explicit manager identity labels in pending owner notices."""
 from owner_notifications import manager_label
 def identified(match):
  account=int(match[1]);return '(ID '+str(account)+') · '+username_text(identity(store,account))
 text=re.sub(r'\(ID ([0-9]+)\)(?: · (?:@[A-Za-z0-9_]+|username не задан|username ещё не получен))?',identified,text)
 text=re.sub(r'Telegram ID ([0-9]+)',lambda m:manager_label(store,int(m[1])),text)
 text=re.sub(r'Менеджер: ([0-9]+)(?=[. ,]|$)',lambda m:'Менеджер: '+manager_label(store,int(m[1])),text)
 return text


def compact_label(store,account):
 """Keep the complete username and ID visible even in short button captions."""
 return username_text(identity(store,account))+' · ID '+str(account)
