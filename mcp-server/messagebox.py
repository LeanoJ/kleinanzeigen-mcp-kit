"""Echtes Postfach: liest und beantwortet Unterhaltungen über die angemeldete Seite (Bot-Browserprofil).

Die Seite fragt ihr Postfach bei ``gateway.kleinanzeigen.de`` ab. Der Server macht dasselbe mit ``fetch()`` in der
angemeldeten Seite. Zugriffstoken und Cookies bleiben im Browser, Python sieht sie nie.

Die Schnittstelle ist nicht dokumentiert und kann sich ändern (Beschreibung: kleinanzeigen-bot Issue 1411). Felder
werden deshalb tolerant gelesen. Was nicht erkannt wird, taucht in ``unbekanntes_format`` mit den Feldnamen auf,
nie mit Inhalten. In Logs und Fehlermeldungen stehen weder Nachrichten noch Namen oder IDs.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from browser import BrowserError, BrowserPage, launch_settings
from messages import MessageError, SendUncertain, check_conversation_id
from runner import Runner

SITE = "https://www.kleinanzeigen.de"
GATEWAY = "https://gateway.kleinanzeigen.de"
START_PAGE = "/m-meine-anzeigen.html"  # dieselbe Seite wie der Bot; öffnet keine Unterhaltung
PAGE_SIZE = 50
REJECTED = frozenset({400, 401, 403, 404, 405, 409, 413, 415, 422, 429})  # Anfrage sicher nicht ausgeführt

NOT_LOGGED_IN = ("Der Bot-Browser ist nicht bei Kleinanzeigen angemeldet. Erst bot_status(online=true) ausführen "
                 "(meldet an), sonst bot_login.")

# Antwort: {step, status, content}. step = wie weit die Anfrage kam; "gateway" = Postfach hat geantwortet.
REQUEST_JS = """
async (origin, gateway, path, method, body) => {
  const options = () => ({ credentials: "include", headers: { Accept: "application/json" },
                           signal: AbortSignal.timeout(12000) });
  let token, user;
  try {
    if (location.origin !== origin) return { step: "login", status: 0 };
    const access = await fetch("/m-access-token.json", options());
    token = access.headers.get("authorization");
    if (!access.ok || !token) return { step: "login", status: access.status };
    const view = await fetch("/messagebox-api/view", options());
    const data = view.ok ? await view.json().catch(() => null) : null;
    user = data && data.user && data.user.id;
    if (!user) return { step: "user", status: view.status };
  } catch (e) {
    return { step: "prepare", status: 0 };
  }
  const request = options();
  request.method = method;
  request.mode = "cors";
  request.headers.Authorization = token;
  request.headers["X-ECG-USER-AGENT"] = "messagebox-1";
  if (body !== null) {
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(`${gateway}/messagebox/api/users/${encodeURIComponent(user)}${path}`, request);
  } catch (e) {
    return { step: "network", status: 0 };
  }
  return { step: "gateway", status: response.status, content: await response.text().catch(() => "") };
}
"""


# ---------------------------------------------------------------------------- Antworten lesen


def _first(raw: dict, *keys: str) -> Any:
    return next((raw[k] for k in keys if raw.get(k) not in (None, "")), None)


def _clean(value: Any) -> str | None:
    return " ".join(str(value).split()) or None if isinstance(value, (str, int)) else None


def parse_conversation(raw: Any) -> dict[str, Any] | None:
    """Kopfdaten einer Unterhaltung. None ohne brauchbare ID. ``_own``/``_fields`` wertet ``finish_names`` aus."""
    if not isinstance(raw, dict):
        return None
    cid = _first(raw, "id", "conversationId")
    try:
        check_conversation_id("" if cid is None else str(cid))
    except MessageError:
        return None
    role = str(_first(raw, "role") or "").lower()  # eigene Rolle -> Gegenüber ist die andere Seite
    buyer, seller = ("buyerName", "userNameBuyer"), ("sellerName", "userNameSeller")
    own_names, names = {"buyer": (buyer, seller), "seller": (seller, buyer)}.get(role, ((), ()))
    partner = _first(raw, *names, "otherParticipantName", "counterPartyName")
    last = raw.get("lastMessage")
    preview = _first(raw, "textShortTrimmed", "textShort", "lastMessagePreview")
    if preview is None:
        preview = _first(last, "textShortTrimmed", "textShort", "text") if isinstance(last, dict) else last
    count = _first(raw, "unreadMessagesCount", "numUnreadMessages", "numUnread")
    ad_id = _first(raw, "adId", "ad_id")
    out = {
        "conversation_id": str(cid),
        "title": _clean(_first(raw, "adTitle", "title")),
        "ad_id": int(ad_id) if str(ad_id or "").isdigit() else None,
        "partner": _clean(partner),
        "rolle": {"buyer": "käufer", "seller": "verkäufer"}.get(role),
        "ungelesen": count > 0 if isinstance(count, int) else bool(raw.get("unread")),
        "zuletzt": _clean(_first(raw, "receivedDate", "lastMessageDate", "lastModified")),
        "vorschau": _clean(preview),
        "_own": _clean(_first(raw, *own_names)),
        "_fields": sorted(map(str, raw)),
    }
    return out


def own_name(conversations: list[dict]) -> str | None:
    """Eigener Anzeigename: der Name, der über alle Unterhaltungen am häufigsten auf der eigenen Seite steht."""
    names = Counter(c["_own"] for c in conversations if c["_own"])
    return names.most_common(1)[0][0] if names else None


def finish_names(conversation: dict, own: str | None) -> dict:
    """Bei manchen Unterhaltungen (v. a. mit "Sicher bezahlen") sind die Namen vertauscht, und der eigene steht beim
    Gegenüber. Dann gilt der andere Name. Gibt es keinen, bleibt das Gegenüber unbekannt, statt falsch zu sein."""
    c = {k: v for k, v in conversation.items() if not k.startswith("_")}
    if own and c["partner"] == own:
        other = conversation["_own"]
        c["partner"] = other if other != own else None
    if not (c["title"] and c["partner"]):
        c["unbekanntes_format"] = conversation["_fields"]
    return c


def parse_message(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"sender": "unbekannt", "text": "", "unbekanntes_format": [type(raw).__name__]}
    direction = str(_first(raw, "boundness", "direction") or "").upper()
    sender = {"OUTBOUND": "me", "INBOUND": "other"}.get(direction, "unbekannt")
    # Kurzfassungen sind abgeschnitten -> den längsten Text nehmen
    text = max((v for k in ("text", "message", "textShort", "textShortTrimmed") if isinstance(v := raw.get(k), str)),
               key=len, default="")
    out: dict[str, Any] = {"sender": sender, "text": text,
                           "zeit": _clean(_first(raw, "receivedDate", "sentDate", "creationDate", "date"))}
    kind = _first(raw, "type")
    if isinstance(kind, str) and kind.upper() != "MESSAGE":
        out["art"] = kind
        if title := _clean(raw.get("title")):
            out["titel"] = title
    if isinstance(files := raw.get("attachments"), list) and files:
        out["anhaenge"] = len(files)
    if sender == "unbekannt" and "art" in out and text:
        out["sender"] = sender = "kleinanzeigen"  # Systemmeldung, z. B. zu Bezahlung und Versand
    if sender == "unbekannt" or not (text or "art" in out or "anhaenge" in out):
        out["unbekanntes_format"] = sorted(map(str, raw))
    return out


# ---------------------------------------------------------------------------- Postfach


def in_order(messages: list[dict]) -> list[dict]:
    """Älteste zuerst. Ohne durchgehend lesbare Zeiten bleibt die gelieferte Reihenfolge."""
    try:
        return sorted(messages, key=lambda m: datetime.fromisoformat(m["zeit"]))
    except (KeyError, TypeError, ValueError):
        return messages


class LiveInbox:
    def __init__(self, page: BrowserPage, site: str = SITE, gateway: str = GATEWAY):
        self._page = page
        self._site = site
        self._gateway = gateway

    def _request(self, method: str, path: str, body: Any = None) -> tuple[str, int, Any]:
        res = self._page.call(REQUEST_JS, self._site, self._gateway, path, method, body, timeout=45)
        if not isinstance(res, dict):
            raise BrowserError("Unerwartete Antwort der Seite.")
        try:
            data = json.loads(res.get("content") or "null")
        except ValueError:
            data = None
        return str(res.get("step")), int(res.get("status") or 0), data

    @staticmethod
    def _failure(step: str, status: int) -> MessageError:
        if status in (0, 200, 401) and step in ("login", "user") or (step == "gateway" and status == 401):
            return MessageError(NOT_LOGGED_IN)
        if status == 404 and step == "gateway":
            return MessageError("Unterhaltung nicht gefunden.")
        where = "Das Postfach" if step == "gateway" else "Kleinanzeigen"
        return MessageError(f"{where} hat die Anfrage nicht beantwortet (Schritt {step}, HTTP {status}). "
                            "Nicht sofort wiederholen.")

    def _get(self, path: str) -> Any:
        for attempt in range(2):
            try:
                step, status, data = self._request("GET", path)
                break
            except BrowserError as exc:
                if exc.in_page and attempt == 0:  # Seite hat sich neu geladen: Lesen einmal wiederholen
                    continue
                raise MessageError(str(exc)) from None
        if step != "gateway" or not 200 <= status < 300:
            raise self._failure(step, status)
        return data

    def _overview(self) -> tuple[list[dict], str | None]:
        data = self._get(f"/conversations?page=0&size={PAGE_SIZE}")
        raw = data.get("conversations") if isinstance(data, dict) else None
        if not isinstance(raw, list):  # nie als "keine Nachrichten" ausgeben
            raise MessageError("Das Postfach antwortet in einem unbekannten Format.")
        parsed = [c for item in raw if (c := parse_conversation(item))]
        if raw and not parsed:
            raise MessageError("Das Postfach antwortet in einem unbekannten Format.")
        return parsed, own_name(parsed)

    def list_conversations(self) -> list[dict]:
        parsed, own = self._overview()
        return [finish_names(c, own) for c in parsed]

    def get_conversation(self, conversation_id: str) -> dict:
        check_conversation_id(conversation_id)
        data = self._get(f"/conversations/{conversation_id}?contentWarnings=true")
        raw = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            raise MessageError("Die Unterhaltung kommt in einem unbekannten Format.")
        messages = in_order([parse_message(m) for m in raw])
        overview, own = self._overview()  # nur dort ist der eigene Name sicher erkennbar
        head = next((c for c in overview if c["conversation_id"] == conversation_id), None)
        head = finish_names(head or parse_conversation({**data, "id": conversation_id}), own)
        head["zuletzt"] = head["zuletzt"] or (messages[-1].get("zeit") if messages else None)
        return {**{k: v for k, v in head.items() if k not in ("vorschau", "ungelesen")}, "messages": messages}

    def send(self, conversation_id: str, text: str) -> None:
        check_conversation_id(conversation_id)
        try:
            step, status, _ = self._request("POST", f"/conversations/{conversation_id}", {"message": text})
        except BrowserError:
            raise SendUncertain("Versand unklar.") from None
        if step == "gateway" and 200 <= status < 300:
            return
        if step in ("login", "user", "prepare") or (step == "gateway" and status in REJECTED):
            raise MessageError(f"Nicht gesendet: {self._failure(step, status)}")
        raise SendUncertain("Versand unklar.")


class LiveMailbox:
    """Öffnet das Postfach unter der Bot-Sperre. Browser läuft nur für die Dauer des Aufrufs."""

    live = True

    def __init__(self, runner: Runner, site: str = SITE, gateway: str = GATEWAY, browser_args: tuple[str, ...] = ()):
        self._runner = runner
        self._site = site
        self._gateway = gateway
        self._browser_args = browser_args

    @contextmanager
    def open(self) -> Iterator[LiveInbox]:
        with self._runner.exclusive("nachrichten"):
            try:
                settings = launch_settings(self._runner.config_path)
                settings["args"] += self._browser_args
                with BrowserPage(**settings) as page:
                    if not page.goto(self._site + START_PAGE, self._site):
                        raise MessageError(NOT_LOGGED_IN)
                    yield LiveInbox(page, self._site, self._gateway)
            except BrowserError as exc:
                raise MessageError(str(exc)) from None
