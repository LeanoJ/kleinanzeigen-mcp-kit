"""Kleiner Browser-Zugang zum angemeldeten Bot-Profil (Chromium, DevTools-Protokoll).

Startet Chromium mit demselben Profil wie der Bot, öffnet eine Seite, führt darin JavaScript aus und schließt
den Browser wieder. Nur unter ``Runner.exclusive()`` benutzen: Bot und Server dürfen das Profil nie gleichzeitig
öffnen. Der DevTools-Port lauscht wie beim Bot nur auf 127.0.0.1. Das Profil selbst wird hier nie gelesen.

Fehlermeldungen sind feste Texte ohne Seiteninhalte (sie landen im Protokoll des MCP-SDK).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from websockets.exceptions import WebSocketException
from websockets.sync.client import ClientConnection, connect

from runner import ENV_PASS, ENV_USER, kill_tree

BINARIES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")


class BrowserError(RuntimeError):
    """Browser nicht nutzbar. ``in_page``: die Seite hat während des Aufrufs gewechselt (Lesen darf wiederholt werden)."""

    def __init__(self, message: str, *, in_page: bool = False):
        super().__init__(message)
        self.in_page = in_page


def launch_settings(config_path: Path) -> dict[str, Any]:
    """Browser-Einstellungen des Bots (config.yaml -> browser), damit dasselbe angemeldete Profil benutzt wird."""
    data = YAML(typ="safe").load(config_path.read_text(encoding="utf-8")) or {}
    browser = data.get("browser") or {}
    profile = str(browser.get("user_data_dir") or "").strip()
    if not profile or browser.get("use_private_window"):
        raise BrowserError("Für Nachrichten braucht config.yaml ein festes Browserprofil "
                           "(browser.user_data_dir gesetzt, use_private_window: false).")
    binary = str(browser.get("binary_location") or "").strip() or next(filter(None, map(shutil.which, BINARIES)), None)
    if not binary:
        raise BrowserError("Kein Chromium gefunden.")
    args = [a for a in (browser.get("arguments") or []) if not str(a).startswith(("--user-data-dir", "--remote-debugging"))]
    if browser.get("profile_name"):
        args.append(f"--profile-directory={browser['profile_name']}")
    return {"binary": binary, "user_data_dir": (config_path.parent / profile).resolve(), "args": args}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class BrowserPage:
    """Ein Chromium-Fenster mit einem Tab. Als Context-Manager benutzen."""

    def __init__(self, binary: str, user_data_dir: Path, args: list[str] | None = None, start_timeout: float = 20):
        self.binary = binary
        self.user_data_dir = user_data_dir
        self.args = list(args or [])
        self.start_timeout = start_timeout
        self._proc: subprocess.Popen | None = None
        self._ws: ClientConnection | None = None
        self._next_id = 0

    # ------------------------------------------------------------------ lifecycle

    def __enter__(self) -> BrowserPage:
        port = _free_port()
        cmd = [self.binary, f"--remote-debugging-port={port}", f"--user-data-dir={self.user_data_dir}",
               "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--disable-sync",
               "--disable-session-crashed-bubble", "--disable-dev-shm-usage", "--log-level=3", *self.args, "about:blank"]
        env = {k: v for k, v in os.environ.items() if k not in (ENV_USER, ENV_PASS)}
        try:
            self._proc = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
            self._connection = connect(self._page_url(port), max_size=None, open_timeout=10)
            self._ws = self._connection.__enter__()
        except BaseException as exc:
            self._stop()
            if isinstance(exc, (OSError, WebSocketException)):
                raise BrowserError("Browser konnte nicht gestartet werden.") from None
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop()

    def _page_url(self, port: int) -> str:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # nie über einen Proxy
        deadline = time.monotonic() + self.start_timeout
        while time.monotonic() < deadline:
            if (code := self._proc.poll()) is not None:
                if code != 0:
                    raise BrowserError(f"Der Browser hat sich beim Start beendet (Code {code}). Läuft der Web-Desktop? "
                                       "Sonst den Container neu starten.")
                # Chromium reicht an ein schon offenes Fenster mit demselben Profil weiter und beendet sich sofort.
                raise BrowserError("Das Browserprofil ist gerade in Benutzung. Offene Browserfenster im Web-Desktop "
                                   "schließen und erneut versuchen.")
            try:
                with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                    pages = [t for t in json.load(resp) if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if pages:
                    return pages[0]["webSocketDebuggerUrl"]
            except (OSError, ValueError):
                pass
            time.sleep(0.2)
        raise BrowserError("Browser ist nicht rechtzeitig gestartet.")

    def _stop(self) -> None:
        """Sauber schließen (Cookies werden gesichert), erst danach hart beenden."""
        if self._ws is not None:
            try:
                self._command("Browser.close", timeout=5)
            except BrowserError:
                pass
            try:
                self._connection.__exit__(None, None, None)
            except (OSError, WebSocketException):
                pass
            self._ws = None
        if self._proc is not None:
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                kill_tree(self._proc)
                self._proc.wait(timeout=10)
            self._proc = None

    # ------------------------------------------------------------------ DevTools

    def _command(self, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        self._next_id += 1
        wanted = self._next_id
        deadline = time.monotonic() + timeout
        try:
            self._ws.send(json.dumps({"id": wanted, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(self._ws.recv(timeout=max(0.01, deadline - time.monotonic())))
                if msg.get("id") == wanted:
                    break
        except TimeoutError:
            raise BrowserError("Der Browser hat nicht rechtzeitig geantwortet.") from None
        except (OSError, WebSocketException):
            raise BrowserError("Verbindung zum Browser abgebrochen.") from None
        if "error" in msg:
            raise BrowserError("Die Seite wurde während des Aufrufs neu geladen.", in_page=True)
        return msg.get("result") or {}

    def evaluate(self, expression: str, timeout: float = 30) -> Any:
        res = self._command("Runtime.evaluate", {"expression": expression, "awaitPromise": True, "returnByValue": True},
                            timeout)
        if "exceptionDetails" in res:
            raise BrowserError("Das Skript in der Seite ist fehlgeschlagen.")
        return (res.get("result") or {}).get("value")

    def call(self, function: str, *args: Any, timeout: float = 30) -> Any:
        """JavaScript-Funktion mit JSON-Argumenten in der Seite aufrufen (Argumente nie in Code einbauen)."""
        return self.evaluate(f"({function})(...{json.dumps(list(args))})", timeout)

    def goto(self, url: str, origin: str, timeout: float = 30) -> bool:
        """Seite öffnen. True, sobald sie unter ``origin`` geladen ist; False, wenn sie woanders endet (z. B. Login)."""
        self._command("Page.navigate", {"url": url}, timeout)
        deadline = time.monotonic() + timeout
        elsewhere_since: float | None = None
        while time.monotonic() < deadline:
            try:
                here, state = self.evaluate("[location.origin, document.readyState]", 10) or [None, None]
            except BrowserError as exc:
                if not exc.in_page:
                    raise
                here, state = None, None
            if here == origin and state in ("interactive", "complete"):
                return True
            if here not in (None, "null", origin) and state == "complete":  # Weiterleitungen kurz auslaufen lassen
                elsewhere_since = elsewhere_since or time.monotonic()
                if time.monotonic() - elsewhere_since > 4:
                    return False
            else:
                elsewhere_since = None
            time.sleep(0.25)
        return False
