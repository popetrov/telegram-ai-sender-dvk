import argparse
import json
from pathlib import Path

from cryptography.fernet import Fernet
from bitrix_pilot import webhook_url, windows_protect


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_atomic(path, data):
    temporary = path.with_suffix(path.suffix + ".migration-tmp")
    with temporary.open("xb") as file:
        file.write(data)
    temporary.replace(path)


parser = argparse.ArgumentParser()
parser.add_argument("action", choices=("export", "restore"))
parser.add_argument("center", type=Path)
parser.add_argument("envelope", type=Path)
parser.add_argument("key", type=Path)
args = parser.parse_args()
root = args.center.resolve()
state = root / "data" / "access_authority"
config = state / "bitrix-followup-pilot.json"
settings = read_json(config)
if args.action == "export":
    source = (root / settings["webhook_secret"]).resolve()
    clear = windows_protect(source.read_bytes(), encrypt=False)
    webhook_url(clear.decode())
    key = Fernet.generate_key()
    with args.key.open("xb") as file:
        file.write(key)
    with args.envelope.open("xb") as file:
        file.write(Fernet(key).encrypt(clear))
    assert Fernet(key).decrypt(args.envelope.read_bytes()) == clear
else:
    clear = Fernet(args.key.read_bytes()).decrypt(args.envelope.read_bytes())
    webhook_url(clear.decode())
    target = state / "bitrix-webhook.dpapi"
    protected = windows_protect(clear, encrypt=True)
    if windows_protect(protected, encrypt=False) != clear:
        raise RuntimeError("DPAPI round-trip failed")
    write_atomic(target, protected)
    settings["webhook_secret"] = str(target.relative_to(root))
    write_atomic(config, json.dumps(settings, ensure_ascii=False).encode())
    backup = state / "backup.json"
    backup_settings = read_json(backup)
    (root / "backups").mkdir(exist_ok=True)
    backup_settings["directory"] = str(root / "backups")
    write_atomic(backup, json.dumps(backup_settings).encode())
print("Bitrix migration check OK")
