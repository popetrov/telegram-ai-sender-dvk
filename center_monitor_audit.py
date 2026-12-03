"""Metadata-only operational audit for the center's monitor transport."""
import json
import logging
import re
import time

log = logging.getLogger("center_monitor_audit")
IDENTIFIER = re.compile(r"[a-f0-9]{32}")

def identifier(value):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None

def identity(data, event_id):
    """Return only bounded IDs, never arbitrary fields from untrusted input."""
    identity = {"event_id": identifier(event_id), "installation": None, "run_id": None}
    if not isinstance(data, dict):
        return identity, False
    identity["installation"] = identifier(data.get("installation"))
    item = data.get("data")
    if not isinstance(item, dict):
        return identity, False
    row = item.get("row")
    table = item.get("table")
    if table == "monitor_events":
        if isinstance(row, dict):
            identity["run_id"] = identifier(row.get("run_id"))
        return identity, True
    if table == "sync_batch" and isinstance(row, dict) and isinstance(row.get("events"), list):
        monitored = False
        runs = set()
        for member in row["events"][:128]:
            item = member.get("data") if isinstance(member, dict) else None
            if isinstance(item, dict) and item.get("table") == "monitor_events":
                monitored = True
                meta = item.get("row")
                runs.add(identifier(meta.get("run_id")) if isinstance(meta, dict) else None)
        if len(runs) == 1:
            identity["run_id"] = runs.pop()
        return identity, monitored
    return identity, False

def audit(action, account, *, stage, error=None, **identity):
    row = dict(action=action, account=account, stage=stage, received_at=int(time.time()), **identity)
    if error is not None:
        row["error_class"] = type(error).__name__
    log.log(logging.WARNING if action.endswith("failed") or action.endswith("rejected")
            else logging.INFO, "%s", json.dumps(row, separators=(",", ":")))
