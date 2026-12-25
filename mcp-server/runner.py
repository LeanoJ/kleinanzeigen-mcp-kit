"""Bot-Aufruf für den MCP-Server: Leitplanken, Lock, Zugangsdaten, Scoped Config, Logs.

Grundsätze
- Bot-Ausgaben landen nie auf dem stdout des Servers. Modi:
  * console (Windows): eigenes Konsolenfenster, dort ENTER bei Captcha/SMS/Paketauswahl.
  * pty (Linux/Container): stdin = Pseudo-Terminal, Ausgabe live gelesen; Rückfragen erkennt der
    Server (BotSession.waiting_prompt) und bot_continue schickt ENTER. Browser auf dem Web-Desktop.
  * pipe: nicht interaktiv (lokale Befehle, ``list``).
- Zugangsdaten kommen aus ``keyring`` (Windows) oder einer Secret-Datei (Container, KA_CREDENTIALS_FILE)
  und landen ausschließlich in der Env des Bot-Prozesses.
- Nie zwei Bot-Prozesse gleichzeitig (``.bot.lock``, kompatibel mit scripts/bot.py).
- Jede schreibende Aktion läuft gegen eine temporäre Config, deren ``ad_files`` NUR die
  Zieldatei(en) enthält. Sammel-Selektoren (all/due/changed) und ``--force`` sind gesperrt.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ruamel.yaml import YAML

LOG = logging.getLogger("kleinanzeigen.runner")

ENV_USER = "KLEINANZEIGEN_BOT_USERNAME"
ENV_PASS = "KLEINANZEIGEN_BOT_PASSWORD"
KEYRING_SERVICE = "kleinanzeigen-bot"

# Befehle, die einen Browser öffnen und ggf. auf eine Taste warten (Captcha, SMS, Paketauswahl)
CONSOLE_COMMANDS = frozenset({"publish", "update", "extend", "reserve", "activate", "delete", "download", "login"})
# Befehle, die ihr Ergebnis auf stdout schreiben bzw. rein lokal sind -> Pipes
PIPE_COMMANDS = frozenset({"verify", "status", "list", "version", "update-check", "update-content-hash", "diagnose", "help"})
WRITE_COMMANDS = frozenset({"publish", "update", "extend", "reserve", "activate", "delete"})
# Befehle, die zwingend eine Scoped Config brauchen
SCOPED_REQUIRED = WRITE_COMMANDS | {"update-content-hash"}
NO_CREDS = frozenset({"help", "version"})
ALLOWED_EXTRA = frozenset({"-v", "--verbose", "--keep-old"})

ID_LIST = re.compile(r"^\d+(,\d+)*$")
TIMESTAMP_PREFIX = re.compile(r"^\d{4}-\d\d-\d\d (\d\d:\d\d:\d\d),\d+ ")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

HINTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"möglicherweise bereits vor dem Fehler veröffentlicht|may have succeeded", re.I),
     "ACHTUNG: Ergebnis unsicher - die Anzeige ist evtl. trotzdem online. NICHT wiederholen, erst mit bot_status prüfen."),
    (re.compile(r"Bestellformular|Payment form", re.I),
     "Bezahlformular erkannt! Nichts bezahlen - Vorgang im Browser abbrechen."),
    (re.compile(r"konnte nicht bestätigt werden|Could not confirm", re.I),
     "Nachkontrolle des Bots ohne Bestätigung - die Änderung ist meist trotzdem online (siehe ERFOLG-Zeile). "
     "Mit bot_status bzw. im Browser prüfen, NICHT wiederholen."),
    (re.compile(r"ConnectionClosedError|no close frame|Browser.*(geschlossen|closed)", re.I),
     "Verbindung zum Bot-Browser abgebrochen (Browserfenster geschlossen?). Browser- und Konsolenfenster offen "
     "lassen, bis sie sich von selbst schließen."),
    (re.compile(r"Captcha", re.I),
     "Captcha: im Browser (Web-Desktop bzw. Bot-Browserfenster) lösen, danach weiter: bot_continue "
     "bzw. Taste im Bot-Konsolenfenster."),
    (re.compile(r"SMS|Geräteverifizierung|device verification|E-Mail-Verifizierung", re.I),
     "Login-Bestätigung (SMS/Gerät/E-Mail) nötig: im Browser bestätigen, danach weiter: bot_continue "
     "bzw. ENTER im Bot-Konsolenfenster."),
    (re.compile(r"Paket auswählen|package selection|Paketauswahl", re.I),
     "Paketauswahl: im Browser das kostenlose Paket wählen und veröffentlichen, danach weiter (bot_continue/ENTER)."),
    (re.compile(r"interaktive[sn]? Terminal|interactive terminal|nicht eingeloggt|Anmeldung fehlgeschlagen|login failed|Login konnte nicht", re.I),
     "Login nötig: bot_login ausführen (öffnet den Browser zur Anmeldung) und danach erneut versuchen."),
]

# Bot wartet auf eine Taste (ainput-Prompts des Bots, deutsch und englisch)
PROMPT_RE = re.compile(r"(EINGABETASTE drücken[^\n]*|Eine Taste drücken[^\n]*|Enter drücken[^\n]*|"
                       r"Press ENTER[^\n]*|Press a key[^\n]*|press Enter[^\n]*)", re.I)


class BotSession:
    """Handle auf einen laufenden Bot-Prozess: Live-Ausgabe, Rückfrage-Erkennung, ENTER senden."""

    def __init__(self, command: str, mode: str, logfile: Path):
        self.command = command
        self.mode = mode
        self.logfile = logfile
        self.started = time.time()
        self.finished = False
        self.waiting_prompt: str | None = None
        self._proc: subprocess.Popen | None = None
        self._master: int | None = None
        self._lines: list[str] = []
        self._partial = ""
        self._lock = threading.Lock()

    def _feed(self, text: str) -> None:
        with self._lock:
            text = ANSI.sub("", text).replace("\r\n", "\n")
            buf = self._partial + text
            *full, self._partial = buf.split("\n")
            self._lines.extend(line for line in full if line.strip())
            del self._lines[:-200]
            m = PROMPT_RE.search(self._partial) or (PROMPT_RE.search(full[-1]) if full else None)
            if m:
                self.waiting_prompt = m.group(1).strip()
            elif full:
                self.waiting_prompt = None

    @property
    def can_send_enter(self) -> bool:
        return self._master is not None and not self.finished

    def send_enter(self) -> bool:
        if not self.can_send_enter:
            return False
        os.write(self._master, b"\n")
        with self._lock:
            self.waiting_prompt = None
            self._partial = ""
        return True

    def recent(self, n: int = 15) -> list[str]:
        with self._lock:
            lines = self._lines + ([self._partial] if self._partial.strip() else [])
            return [TIMESTAMP_PREFIX.sub(r"\1 ", ln) for ln in lines[-n:]]


def file_credentials(path: Path) -> dict[str, str]:
    """Secret-Datei im Env-Format (KLEINANZEIGEN_BOT_USERNAME=..., KLEINANZEIGEN_BOT_PASSWORD=...)."""
    if not path.is_file():
        raise BotGuardError(f"Zugangsdaten-Datei fehlt ({path}). Im Container einrichten: ka-setup credentials")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise BotGuardError(f"Zugangsdaten-Datei {path} ist für andere lesbar - bitte chmod 600.")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    user, pw = values.get(ENV_USER), values.get(ENV_PASS)
    if not user or not pw:
        raise BotGuardError(f"{path} enthält nicht beide Werte {ENV_USER} und {ENV_PASS}.")
    return {ENV_USER: user, ENV_PASS: pw}


class BotGuardError(ValueError):
    """Aufruf verletzt eine Leitplanke und wurde NICHT ausgeführt."""


class BotBusyError(RuntimeError):
    """Es läuft bereits ein Bot-Prozess."""


@dataclass
class RunResult:
    command: str
    ok: bool
    exit_code: int | None
    duration_s: float
    log_file: str | None
    tail: list[str]
    output: str = ""
    hints: list[str] = field(default_factory=list)
    timed_out: bool = False
    mode: str = "pipe"

    def as_dict(self) -> dict:
        d = {
            "command": self.command,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "duration_s": round(self.duration_s, 1),
            "log_file": self.log_file,
            "mode": self.mode,
            "tail": self.tail,
        }
        if self.output:
            d["output"] = self.output
        if self.hints:
            d["hints"] = self.hints
        if self.timed_out:
            d["timed_out"] = True
        return d


def keyring_credentials() -> dict[str, str]:
    import keyring

    user = keyring.get_password(KEYRING_SERVICE, "username")
    pw = keyring.get_password(KEYRING_SERVICE, "password")
    if not user or not pw:
        raise BotGuardError(
            "Zugangsdaten fehlen im Windows-Anmeldeinformationsspeicher. "
            "Bitte selbst ausführen: uv run --with keyring scripts/set-credentials.py"
        )
    return {ENV_USER: user, ENV_PASS: pw}


def decode_output(data: bytes) -> str:
    """Bot-Ausgabe tolerant dekodieren (die EXE schreibt in Pipes teils cp1252)."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def pid_alive(pid: int) -> bool:
    """Prozess läuft? Unter Windows per OpenProcess - os.kill(pid, 0) würde ihn BEENDEN."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return
    try:  # eigene Prozessgruppe (start_new_session) -> Bot samt Chromium beenden
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        proc.kill()


def default_console_mode() -> bool:
    if os.environ.get("KA_CONSOLE_MODE") is not None:
        return os.environ["KA_CONSOLE_MODE"] not in {"0", "false", "no"}
    return os.name == "nt"


@dataclass
class Runner:
    root: Path
    bot_cmd: list[str]
    config_name: str = "config.yaml"
    timeout_s: float = 15 * 60
    console_mode: bool = field(default_factory=default_console_mode)
    tail_lines: int = 60
    credentials: Callable[[], dict[str, str]] = keyring_credentials
    interactive: bool = field(default_factory=lambda: os.environ.get("KA_INTERACTIVE", "1") not in {"0", "false", "no"})

    _thread_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    # ------------------------------------------------------------------ paths

    @property
    def config_path(self) -> Path:
        return self.root / self.config_name

    @property
    def lock_path(self) -> Path:
        return self.root / ".bot.lock"

    @property
    def log_dir(self) -> Path:
        return self.root / "logs"

    @classmethod
    def from_env(cls, root: Path) -> Runner:
        raw = os.environ.get("KA_BOT_CMD")
        if raw:
            bot_cmd = json.loads(raw)
        elif os.name == "nt":
            bot_cmd = [str(root / "kleinanzeigen-bot.exe")]
        else:  # Container: Binary aus dem offiziellen Image
            bot_cmd = ["/opt/kleinanzeigen-bot"] if Path("/opt/kleinanzeigen-bot").exists() else [str(root / "kleinanzeigen-bot")]
        timeout = float(os.environ.get("KA_BOT_TIMEOUT_S", 15 * 60))
        cred_file = os.environ.get("KA_CREDENTIALS_FILE")
        creds = (lambda: file_credentials(Path(cred_file))) if cred_file else keyring_credentials
        return cls(root=root, bot_cmd=bot_cmd, timeout_s=timeout, credentials=creds)

    def cleanup_stale_files(self) -> list[str]:
        """Übrig gebliebene Scoped Configs / Verify-Kopien (z. B. nach Absturz) entfernen."""
        removed = []
        if self._lock_holder_alive():
            return removed
        candidates = list(self.root.glob(".scoped-*.yaml")) + list((self.root / "anzeigen").glob("*/.verify-*.yaml"))
        for p in candidates:
            p.unlink(missing_ok=True)
            removed.append(p.relative_to(self.root).as_posix())
        return removed

    # ------------------------------------------------------------------ guards

    def validate(self, command: str, ads: str | None, scoped_files: Sequence[Path] | None,
                 extra: Sequence[str]) -> None:
        if command not in CONSOLE_COMMANDS | PIPE_COMMANDS:
            raise BotGuardError(f"Unbekannter oder nicht freigegebener Befehl: {command}")
        for arg in extra:
            if arg not in ALLOWED_EXTRA:
                raise BotGuardError(f"Option nicht erlaubt: {arg}")
        if command in SCOPED_REQUIRED and not scoped_files:
            raise BotGuardError(f"'{command}' nur mit Scoped Config (konkrete Anzeigendatei) erlaubt.")

        if command == "publish":
            if ads != "new":
                raise BotGuardError("publish nur mit --ads=new (in Scoped Config mit genau einer Anzeige).")
            if len(scoped_files or []) != 1:
                raise BotGuardError("publish betrifft immer genau eine Anzeige.")
        elif command in WRITE_COMMANDS:
            if not ads or not ID_LIST.match(ads):
                raise BotGuardError(f"'{command}' nur mit expliziten Anzeigen-IDs (all/due/changed gesperrt).")
        elif command == "download":
            if ads != "new":
                raise BotGuardError("download nur mit --ads=new (all/IDs würden bestehende Ordner ersetzen).")
        elif ads is not None:
            raise BotGuardError(f"'{command}' akzeptiert keinen --ads-Selektor.")

        for f in scoped_files or []:
            f = Path(f).resolve()
            anz = (self.root / "anzeigen").resolve()
            if anz not in f.parents or {"_archiv", "_abgelaufen"} & set(f.relative_to(anz).parts):
                raise BotGuardError(f"Datei liegt nicht unter anzeigen/ (oder im Archiv): {f}")
            if not f.is_file():
                raise BotGuardError(f"Anzeigendatei fehlt: {f}")

    # ------------------------------------------------------------------ lock

    def _lock_holder_alive(self) -> bool:
        try:
            info = json.loads(self.lock_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return pid_alive(int(info.get("pid", 0) or 0))

    def _acquire_lock(self, command: str) -> None:
        for _ in range(2):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    info = json.loads(self.lock_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    info = {}
                pid = int(info.get("pid", 0) or 0)
                if pid and pid_alive(pid):
                    raise BotBusyError(
                        f"Bot läuft bereits (PID {pid}, '{info.get('command')}', {info.get('owner')}, "
                        f"seit {info.get('started')}). Hängt er: Prozess beenden und .bot.lock löschen."
                    ) from None
                LOG.warning("Verwaiste Lock-Datei (PID %s) wird entfernt", pid)
                self.lock_path.unlink(missing_ok=True)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"pid": os.getpid(), "owner": "mcp-server", "command": command,
                           "started": datetime.now().isoformat(timespec="seconds")}, fh)
            return
        raise BotBusyError("Lock konnte nicht angelegt werden.")

    def _release_lock(self) -> None:
        try:
            info = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if info.get("pid") == os.getpid():
                self.lock_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass

    @contextmanager
    def exclusive(self, command: str) -> Iterator[None]:
        """Browserprofil ohne Bot-Prozess benutzen (Nachrichten): dieselbe Sperre wie ein Bot-Lauf."""
        if not self._thread_lock.acquire(timeout=5):
            raise BotBusyError("Der Bot ist gerade beschäftigt. Gleich noch einmal versuchen.")
        try:
            self._acquire_lock(command)
            try:
                yield
            finally:
                self._release_lock()
        finally:
            self._thread_lock.release()

    # ------------------------------------------------------------------ scoped config

    def write_scoped_config(self, files: Sequence[Path]) -> Path:
        yaml = YAML()
        yaml.preserve_quotes = True
        yaml.width = 4096
        data = yaml.load(self.config_path.read_text(encoding="utf-8"))
        rel = []
        for f in files:
            r = Path(f).resolve().relative_to(self.root.resolve()).as_posix()
            if any(ch in r for ch in "*?[]{}!@+()"):
                raise BotGuardError(f"Pfad enthält Glob-Sonderzeichen, bitte Ordner umbenennen: {r}")
            rel.append(f"./{r}")
        data["ad_files"] = rel
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        path = self.root / f".scoped-{stamp}-{secrets.token_hex(3)}.yaml"
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            yaml.dump(data, fh)
        return path

    # ------------------------------------------------------------------ run

    def run(self, command: str, *, ads: str | None = None, scoped_files: Sequence[Path] | None = None,
            extra: Sequence[str] = (), on_start: Callable[[BotSession], None] | None = None) -> RunResult:
        """Bot ausführen (blockierend). on_start erhält ein BotSession-Handle (Live-Ausgabe, ENTER senden)."""
        self.validate(command, ads, scoped_files, extra)
        creds = {} if command in NO_CREDS else self.credentials()

        with self._thread_lock:
            self._acquire_lock(command)
            scoped: Path | None = None
            try:
                scoped = self.write_scoped_config(scoped_files) if scoped_files else None
                return self._run_locked(command, ads, scoped, list(extra), creds, on_start)
            finally:
                if scoped is not None:
                    scoped.unlink(missing_ok=True)
                self._release_lock()

    def mode_for(self, command: str) -> str:
        if command not in CONSOLE_COMMANDS:
            return "pipe"
        if os.name == "nt":
            return "console" if self.console_mode else "pipe"
        return "pty" if self.interactive else "pipe"

    def _run_locked(self, command: str, ads: str | None, scoped: Path | None,
                    extra: list[str], creds: dict[str, str],
                    on_start: Callable[[BotSession], None] | None = None) -> RunResult:
        self.log_dir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        logfile = self.log_dir / f"{stamp}-{command}.log"
        config = scoped or self.config_path

        args = [*self.bot_cmd, command]
        if ads is not None:
            args.append(f"--ads={ads}")
        args += extra
        args += ["--workspace-mode=portable", f"--config={config}", "--lang=de", f"--logfile={logfile}"]

        env = {k: v for k, v in os.environ.items() if k not in (ENV_USER, ENV_PASS)}
        env.update(creds)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"

        mode = self.mode_for(command)
        LOG.info("Bot-Start: %s ads=%s scoped=%s mode=%s", command, ads, scoped.name if scoped else None, mode)
        session = BotSession(command=command, mode=mode, logfile=logfile)
        started = time.monotonic()
        if mode == "console":
            title = f"Kleinanzeigen-Bot - {command} - bei Captcha, SMS oder Paketauswahl hier ENTER druecken"
            exit_code, output_bytes, timed_out = self._exec_console(self._launch_cmdline(args, title), env, session, on_start)
        elif mode == "pty":
            exit_code, output_bytes, timed_out = self._exec_pty(args, env, session, on_start)
        else:
            exit_code, output_bytes, timed_out = self._exec_pipe(self._launch_cmdline(args, f"Kleinanzeigen-Bot - {command}"),
                                                                 env, session, on_start)
        del env
        session.finished = True
        duration = time.monotonic() - started

        output = ANSI.sub("", decode_output(output_bytes))
        if output:
            (self.log_dir / f"{stamp}-{command}.out.log").write_text(output, encoding="utf-8")
        log_text = logfile.read_text(encoding="utf-8", errors="replace") if logfile.exists() else ""

        secrets_ = [v for v in creds.values() if v]
        tail = self._tail(log_text or output, secrets_)
        hints = [msg for rx, msg in HINTS if rx.search(log_text) or rx.search(output)]
        if timed_out:
            hints.insert(0, f"Zeitlimit ({int(self.timeout_s // 60)} min) überschritten - Bot-Prozess wurde beendet.")

        result = RunResult(
            command=command,
            ok=(exit_code == 0 and not timed_out),
            exit_code=exit_code,
            duration_s=duration,
            log_file=logfile.relative_to(self.root).as_posix() if logfile.exists() else None,
            tail=tail,
            output=self._redact(self._clean_output(command, output), secrets_)[-20000:]
            if command in {"status", "list", "version", "update-check", "diagnose", "help"} else "",
            hints=hints,
            timed_out=timed_out,
            mode=mode,
        )
        LOG.info("Bot-Ende: %s exit=%s %.1fs", command, exit_code, duration)
        return result

    # ------------------------------------------------------------------ execution modes

    def _exec_console(self, launch, env, session: BotSession, on_start) -> tuple[int, bytes, bool]:
        """Windows: eigenes, sichtbares Konsolenfenster (ENTER drückt der Nutzer dort)."""
        proc = subprocess.Popen(launch, cwd=self.root, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)
        session._proc = proc
        if on_start:
            on_start(session)
        try:
            return proc.wait(timeout=self.timeout_s), b"", False
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            return proc.wait(), b"", True

    def _exec_pipe(self, launch, env, session: BotSession, on_start) -> tuple[int, bytes, bool]:
        """Nicht interaktiv: stdin als sofort geschlossene Pipe (unter Windows meldet NUL isatty()=True,
        der Bot hielte DEVNULL für ein Terminal), stdout/stderr eingefangen."""
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        proc = subprocess.Popen(launch, cwd=self.root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, creationflags=flags, start_new_session=(os.name != "nt"))
        session._proc = proc
        if on_start:
            on_start(session)
        try:
            out, _ = proc.communicate(timeout=self.timeout_s)
            return proc.returncode, out, False
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            out, _ = proc.communicate()
            return proc.returncode, out, True

    def _exec_pty(self, args, env, session: BotSession, on_start) -> tuple[int, bytes, bool]:
        """Linux/Container: stdin ist ein Pseudo-Terminal (Bot gilt als interaktiv), Ausgabe wird live gelesen.
        Wartet der Bot auf eine Taste (Captcha, SMS, Paketauswahl), steht das in session.waiting_prompt;
        session.send_enter() schickt ENTER. Browserfenster erscheinen auf $DISPLAY (Web-Desktop)."""
        import pty  # nur POSIX

        master, slave = pty.openpty()
        proc = subprocess.Popen(args, cwd=self.root, env=env, stdin=slave, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        os.close(slave)
        session._proc, session._master = proc, master
        chunks: list[bytes] = []

        def pump_output() -> None:
            fd = proc.stdout.fileno()
            while True:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                chunks.append(data)
                session._feed(decode_output(data))

        def drain_master() -> None:  # Echo des Terminals verwerfen, damit der PTY-Puffer nie vollläuft
            while proc.poll() is None:
                try:
                    r, _, _ = select.select([master], [], [], 0.5)
                    if r:
                        os.read(master, 4096)
                except OSError:
                    break

        reader = threading.Thread(target=pump_output, daemon=True)
        drainer = threading.Thread(target=drain_master, daemon=True)
        reader.start()
        drainer.start()
        if on_start:
            on_start(session)
        timed_out = False
        try:
            exit_code = proc.wait(timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
            exit_code = proc.wait()
        reader.join(timeout=5)
        try:
            os.close(master)
        except OSError:
            pass
        session._master = None
        return exit_code, b"".join(chunks), timed_out

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _launch_cmdline(args: list[str], title: str) -> list[str] | str:
        """Unter Windows über zwei cmd.exe starten.

        Die Bot-EXE zählt die an ihrer Konsole hängenden Prozesse (GetConsoleProcessList). Sind es <= 2,
        hält sie sich für "per Doppelklick gestartet", zeigt ein Banner und wartet auf ENTER. In einer
        eigenen (sichtbaren oder versteckten) Konsole wäre sie allein - die cmd.exe-Kette verhindert das.
        cmd /c gibt den Exitcode des Bots durch; taskkill /T beendet die ganze Kette.
        """
        if os.name != "nt":
            return args
        for a in args:
            if any(c in a for c in '&|<>^%"\r\n'):
                raise BotGuardError(f"Unzulässiges Zeichen im Bot-Argument (cmd.exe-Sonderzeichen): {a!r}")
        if any(c in title for c in '&|<>^%"()'):
            raise BotGuardError("Unzulässiger Fenstertitel")
        inner = subprocess.list2cmdline(args)
        return f'cmd.exe /d /s /c "title {title} & cmd.exe /d /c {inner}"'

    @staticmethod
    def _clean_output(command: str, output: str) -> str:
        """status/list: ASCII-Banner und [INFO]/[DEBUG]-Zeilen weglassen (stehen im Log) - nur das Ergebnis."""
        text = output.strip()
        if command not in {"status", "list"}:
            return text
        lines = text.splitlines()
        first_log = next((i for i, ln in enumerate(lines) if ln.startswith("[")), 0)
        kept = [ln for ln in lines[first_log:] if not ln.startswith(("[INFO]", "[DEBUG]"))]
        return "\n".join(kept).strip()

    @staticmethod
    def _redact(text: str, secrets_: list[str]) -> str:
        for s in secrets_:
            text = text.replace(s, "***")
        return text

    def _tail(self, text: str, secrets_: list[str]) -> list[str]:
        lines = []
        for line in text.splitlines():
            if "[DEBUG]" in line or not line.strip():
                continue
            lines.append(TIMESTAMP_PREFIX.sub(r"\1 ", self._redact(ANSI.sub("", line).rstrip(), secrets_)))
        return lines[-self.tail_lines:]

    @staticmethod
    def log_lines(text: str, pattern: str) -> list[str]:
        rx = re.compile(pattern)
        return [TIMESTAMP_PREFIX.sub(r"\1 ", ln) for ln in text.splitlines() if rx.search(ln)]

    def read_log(self, result: RunResult) -> str:
        if not result.log_file:
            return ""
        return (self.root / result.log_file).read_text(encoding="utf-8", errors="replace")


def configure_logging(root: Path) -> None:
    """Server-Logging NUR nach stderr und logs/mcp-server.log - nie nach stdout."""
    (root / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr),
                                       logging.FileHandler(root / "logs" / "mcp-server.log", encoding="utf-8")]
    logger = logging.getLogger("kleinanzeigen")
    logger.setLevel(logging.INFO)
    for h in handlers:
        h.setFormatter(fmt)
        logger.addHandler(h)
    logger.propagate = False
