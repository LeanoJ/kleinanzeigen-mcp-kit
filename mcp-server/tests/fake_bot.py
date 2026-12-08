"""Fake kleinanzeigen-bot für Tests.

Protokolliert jeden Aufruf (argv, Zugangsdaten aus der Env, geladene ad_files, stdin-tty) als JSON-Zeile
in $FAKE_BOT_RECORD und simuliert die Wirkung der Befehle auf die Anzeigendateien.
Schreibt absichtlich Rauschen nach stdout/stderr, um die stdout-Sauberkeit des MCP-Servers zu prüfen.

Steuerung per Env: FAKE_BOT_LIST=empty|garbage|inactive|inactive_expired · FAKE_BOT_FAIL=cmd1,cmd2 · FAKE_BOT_SLEEP=sek · FAKE_BOT_PUBLISH_NOID=1 · FAKE_BOT_NEW_ID=...
"""

import json
import os
import sys
import time
from pathlib import Path

from ruamel.yaml import YAML

yaml = YAML()
yaml.preserve_quotes = True
yaml.width = 4096


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "help"
    opts = dict(a.split("=", 1) for a in argv[1:] if a.startswith("--") and "=" in a)
    config = Path(opts["--config"]) if "--config" in opts else None
    logfile = Path(opts["--logfile"]) if "--logfile" in opts else None

    cfg, patterns, ad_files = {}, [], []
    if config and config.exists():
        cfg = yaml.load(config.read_text(encoding="utf-8")) or {}
        patterns = list(cfg.get("ad_files") or [])
        for p in patterns:
            ad_files += sorted(config.parent.glob(str(p).removeprefix("./")))

    user = os.environ.get("KLEINANZEIGEN_BOT_USERNAME")
    password = os.environ.get("KLEINANZEIGEN_BOT_PASSWORD")
    record = {
        "cmd": cmd,
        "argv": argv,
        "ads": opts.get("--ads"),
        "cwd": os.getcwd(),
        "user": user,
        "password": password,
        "config_name": config.name if config else None,
        "config_keys": sorted(cfg.keys()) if cfg else [],
        "ad_files_patterns": patterns,
        "ad_files": [f.relative_to(config.parent).as_posix() for f in ad_files] if config else [],
        "stdin_isatty": bool(sys.stdin and sys.stdin.isatty()),
    }
    if rec := os.environ.get("FAKE_BOT_RECORD"):
        with open(rec, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    print("FAKE STDOUT NOISE äöü - darf nie im MCP-stdout landen", flush=True)
    print("fake stderr noise", file=sys.stderr, flush=True)

    def log(msg: str, level: str = "INFO") -> None:
        if logfile:
            with logfile.open("a", encoding="utf-8") as fh:
                fh.write(f"2026-01-01 12:00:00,000 [{level}] {msg}\n")

    log(f"Angemeldet als {user}")
    if os.environ.get("FAKE_BOT_PROMPT"):  # wie ainput() des Bots: Prompt ohne Zeilenumbruch, dann auf ENTER warten
        print("[INFO] Captcha vorhanden!", flush=True)
        print("Eine Taste drücken, um fortzufahren...", end="", flush=True)
        input()
        log("weiter nach ENTER")
    if os.environ.get("FAKE_BOT_SLEEP"):
        time.sleep(float(os.environ["FAKE_BOT_SLEEP"]))
    if cmd in os.environ.get("FAKE_BOT_FAIL", "").split(","):
        log("simulierter Fehler", "ERROR")
        return 1

    def load(f: Path):
        return yaml.load(f.read_text(encoding="utf-8"))

    def save(f: Path, data) -> None:
        with f.open("w", encoding="utf-8") as fh:
            yaml.dump(data, fh)

    ids = [int(x) for x in (opts.get("--ads") or "").split(",") if x.isdigit()]

    if cmd == "version":
        print("2026+fake")
    elif cmd in ("help", "update-check", "diagnose"):
        print(f"{cmd} ok")
    elif cmd == "status":
        print(" _ BANNER _\n  Version: fake\n\n[INFO] App Version: fake\nStatus: 2 Anzeigen (fake)")
    elif cmd == "list":
        mode = os.environ.get("FAKE_BOT_LIST", "")
        if mode == "empty":
            print(" _ BANNER _\n[INFO] Erstelle Browser-Sitzung...\nKeine Online-Anzeigen gefunden.")
        elif mode == "garbage":
            print(" _ BANNER _\n[INFO] Erstelle Browser-Sitzung...")
        elif mode == "inactive_expired":
            print(" _ BANNER _\n[INFO] Erstelle Browser-Sitzung...\n"
                  "ID: 3000000001\n  Titel: Online Testanzeige\n  Status: inaktiv\n  Ablaufdatum: 01.01.2020")
        elif mode == "inactive":
            print(" _ BANNER _\n[INFO] Erstelle Browser-Sitzung...\n"
                  "ID: 3000000001\n  Titel: Online Testanzeige\n  Status: inaktiv\n  Ablaufdatum: 01.01.2099")
        else:
            print(" _ BANNER _\n[INFO] Erstelle Browser-Sitzung...\n"
                  "ID: 3000000001\n  Titel: Online Testanzeige\n  Status: Aktiv\n  Ablaufdatum: 01.01.2099")
    elif cmd == "verify":
        log(f"-> {len(ad_files)} Anzeigendateien gefunden")
        log("FERTIG: Keine Konfigurationsfehler gefunden.")
    elif cmd == "publish":
        for f in ad_files:
            data = load(f)
            if data.get("active") is False or data.get("id"):
                continue
            if os.environ.get("FAKE_BOT_PUBLISH_NOID"):
                log("Die Anzeige wurde möglicherweise bereits vor dem Fehler veröffentlicht", "ERROR")
                return 1
            new_id = int(os.environ.get("FAKE_BOT_NEW_ID", "4000000001"))
            data["id"] = new_id
            data["created_on"] = "2026-01-01T12:00:00"
            data["content_hash"] = "fakehash"
            save(f, data)
            log(f" -> ERFOLG: Anzeige mit ID {new_id} veröffentlicht")
    elif cmd == "update":
        for i in ids:
            log(f" -> ERFOLG: Anzeige mit ID {i} aktualisiert")
        if os.environ.get("FAKE_BOT_CRASH_AFTER_SUCCESS"):
            log(" -> Aktualisierung für 'x' konnte nicht bestätigt werden, aber Änderungen sind möglicherweise online", "WARNING")
            log("ConnectionClosedError: no close frame received or sent", "ERROR")
            return 1
        log(f"FERTIG: {len(ids)} Anzeige aktualisiert")
    elif cmd == "delete":
        for f in ad_files:
            data = load(f)
            if data.get("id") in ids:
                data["active"] = False
                save(f, data)
                log(f" -> ERFOLG: Anzeige '{data.get('title')}' (ID: {data['id']}) gelöscht")
    elif cmd in ("extend", "reserve", "activate"):
        for i in ids:
            log(f" -> ERFOLG: Anzeige mit ID {i} {cmd}")
    elif cmd == "update-content-hash":
        for f in ad_files:
            data = load(f)
            data["content_hash"] = "rehashed"
            save(f, data)
    elif cmd == "download":
        target = config.parent / str((cfg.get("download") or {}).get("dir", "./anzeigen")).removeprefix("./")
        d = target / "Neue Sache + Zubehör_5000000001"
        d.mkdir(parents=True, exist_ok=True)
        (d / "ad_5000000001__img1.jpg").write_bytes(b"\xff\xd8fakejpg")
        (d / "ad_5000000001.yaml").write_text(
            "active: true\ntype: OFFER\ntitle: Neue Sache + Zubehör\ndescription: |-\n  Text\n"
            "category: 161/225\nprice: 10\nimages:\n  - ad_5000000001__img1.jpg\nid: 5000000001\n"
            "content_hash: original\n", encoding="utf-8")
        log("FERTIG: 1 Anzeigen heruntergeladen")
    elif cmd == "login":
        log("Manuelle Anmeldung bestätigt.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
