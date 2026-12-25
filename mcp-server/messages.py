"""Nachrichten: private Entwürfe, Versand mit Freigabe und erfundene Test-Unterhaltungen. Kein Netzwerk in diesem
Modul - den Zugriff auf das echte Postfach liefert ``messagebox.LiveMailbox``.

Versand (``Outbox``): preview() zeigt Empfänger und genauen Text und liefert einen Freigabe-Code. send() verlangt
diesen Code. Er passt nur, solange Text, Empfänger und letzter Stand des Verlaufs unverändert sind. Jeder Entwurf
geht höchstens einmal raus: Er wird VOR dem Absenden gesperrt und bei unklarem Ergebnis nie automatisch wiederholt.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4


class MessageError(ValueError):
    """Nur feste Fehlermeldungen verwenden. Das MCP-SDK kann Tool-Fehler protokollieren."""


class SendUncertain(MessageError):
    """Die Nachricht ist möglicherweise angekommen. Nie automatisch wiederholen."""


# Zustände eines Entwurfs. Nur "entwurf" darf geändert oder gesendet werden.
DRAFT = "entwurf"
SENDING = "wird_gesendet"  # bleibt nach einem Absturz mitten im Versand stehen -> Ergebnis unklar
SENT = "gesendet"
UNCERTAIN = "unklar"

CONVERSATION_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_:.-]{0,127}")


def check_conversation_id(conversation_id: str) -> str:
    if not CONVERSATION_ID.fullmatch(conversation_id):
        raise MessageError("Ungültige Unterhaltungs-ID.")
    return conversation_id


def _check_text(text: str) -> None:
    if not text.strip() or "\x00" in text:
        raise MessageError("Der Nachrichtentext fehlt oder enthält ein Nullzeichen.")


class DraftStore:
    """Nur den fertigen Text speichern. IDs werden ausschließlich als SQL-Parameter verwendet."""

    def __init__(self, root: Path, state_dir: Path):
        self.root = root.resolve()
        self.directory = state_dir / "message-drafts"

    def _execute(self, sql: str, params: tuple = (), *, create: bool = False) -> list[dict]:
        """Eine Transaktion pro Aufruf. Erst beim Speichern Dateien anlegen."""
        try:
            directory = self.directory.resolve()
            # Auch bei umkonfiguriertem KA_STATE_DIR nie in den Anzeigen oder Logs schreiben.
            if directory.is_relative_to(self.root) and not directory.is_relative_to(self.root / ".state"):
                raise MessageError("KA_STATE_DIR muss außerhalb des Projekts oder unter .state liegen.")
            path = directory / "drafts.sqlite3"
            if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
                raise MessageError("Der Entwurfsspeicher darf kein Link sein.")
            if not path.exists():
                if not create:
                    return []
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                path.touch(mode=0o600)
            with closing(sqlite3.connect(path)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA secure_delete = ON")
                if create:
                    db.execute("""CREATE TABLE IF NOT EXISTS drafts (
                        draft_id TEXT PRIMARY KEY, kind TEXT NOT NULL, conversation_id TEXT,
                        text TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                    )""")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(drafts)")}
                if columns and "state" not in columns:  # Speicher aus der Zeit vor dem Versand
                    db.execute(f"ALTER TABLE drafts ADD COLUMN state TEXT NOT NULL DEFAULT '{DRAFT}'")
                    db.execute("ALTER TABLE drafts ADD COLUMN sent_at TEXT")
                return [dict(row) for row in db.execute(sql, params)]
        except (OSError, sqlite3.Error, UnicodeError):
            raise MessageError("Lokaler Entwurfsspeicher nicht verfügbar.") from None

    def save(self, text: str, kind: str, conversation_id: str | None = None) -> str:
        _check_text(text)
        if kind not in ("new", "reply"):
            raise MessageError("Als Art 'new' oder 'reply' wählen.")
        if conversation_id is not None:
            check_conversation_id(conversation_id)
        draft_id = uuid4().hex
        now = datetime.now(UTC).isoformat()
        self._execute("INSERT INTO drafts (draft_id, kind, conversation_id, text, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (draft_id, kind, conversation_id, text, now, now), create=True)
        return draft_id

    def list_drafts(self) -> list[dict]:
        return self._execute("SELECT draft_id, kind, state, created_at, updated_at, sent_at FROM drafts "
                             "ORDER BY updated_at DESC")

    def get(self, draft_id: str) -> dict:
        rows = self._execute("SELECT * FROM drafts WHERE draft_id = ?", (draft_id,))
        if not rows:
            raise MessageError("Entwurf nicht gefunden.")
        return rows[0]

    def update(self, draft_id: str, text: str) -> None:
        _check_text(text)
        self.require_unsent(draft_id)
        if not self._execute("UPDATE drafts SET text = ?, updated_at = ? WHERE draft_id = ? AND state = ? "
                             "RETURNING draft_id", (text, datetime.now(UTC).isoformat(), draft_id, DRAFT)):
            raise MessageError("Entwurf nicht gefunden.")

    def delete(self, draft_id: str) -> None:
        if not self._execute("DELETE FROM drafts WHERE draft_id = ? RETURNING draft_id", (draft_id,)):
            raise MessageError("Entwurf nicht gefunden.")

    # ------------------------------------------------------------------ Versandstatus

    def require_unsent(self, draft_id: str) -> dict:
        draft = self.get(draft_id)
        if draft["state"] == SENT:
            raise MessageError("Dieser Entwurf wurde schon gesendet. Für eine weitere Nachricht neu speichern.")
        if draft["state"] != DRAFT:
            raise MessageError("Der Versand dieses Entwurfs ist unklar. Erst mit get_conversation prüfen, ob die "
                               "Nachricht angekommen ist. Nicht erneut senden.")
        return draft

    def claim(self, draft: dict) -> None:
        """Genau diesen Text für einen einzigen Versand sperren (auch gegen gleichzeitige Aufrufe)."""
        now = datetime.now(UTC).isoformat()
        if not self._execute("UPDATE drafts SET state = ?, sent_at = ? WHERE draft_id = ? AND state = ? AND text = ? "
                             "RETURNING draft_id", (SENDING, now, draft["draft_id"], DRAFT, draft["text"])):
            raise MessageError("Der Entwurf wurde inzwischen geändert oder gesendet. Neue Vorschau nötig.")

    def finish(self, draft_id: str, state: str) -> None:
        self._execute("UPDATE drafts SET state = ?, sent_at = CASE WHEN ? = ? THEN NULL ELSE sent_at END "
                      "WHERE draft_id = ? RETURNING draft_id", (state, state, DRAFT, draft_id))

    def sent_today(self) -> int:
        today = datetime.now().astimezone().date()
        rows = self._execute("SELECT sent_at FROM drafts WHERE sent_at IS NOT NULL")
        return sum(datetime.fromisoformat(row["sent_at"]).astimezone().date() == today for row in rows)


class Inbox(Protocol):
    """Geöffnetes Postfach. Übersicht und Zugriff auf Inhalte bleiben getrennt."""

    def list_conversations(self) -> list[dict]: ...

    def get_conversation(self, conversation_id: str) -> dict: ...

    def send(self, conversation_id: str, text: str) -> None:
        """Genau eine Nachricht senden. MessageError: sicher nicht gesendet. SendUncertain: unklar."""


class Mailbox(Protocol):
    live: bool

    def open(self) -> AbstractContextManager[Inbox]: ...


class DemoMailbox:
    """Ausschließlich erfundene Testdaten, kein Fallback auf ein echtes Konto."""

    live = False

    @contextmanager
    def open(self) -> Iterator[DemoMailbox]:
        yield self

    def list_conversations(self) -> list[dict]:
        return [{"conversation_id": "demo-1", "title": "Testanzeige Schreibtisch", "partner": "Testperson"}]

    def get_conversation(self, conversation_id: str) -> dict:
        if conversation_id != "demo-1":
            raise MessageError("Test-Unterhaltung nicht gefunden. Live-Zugriff ist deaktiviert.")
        return {**self.list_conversations()[0], "messages": [
            {"sender": "other", "text": "Ist der Schreibtisch noch da?"},
            {"sender": "me", "text": "Ja, er ist noch da."},
            {"sender": "other", "text": "Passt eine Abholung am Samstag?"},
        ]}

    def send(self, conversation_id: str, text: str) -> None:
        raise MessageError("Testmodus: Es wurde nichts gesendet. Live-Zugriff ist deaktiviert.")


def _same_text(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


class Outbox:
    """Entwurf -> Vorschau mit Freigabe-Code -> genau ein Versand."""

    def __init__(self, drafts: DraftStore, mailbox: Mailbox, max_per_day: int):
        self.drafts = drafts
        self.mailbox = mailbox
        self.max_per_day = max_per_day

    def _checked_draft(self, draft_id: str) -> dict:
        draft = self.drafts.require_unsent(draft_id)
        if not draft["conversation_id"]:
            raise MessageError("Dem Entwurf fehlt die Unterhaltung. Mit conversation_id aus list_conversations neu "
                               "speichern. Neue Unterhaltungen kann der Server nicht beginnen.")
        if self.drafts.sent_today() >= self.max_per_day:
            raise MessageError(f"Tageslimit erreicht ({self.max_per_day} Nachrichten). Morgen weiter.")
        return draft

    @staticmethod
    def _code(draft: dict, conversation: dict) -> str:
        """Bindet die Freigabe an Text, Ziel, Empfänger und den Stand des Verlaufs."""
        state: list[Any] = [draft["draft_id"], draft["text"], draft["conversation_id"], conversation.get("partner"),
                            conversation.get("ad_id"), len(conversation["messages"]), conversation["messages"][-1:]]
        return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()[:10]

    @staticmethod
    def _recipient(conversation: dict) -> str:
        if not conversation.get("partner"):
            raise MessageError("Empfänger nicht erkennbar. Bitte in der Kleinanzeigen-App antworten.")
        return conversation["partner"]

    def preview(self, draft_id: str) -> dict:
        draft = self._checked_draft(draft_id)
        with self.mailbox.open() as inbox:
            conversation = inbox.get_conversation(draft["conversation_id"])
        return {"draft_id": draft_id, "empfaenger": self._recipient(conversation), "anzeige": conversation.get("title"),
                "letzte_nachricht": (conversation["messages"] or [None])[-1], "text": draft["text"],
                "freigabe": self._code(draft, conversation)}

    def send(self, draft_id: str, approval: str) -> dict:
        draft = self._checked_draft(draft_id)
        cid = draft["conversation_id"]
        with self.mailbox.open() as inbox:
            conversation = inbox.get_conversation(cid)
            recipient = self._recipient(conversation)
            if not hmac.compare_digest(self._code(draft, conversation).encode(), approval.encode()):
                raise MessageError("Freigabe passt nicht: Text, Empfänger oder Verlauf haben sich seit der Vorschau "
                                   "geändert. Nichts gesendet. Neue Vorschau zeigen und erneut freigeben lassen.")
            before = self._own_copies(conversation, draft["text"])
            self.drafts.claim(draft)
            state = UNCERTAIN
            try:
                inbox.send(cid, draft["text"])
                state = SENT
            except SendUncertain:
                pass
            except MessageError:
                state = DRAFT  # sicher abgelehnt -> Entwurf bleibt nutzbar
                raise
            finally:
                self.drafts.finish(draft_id, state)
            seen = self._arrived(inbox, cid, draft["text"], before)
            if seen and state == UNCERTAIN:
                state = SENT
                self.drafts.finish(draft_id, state)
        out = {"gesendet": state == SENT, "unklar": state != SENT, "empfaenger": recipient, "text": draft["text"],
               "im_verlauf_bestaetigt": seen}
        if state != SENT:
            out["hinweis"] = ("Ergebnis UNKLAR: Die Nachricht kann angekommen sein. NICHT erneut senden. Später mit "
                              "get_conversation oder in der Kleinanzeigen-App prüfen.")
        elif not seen:
            out["hinweis"] = "Kleinanzeigen hat die Nachricht angenommen, sie war im Verlauf aber noch nicht zu sehen."
        return out

    @staticmethod
    def _own_copies(conversation: dict, text: str) -> int:
        return sum(m["sender"] == "me" and _same_text(m["text"], text) for m in conversation["messages"])

    def _arrived(self, inbox: Inbox, conversation_id: str, text: str, before: int) -> bool:
        try:
            return self._own_copies(inbox.get_conversation(conversation_id), text) > before
        except MessageError:
            return False
