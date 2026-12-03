"""Read-only center view of Finance warm-up status."""
import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3

ZONE = timezone(timedelta(hours=4))
FRESH_SECONDS = 420
SNAPSHOT = re.compile(r"v1_a([uyn])_q(u|[0-9]{1,5})")

def latest(db, account, table, condition="1", args=(), by_observation=False):
    sql = """SELECT received_at,json_extract(payload,'$.data.row') FROM events
             WHERE account_id=? AND json_extract(payload,'$.data.table')=? AND (""" + condition + """)
             """
    order = "json_extract(payload,'$.data.row.recorded_at') DESC, json_extract(payload,'$.data.row.local_sequence') DESC," if by_observation else ""
    sql += " ORDER BY " + order + "received_at DESC,rowid DESC LIMIT 1"
    data = db.execute(sql,(account,table,*args)).fetchone()
    return (data[0],json.loads(data[1])) if data else (None,{})

def state_of(ts, now):
    if ts is None:
        return "unknown"
    return "fresh" if 0 <= now-ts <= FRESH_SECONDS else "stale"

def as_time(ts):
    return datetime.fromtimestamp(ts,ZONE).isoformat() if isinstance(ts,int) and 0 < ts <= 253402300799 else None

def last_connection(db, account):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_notices'").fetchone() is None:
        return None
    row = db.execute("""SELECT max(n.created_at) FROM owner_notices n
                        JOIN managers m ON n.notice_key GLOB ('connected:' || m.subject || ':*')
                        WHERE m.account_id=?""", (account,)).fetchone()
    return row[0] if row else None

def project(db, account, now, claims=0, sent=0):
    monitor="monitor_events"
    kind="json_extract(payload,'$.data.row.kind')"
    heartbeat=latest(db,account,monitor,kind+"='heartbeat'",by_observation=True)
    startup=latest(db,account,monitor,kind+"='startup'",by_observation=True)
    collector=latest(db,account,"report_health")
    startup_observed=startup[1].get("recorded_at",0)
    heartbeat_observed=heartbeat[1].get("recorded_at",0)
    active_run=(startup if startup_observed >= heartbeat_observed else heartbeat)[1].get("run_id")
    if active_run and heartbeat[1].get("run_id")!=active_run:
        heartbeat=(None,{})
    received,snap=latest(db,account,monitor,kind+"='monitor_warning' AND json_extract(payload,'$.data.row.source')='finance_warmup_status' AND json_extract(payload,'$.data.row.run_id')=?",(active_run,),by_observation=True)
    installation=latest(db,account,monitor,kind+"='installation_snapshot' AND json_extract(payload,'$.data.row.run_id')=?",(active_run,),by_observation=True)[1]
    lease = last_connection(db, account)
    observed = (startup if startup[1].get("run_id") == active_run else (None, {}))[1]
    observed_at = observed.get("recorded_at")
    observed_version = observed.get("version")
    boot_pending = lease is not None and lease > max(
        observed_at or 0, heartbeat[1].get("recorded_at", 0))
    main_state = state_of(heartbeat[1].get("recorded_at"), now)
    data={"main":{"state":main_state,"heartbeat":as_time(heartbeat[1].get("recorded_at")),
                  "observed_version":observed_version,"observed_at":as_time(observed_at),
                  "observed_run":active_run,
                  "current_version":observed_version if main_state=="fresh" and not boot_pending else None,
                  "monitor_after_connection":"pending" if boot_pending else "observed" if observed_at else "unknown"},
          "connection":{"state":state_of(lease,now),"confirmed_at":as_time(lease)},
          "collector":{"state":state_of(collector[0],now),"received_at":as_time(collector[0]),"connected":collector[1].get("connected")},
          "warmup":{"state":"unknown","claims_today":claims,"confirmed_today":sent}}
    if not snap or boot_pending:
        return data
    info=SNAPSHOT.fullmatch(snap.get("operation",""))
    status=data["warmup"]
    if not info:
        status["state"]="unsupported"
        return data
    status["state"]=state_of(snap.get("recorded_at"),now)
    if active_run and snap.get("run_id")!=active_run:
        status["state"]="previous_run"
    assigned,q=info.groups()
    status.update(schema_version=1,run_id=snap.get("run_id"),sequence=snap.get("local_sequence"),
                  observed_at=as_time(snap.get("recorded_at")),received_at=as_time(received),
                  version=snap.get("version"),installation=installation.get("folder_id"),auto_assigned={"u":None,"y":True,"n":False}[assigned],
                  last_step=snap.get("stage"),queue_count=None if q=="u" else int(q),
                  blocker=snap.get("reason_code"),cooldown_until=as_time(snap.get("count")) if snap.get("reason_code")=="cooldown_active" else None)
    return data

def main():
    from finance_daily_balance import TEAM
    import time
    root=Path("data/access_authority")
    day=int(datetime.now(ZONE).replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    claims=Counter()
    for p in (root/"bitrix-followup-claims").iterdir():
        try:
            row=json.loads(p.read_text("utf-8"))
            if row["created"]>=day:claims[row["account"]]+=1
        except (ValueError,KeyError,OSError,TypeError):
            continue
    with sqlite3.connect((root/"authority.sqlite").resolve().as_uri()+"?mode=ro",uri=True) as db:
        for owner,account in TEAM.items():
            events=db.execute("""SELECT json_extract(payload,'$.data.table'),json_extract(payload,'$.data.row')
                FROM events WHERE account_id=? AND received_at>=? AND
                json_extract(payload,'$.data.table') in ('messages','dialogue_messages')""",(account,day))
            delivered=set()
            for table,value in events:
                row=json.loads(value or "{}")
                text=str(row.get("text") or "")
                if not re.match(r"^Здравствуйте!\s+(?:Ирина|Николай|Виктория|Анастасия|Наталия|Наталья),\s*ДВК Финанс\.",text):
                    continue
                stamp=row.get("sent_at")
                from service_reports import epoch
                if (epoch(stamp) or 0)<day:continue
                mid=(row.get("telegram_message_id") if table=="messages" and row.get("status")=="sent"
                     else row.get("telegram_id") if table=="dialogue_messages" and row.get("direction")=="outgoing" else None)
                if mid:delivered.add(str(mid))
            print(json.dumps({"owner":owner,**project(db,account,int(time.time()),claims[account],len(delivered))},ensure_ascii=False))

if __name__=="__main__":
    main()


