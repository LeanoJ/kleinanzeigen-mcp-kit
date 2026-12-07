# /// script
# requires-python = ">=3.12"
# dependencies = ["keyring"]
# ///
"""Speichert die kleinanzeigen.de-Zugangsdaten im Windows-Anmeldeinformationsspeicher.

Aufruf (in einem EIGENEN Terminal, nicht über Claude):
    uv run --with keyring scripts/set-credentials.py            # setzen / überschreiben
    uv run --with keyring scripts/set-credentials.py --check    # nur prüfen, ob vorhanden
    uv run --with keyring scripts/set-credentials.py --delete   # entfernen

Die Werte werden nie ausgegeben, geloggt oder in Dateien geschrieben.
"""

from __future__ import annotations

import argparse
import getpass
import sys

import keyring
import keyring.errors

SERVICE = "kleinanzeigen-bot"
KEY_USERNAME = "username"
KEY_PASSWORD = "password"


def _assert_secure_backend() -> None:
    backend = keyring.get_keyring()
    name = f"{type(backend).__module__}.{type(backend).__name__}"
    if "Windows" not in name and "WinVault" not in name:
        sys.exit(
            f"Abbruch: unerwartetes keyring-Backend '{name}'. "
            "Erwartet wird der Windows-Anmeldeinformationsspeicher."
        )


def _present(key: str) -> bool:
    return keyring.get_password(SERVICE, key) is not None


def cmd_check() -> int:
    for key in (KEY_USERNAME, KEY_PASSWORD):
        print(f"{SERVICE}/{key}: {'vorhanden' if _present(key) else 'FEHLT'}")
    return 0 if all(_present(k) for k in (KEY_USERNAME, KEY_PASSWORD)) else 1


def cmd_delete() -> int:
    for key in (KEY_USERNAME, KEY_PASSWORD):
        try:
            keyring.delete_password(SERVICE, key)
            print(f"{SERVICE}/{key}: entfernt")
        except keyring.errors.PasswordDeleteError:
            print(f"{SERVICE}/{key}: war nicht vorhanden")
    return 0


def cmd_set() -> int:
    if not sys.stdin.isatty():
        sys.exit("Abbruch: bitte in einem interaktiven Terminal ausführen.")

    print("Zugangsdaten für kleinanzeigen.de (Abbruch mit Strg+C)")
    username = input("E-Mail / Benutzername: ").strip()
    if not username:
        sys.exit("Abbruch: leerer Benutzername.")

    password = getpass.getpass("Passwort (unsichtbar): ")
    if not password:
        sys.exit("Abbruch: leeres Passwort.")
    if getpass.getpass("Passwort wiederholen: ") != password:
        sys.exit("Abbruch: Passwörter stimmen nicht überein. Nichts gespeichert.")

    keyring.set_password(SERVICE, KEY_USERNAME, username)
    keyring.set_password(SERVICE, KEY_PASSWORD, password)
    del username, password

    print(f"Gespeichert im Windows-Anmeldeinformationsspeicher (Dienst '{SERVICE}').")
    return cmd_check()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="nur prüfen, ob Einträge vorhanden sind")
    group.add_argument("--delete", action="store_true", help="Einträge entfernen")
    args = parser.parse_args()

    _assert_secure_backend()
    if args.check:
        return cmd_check()
    if args.delete:
        return cmd_delete()
    return cmd_set()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAbgebrochen, nichts geändert.")
        sys.exit(130)
