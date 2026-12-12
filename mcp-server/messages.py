"""Private Nachrichtenentwürfe und rein lokale Test-Unterhaltungen. Kein Bot oder Netzwerk."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import uuid4


class MessageError(ValueError):
    """Nur feste Fehlermeldungen verwenden. Das MCP-SDK kann Tool-Fehler protokollieren."""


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
                return [dict(row) for row in db.execute(sql, params)]
        except (OSError, sqlite3.Error, UnicodeError):
            raise MessageError("Lokaler Entwurfsspeicher nicht verfügbar.") from None

    def save(self, text: str, kind: str, conversation_id: str | None = None) -> str:
        _check_text(text)
        if kind not in ("new", "reply"):
            raise MessageError("Als Art 'new' oder 'reply' wählen.")
        if conversation_id is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", conversation_id):
            raise MessageError("Ungültige Unterhaltungs-ID.")
        draft_id = uuid4().hex
        now = datetime.now(UTC).isoformat()
        self._execute("INSERT INTO drafts (draft_id, kind, conversation_id, text, created_at, updated_at) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (draft_id, kind, conversation_id, text, now, now), create=True)
        return draft_id

    def list_drafts(self) -> list[dict]:
        return self._execute("SELECT draft_id, kind, created_at, updated_at FROM drafts ORDER BY updated_at DESC")

    def get(self, draft_id: str) -> dict:
        rows = self._execute("SELECT * FROM drafts WHERE draft_id = ?", (draft_id,))
        if not rows:
            raise MessageError("Entwurf nicht gefunden.")
        return rows[0]

    def update(self, draft_id: str, text: str) -> None:
        _check_text(text)
        if not self._execute("UPDATE drafts SET text = ?, updated_at = ? WHERE draft_id = ? RETURNING draft_id",
                             (text, datetime.now(UTC).isoformat(), draft_id)):
            raise MessageError("Entwurf nicht gefunden.")

    def delete(self, draft_id: str) -> None:
        if not self._execute("DELETE FROM drafts WHERE draft_id = ? RETURNING draft_id", (draft_id,)):
            raise MessageError("Entwurf nicht gefunden.")


class ConversationReader(Protocol):
    """Nur eigene Unterhaltungen. Übersicht und Zugriff auf Inhalte bleiben getrennt."""

    def list_conversations(self) -> list[dict]: ...

    def get_conversation(self, conversation_id: str) -> dict: ...


class DemoConversations:
    """Ausschließlich erfundene Testdaten, kein Fallback auf ein echtes Konto."""

    def list_conversations(self) -> list[dict]:
        return [{"conversation_id": "demo-1", "title": "Testanzeige Schreibtisch"}]

    def get_conversation(self, conversation_id: str) -> dict:
        if conversation_id != "demo-1":
            raise MessageError("Test-Unterhaltung nicht gefunden. Live-Zugriff ist deaktiviert.")
        return {"conversation_id": conversation_id, "messages": [
            {"sender": "other", "text": "Ist der Schreibtisch noch da?"},
            {"sender": "me", "text": "Ja, er ist noch da."},
            {"sender": "other", "text": "Passt eine Abholung am Samstag?"},
        ]}
