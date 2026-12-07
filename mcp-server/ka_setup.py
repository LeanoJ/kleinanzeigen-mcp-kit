"""Einrichtung im Container (Unraid-Konsole):  ka-setup auth | credentials | status | init

- auth         Login für Claude: Passwort + TOTP (QR-Code für die Authenticator-App)
- credentials  kleinanzeigen.de-Zugangsdaten für den Bot (Datei mit Rechten 600)
- status       zeigt, was eingerichtet ist (keine Werte)
- init         leeres Datenverzeichnis anlegen (config.yaml-Vorlage, Ordner, Git) - nur wenn KA_ROOT leer ist
Werte werden nie ausgegeben oder geloggt.
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

from auth import AuthConfig, hash_password, new_totp_secret, otpauth_uri, totp_match

ROOT = Path(os.environ.get("KA_ROOT", "/mnt/data/kleinanzeigen"))
STATE = Path(os.environ.get("KA_STATE_DIR", "/mnt/data/state"))
AUTH_FILE = Path(os.environ.get("KA_AUTH_FILE") or STATE / "auth.json")
CRED_FILE = Path(os.environ.get("KA_CREDENTIALS_FILE", "/mnt/data/secrets/credentials.env"))
SKELETON = Path(os.environ.get("KA_SKELETON") or Path(__file__).parent / "skeleton")


def _ask_secret(prompt: str, confirm: bool = True, min_len: int = 1) -> str:
    while True:
        value = getpass.getpass(prompt)
        if len(value) < min_len:
            print(f"Mindestens {min_len} Zeichen.")
            continue
        if confirm and getpass.getpass("Wiederholen: ") != value:
            print("Stimmt nicht überein, nochmal.")
            continue
        return value


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    tmp.replace(path)


def cmd_auth() -> int:
    if AUTH_FILE.exists() and input(f"{AUTH_FILE} existiert. Neu einrichten (alte Anmeldungen werden ungültig)? [j/N] ").lower() != "j":
        return 1
    password = _ask_secret("Neues Login-Passwort für Claude (min. 12 Zeichen): ", min_len=12)
    secret = new_totp_secret()
    uri = otpauth_uri(secret)
    print("\nIn der Authenticator-App (z. B. Aegis, 2FAS, Google/Microsoft Authenticator) scannen:\n")
    try:
        import qrcode

        qr = qrcode.QRCode(border=1)
        qr.add_data(uri)
        qr.print_ascii(invert=True)
    except ImportError:
        print("(qrcode nicht installiert)")
    print(f"\nOder manuell eingeben - Schlüssel: {secret}\n")
    for _ in range(3):
        code = input("Zur Kontrolle den aktuellen 6-stelligen Code eingeben: ")
        if totp_match(secret, code) is not None:
            break
        print("Code passt nicht (Uhrzeit auf Handy/Server prüfen).")
    else:
        print("Abgebrochen, nichts gespeichert.")
        return 1
    AuthConfig(hash_password(password), secret, secrets.token_hex(32)).save(AUTH_FILE)
    (STATE / "oauth-state.json").unlink(missing_ok=True)  # alte Tokens verwerfen
    print(f"Gespeichert: {AUTH_FILE}. Container neu starten, damit der Login aktiv wird.")
    return 0


def cmd_credentials() -> int:
    user = input("kleinanzeigen.de E-Mail/Benutzername: ").strip()
    if not user:
        return 1
    pw = _ask_secret("kleinanzeigen.de Passwort (unsichtbar): ")
    _write_private(CRED_FILE, f"KLEINANZEIGEN_BOT_USERNAME={user}\nKLEINANZEIGEN_BOT_PASSWORD={pw}\n")
    del pw
    print(f"Gespeichert: {CRED_FILE} (nur für den Container-Nutzer lesbar).")
    return 0


def cmd_status() -> int:
    def mark(ok: bool) -> str:
        return "ok" if ok else "FEHLT"
    print(f"Login (auth.json)       : {mark(AUTH_FILE.is_file())}  {AUTH_FILE}")
    print(f"Bot-Zugangsdaten        : {mark(CRED_FILE.is_file())}  {CRED_FILE}")
    print(f"Datenverzeichnis        : {mark((ROOT / 'config.yaml').is_file())}  {ROOT}")
    print(f"Git-Repo                : {mark((ROOT / '.git').exists())}")
    print(f"Browserprofil (Login)   : {mark((ROOT / '.browser-profile').exists())}")
    for var in ("KA_PUBLIC_URL", "KA_DESKTOP_URL", "KA_COOKIE_DOMAIN"):
        print(f"{var:<24}: {os.environ.get(var) or '-'}")
    return 0


def cmd_init() -> int:
    if (ROOT / "config.yaml").exists():
        print(f"{ROOT} ist schon eingerichtet.")
        return 0
    ROOT.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SKELETON, ROOT, dirs_exist_ok=True)
    for d in ("anzeigen", "eingang", "logs"):
        (ROOT / d).mkdir(exist_ok=True)
    if not (ROOT / ".git").exists():
        subprocess.run(["git", "init", "-q", "-b", "main", str(ROOT)], check=False)
    print(f"Angelegt: {ROOT}. Kontaktdaten in config.yaml (ad_defaults.contact) eintragen.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="ka-setup", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["auth", "credentials", "status", "init"])
    args = p.parse_args()
    if args.command in ("auth", "credentials") and not sys.stdin.isatty():
        print("Bitte interaktiv in der Container-Konsole ausführen.")
        return 2
    return {"auth": cmd_auth, "credentials": cmd_credentials, "status": cmd_status, "init": cmd_init}[args.command]()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        sys.exit(130)
