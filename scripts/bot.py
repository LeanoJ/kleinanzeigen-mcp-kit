# /// script
# requires-python = ">=3.12"
# dependencies = ["keyring"]
# ///
"""Manueller Bot-Aufruf für Setup und Fehlersuche (im Alltag: MCP-Server).

    uv run --with keyring scripts/bot.py <befehl> [optionen]

Beispiele:
    uv run --with keyring scripts/bot.py login
    uv run --with keyring scripts/bot.py download --ads=all
    uv run --with keyring scripts/bot.py verify
    uv run --with keyring scripts/bot.py diagnose

- Zugangsdaten kommen aus dem Windows-Anmeldeinformationsspeicher (scripts/set-credentials.py)
  und landen nur in der Umgebung des Bot-Prozesses.
- Immer mit --workspace-mode=portable --config=<projekt>/config.yaml --lang=de.
- Log nach logs/<zeit>-<befehl>-manual.log (sofern kein --logfile angegeben).
- Teilt sich die Lock-Datei .bot.lock mit dem MCP-Server: nie zwei Bot-Prozesse gleichzeitig.
- Schreibende Befehle nur mit expliziten Anzeigen-IDs; --force, all, due, new, changed sind gesperrt.
  Neue Anzeigen veröffentlichst du über den MCP-Server (publish_ad).
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXE = ROOT / "kleinanzeigen-bot.exe"
CONFIG = ROOT / "config.yaml"
LOCK = ROOT / ".bot.lock"
LOG_DIR = ROOT / "logs"

SERVICE = "kleinanzeigen-bot"
ENV_USER = "KLEINANZEIGEN_BOT_USERNAME"
ENV_PASS = "KLEINANZEIGEN_BOT_PASSWORD"

NO_CREDS_NEEDED = {"help", "version", "create-config", "update-check"}
WRITE_COMMANDS = {"publish", "update", "extend", "reserve", "activate", "delete"}
FIXED_OPTIONS = ("--workspace-mode", "--config", "--lang")
ID_LIST = re.compile(r"^\d+(,\d+)*$")


def die(msg: str, code: int = 2) -> None:
    print(f"[bot.py] {msg}", file=sys.stderr)
    sys.exit(code)


# --------------------------------------------------------------------------- Guards


def check_args(command: str, rest: list[str]) -> None:
    for arg in rest:
        if arg == "--force":
            die("--force ist gesperrt (Alias für --ads=all).")
        if arg.split("=", 1)[0] in FIXED_OPTIONS:
            die(f"{arg.split('=', 1)[0]} wird von bot.py fest gesetzt und darf nicht übergeben werden.")

    if command in WRITE_COMMANDS:
        ads = [a.split("=", 1)[1] for a in rest if a.startswith("--ads=")]
        if len(ads) != 1 or not ID_LIST.match(ads[0]):
            die(
                f"'{command}' nur mit genau einem --ads=<ID[,ID...]> (nur Ziffern). "
                "all/due/new/changed und der Standardselektor sind gesperrt. "
                "Neue Anzeigen bitte über den MCP-Server (publish_ad)."
            )


# --------------------------------------------------------------------------- Lock


def _pid_alive(pid: int) -> bool:
    """Prüft, ob ein Prozess läuft (Windows: OpenProcess, NICHT os.kill - das würde ihn beenden)."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def acquire_lock(command: str) -> None:
    for _ in range(2):
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                info = json.loads(LOCK.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {}
            pid = int(info.get("pid", 0) or 0)
            if pid and _pid_alive(pid):
                die(
                    f"Bot läuft bereits (PID {pid}, '{info.get('command')}', seit {info.get('started')}). "
                    f"Hängt er, Prozess beenden und {LOCK.name} löschen.",
                    code=3,
                )
            print(f"[bot.py] Verwaiste Lock-Datei (PID {pid} läuft nicht) - entferne sie.", file=sys.stderr)
            LOCK.unlink(missing_ok=True)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(
                {"pid": os.getpid(), "owner": "scripts/bot.py", "command": command,
                 "started": datetime.now().isoformat(timespec="seconds")},
                f,
            )
        return
    die("Konnte Lock nicht anlegen.", code=3)


def release_lock() -> None:
    try:
        info = json.loads(LOCK.read_text(encoding="utf-8"))
        if info.get("pid") == os.getpid():
            LOCK.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


# --------------------------------------------------------------------------- Credentials


def credential_env() -> dict[str, str]:
    import keyring  # erst hier, damit help/version ohne keyring funktionieren

    user = keyring.get_password(SERVICE, "username")
    pw = keyring.get_password(SERVICE, "password")
    if not user or not pw:
        die("Zugangsdaten fehlen im Anmeldeinformationsspeicher. "
            "Bitte selbst ausführen: uv run --with keyring scripts/set-credentials.py")
    return {ENV_USER: user, ENV_PASS: pw}


# --------------------------------------------------------------------------- Main


def main(argv: list[str]) -> int:
    if not argv:
        argv = ["help"]
    command, rest = argv[0], argv[1:]

    if not EXE.exists():
        die(f"{EXE.name} fehlt - erst scripts/update-bot.ps1 ausführen.")
    check_args(command, rest)

    env = os.environ.copy()
    env.pop(ENV_USER, None)
    env.pop(ENV_PASS, None)
    if command not in NO_CREDS_NEEDED:
        env.update(credential_env())

    args = [str(EXE), command, *rest,
            "--workspace-mode=portable", f"--config={CONFIG}", "--lang=de"]
    if command not in {"help", "version"} and not any(a.startswith("--logfile") for a in rest):
        LOG_DIR.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        args.append(f"--logfile={LOG_DIR / f'{stamp}-{command}-manual.log'}")

    acquire_lock(command)
    try:
        proc = subprocess.Popen(args, cwd=ROOT, env=env)
        del env
        while True:
            try:
                return proc.wait()
            except KeyboardInterrupt:
                # Strg+C geht auch an den Bot (gleiche Konsole); auf sein Ende warten.
                print("\n[bot.py] Strg+C - warte auf Ende des Bots ...", file=sys.stderr)
                time.sleep(0.5)
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
