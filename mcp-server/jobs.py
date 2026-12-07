"""Hintergrund-Jobs für lange Bot-Läufe (veröffentlichen, aktualisieren, löschen, Login ...).

Remote-Clients (Claude-App) haben Zeitlimits pro Tool-Aufruf. Ein Job läuft deshalb in einem Thread;
das startende Tool wartet höchstens ``wait_s`` Sekunden und gibt sonst die Job-ID zurück.
Die Nachbearbeitung (ID prüfen, archivieren, committen) passiert im Job selbst - auch wenn niemand
mehr nachfragt. Es läuft immer höchstens ein Job (der Bot kann nur einmal gleichzeitig laufen).
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from runner import BotBusyError, BotSession

Work = Callable[[Callable[[BotSession], None]], dict[str, Any]]

STATE_RUNNING = "läuft"
STATE_WAITING = "wartet_auf_dich"
STATE_DONE = "fertig"
STATE_ERROR = "fehler"


@dataclass
class Job:
    id: str
    kind: str
    slug: str | None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    session: BotSession | None = None
    done: threading.Event = field(default_factory=threading.Event)

    @property
    def state(self) -> str:
        if self.done.is_set():
            return STATE_ERROR if self.error else STATE_DONE
        if self.session and self.session.waiting_prompt:
            return STATE_WAITING
        return STATE_RUNNING


class JobManager:
    def __init__(self, desktop_url: str | None = None, keep: int = 25):
        self.desktop_url = desktop_url
        self.keep = keep
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle

    def running(self) -> Job | None:
        with self._lock:
            return next((j for j in self._jobs.values() if not j.done.is_set()), None)

    def start(self, kind: str, slug: str | None, work: Work) -> Job:
        with self._lock:
            busy = next((j for j in self._jobs.values() if not j.done.is_set()), None)
            if busy:
                raise BotBusyError(f"Es läuft noch Job {busy.id} ({busy.kind} {busy.slug or ''}). "
                                   "Erst mit job_status abwarten.")
            job = Job(id=secrets.token_hex(4), kind=kind, slug=slug)
            self._jobs[job.id] = job
            for old in list(self._jobs)[:-self.keep]:
                if self._jobs[old].done.is_set():
                    del self._jobs[old]

        def attach(session: BotSession) -> None:
            job.session = session

        def target() -> None:
            try:
                job.result = work(attach)
            except Exception as exc:  # noqa: BLE001 - Fehler gehört ins Job-Ergebnis
                job.error = f"{type(exc).__name__}: {exc}"
            finally:
                job.finished = time.time()
                job.done.set()

        threading.Thread(target=target, name=f"job-{job.id}", daemon=True).start()
        return job

    def get(self, job_id: str | None) -> Job:
        with self._lock:
            if job_id:
                if job_id not in self._jobs:
                    raise KeyError(f"Unbekannter Job {job_id}.")
                return self._jobs[job_id]
            if not self._jobs:
                raise KeyError("Noch kein Job gelaufen.")
            return list(self._jobs.values())[-1]

    def wait(self, job: Job, wait_s: float) -> Job:
        """Bis Ende, Rückfrage oder Zeitablauf warten."""
        deadline = time.monotonic() + max(0.0, wait_s)
        while time.monotonic() < deadline:
            if job.done.wait(timeout=0.5):
                break
            if job.state == STATE_WAITING:
                time.sleep(1.0)  # kurz entprellen, falls der Prompt sofort wieder verschwindet
                if job.state == STATE_WAITING:
                    break
        return job

    def send_enter(self, job: Job) -> bool:
        return bool(job.session and job.session.send_enter())

    # ------------------------------------------------------------------ view

    def view(self, job: Job) -> dict[str, Any]:
        end = job.finished or time.time()
        out: dict[str, Any] = {
            "job_id": job.id,
            "aktion": job.kind,
            "anzeige": job.slug,
            "status": job.state,
            "laufzeit_s": round(end - job.started),
        }
        if job.state == STATE_WAITING and job.session:
            out["bot_fragt"] = job.session.waiting_prompt
            where = f"im Web-Desktop ({self.desktop_url})" if self.desktop_url else "im Bot-Browserfenster"
            out["hinweis"] = (f"Der Bot wartet auf dich: Captcha/SMS/Login {where} erledigen und dann "
                              f"bot_continue('{job.id}') aufrufen.")
            out["letzte_zeilen"] = job.session.recent(12)
        elif job.state == STATE_RUNNING:
            out["hinweis"] = f"Läuft im Hintergrund. Später job_status('{job.id}') aufrufen."
            if job.session:
                out["letzte_zeilen"] = job.session.recent(8)
        elif job.state == STATE_ERROR:
            out["fehler"] = job.error
        else:
            out["ergebnis"] = job.result
        return out
