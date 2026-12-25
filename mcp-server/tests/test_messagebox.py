"""Postfach: Versandlogik, Antworten lesen und ein Durchlauf mit echtem Chromium gegen eine nachgebaute Seite.
Kein Test spricht mit kleinanzeigen.de; alle Namen und Texte sind erfunden."""

import json
import os
import shutil
import sqlite3
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import messagebox
from browser import BINARIES, BrowserError, launch_settings
from messagebox import LiveInbox, LiveMailbox, finish_names, own_name, parse_conversation, parse_message
from messages import DRAFT, SENDING, SENT, UNCERTAIN, DraftStore, MessageError, Outbox, SendUncertain
from runner import BotBusyError

CID = "ab12:cd34:ef56"


class FakeMailbox:
    """Postfach im Speicher. fail: Ausnahme beim Senden, delivered: kommt die Nachricht trotzdem an?"""

    live = True

    def __init__(self):
        self.messages = [{"sender": "other", "text": "Noch da?"}]
        self.partner = "Testperson"
        self.fail: Exception | None = None
        self.delivered = True
        self.sent: list[tuple[str, str]] = []

    @contextmanager
    def open(self):
        yield self

    def list_conversations(self):
        return [{"conversation_id": CID, "title": "Tisch", "partner": self.partner}]

    def get_conversation(self, cid):
        return {"conversation_id": cid, "title": "Tisch", "partner": self.partner, "messages": list(self.messages)}

    def send(self, cid, text):
        self.sent.append((cid, text))
        if self.delivered:
            self.messages.append({"sender": "me", "text": text})
        if self.fail:
            raise self.fail


@pytest.fixture
def drafts(project: Path) -> DraftStore:
    return DraftStore(project, project / ".state")


@pytest.fixture
def box() -> FakeMailbox:
    return FakeMailbox()


@pytest.fixture
def outbox(drafts, box) -> Outbox:
    return Outbox(drafts, box, max_per_day=3)


# ---------------------------------------------------------------------------- Versandlogik


def test_send_needs_preview_and_goes_out_once(outbox, drafts, box):
    draft_id = drafts.save("Ja, Samstag passt.", "reply", CID)
    preview = outbox.preview(draft_id)
    assert preview["empfaenger"] == "Testperson" and preview["text"] == "Ja, Samstag passt." and not box.sent
    with pytest.raises(MessageError, match="Freigabe passt nicht"):
        outbox.send(draft_id, "geraten")
    assert not box.sent and drafts.get(draft_id)["state"] == DRAFT
    result = outbox.send(draft_id, preview["freigabe"])
    assert result["gesendet"] and result["im_verlauf_bestaetigt"] and not result["unklar"]
    assert box.sent == [(CID, "Ja, Samstag passt.")] and drafts.get(draft_id)["state"] == SENT
    for again in (lambda: outbox.send(draft_id, preview["freigabe"]), lambda: outbox.preview(draft_id),
                  lambda: drafts.update(draft_id, "Anderer Text")):
        with pytest.raises(MessageError, match="schon gesendet"):
            again()
    assert len(box.sent) == 1


@pytest.mark.parametrize("change", ["text", "partner", "verlauf"])
def test_approval_expires_when_anything_changes(outbox, drafts, box, change):
    draft_id = drafts.save("Ja, Samstag passt.", "reply", CID)
    code = outbox.preview(draft_id)["freigabe"]
    if change == "text":
        drafts.update(draft_id, "Nein.")
    elif change == "partner":
        box.partner = "Jemand anderes"
    else:
        box.messages.append({"sender": "other", "text": "Hat sich erledigt."})
    with pytest.raises(MessageError, match="Freigabe passt nicht"):
        outbox.send(draft_id, code)
    assert not box.sent


def test_rejected_message_can_be_sent_later(outbox, drafts, box):
    draft_id = drafts.save("Hallo", "reply", CID)
    code = outbox.preview(draft_id)["freigabe"]
    box.fail, box.delivered = MessageError("Nicht gesendet"), False
    with pytest.raises(MessageError, match="Nicht gesendet"):
        outbox.send(draft_id, code)
    assert drafts.get(draft_id)["state"] == DRAFT and drafts.sent_today() == 0
    box.fail, box.delivered = None, True
    assert outbox.send(draft_id, code)["gesendet"]


@pytest.mark.parametrize("delivered", [True, False])
def test_uncertain_result_is_never_repeated(outbox, drafts, box, delivered):
    draft_id = drafts.save("Hallo", "reply", CID)
    code = outbox.preview(draft_id)["freigabe"]
    box.fail, box.delivered = SendUncertain("unklar"), delivered
    result = outbox.send(draft_id, code)
    assert result["gesendet"] is delivered and result["unklar"] is not delivered
    assert drafts.get(draft_id)["state"] == (SENT if delivered else UNCERTAIN)
    with pytest.raises(MessageError, match="schon gesendet|unklar"):
        outbox.send(draft_id, code)
    assert len(box.sent) == 1


def test_crash_while_sending_stays_locked(outbox, drafts):
    draft_id = drafts.save("Hallo", "reply", CID)
    drafts.claim(drafts.get(draft_id))
    assert drafts.get(draft_id)["state"] == SENDING
    with pytest.raises(MessageError, match="unklar"):
        outbox.preview(draft_id)
    with pytest.raises(MessageError):
        drafts.claim(drafts.get(draft_id))


def test_limits_and_missing_target(outbox, drafts, box):
    with pytest.raises(MessageError, match="Unterhaltung"):
        outbox.preview(drafts.save("Hallo", "new"))
    for i in range(3):
        d = drafts.save(f"Nachricht {i}", "reply", CID)
        outbox.send(d, outbox.preview(d)["freigabe"])
    with pytest.raises(MessageError, match="Tageslimit"):
        outbox.preview(drafts.save("Noch eine", "reply", CID))
    box.partner = None
    outbox.max_per_day = 99
    with pytest.raises(MessageError, match="Empfänger nicht erkennbar"):
        outbox.preview(drafts.save("Hallo", "reply", CID))


def test_old_draft_storage_is_upgraded(drafts):
    drafts.directory.mkdir(parents=True)
    db = sqlite3.connect(drafts.directory / "drafts.sqlite3")
    with db:
        db.execute("CREATE TABLE drafts (draft_id TEXT PRIMARY KEY, kind TEXT NOT NULL, conversation_id TEXT, "
                   "text TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO drafts VALUES ('alt', 'reply', 'x', 'Hallo', '2026-12-01', '2026-12-01')")
    db.close()
    assert drafts.list_drafts()[0]["state"] == DRAFT
    assert drafts.get("alt")["text"] == "Hallo" and drafts.sent_today() == 0


# ---------------------------------------------------------------------------- Antworten lesen


def test_parse_conversation_names_the_other_side():
    raw = {"id": CID, "role": "Seller", "buyerName": "Käufer", "sellerName": "Ich", "adId": "3000000001",
           "adTitle": "Tisch", "textShortTrimmed": "Noch  da?", "unreadMessagesCount": 2, "receivedDate": "2026-12-14"}
    c = parse_conversation(raw)
    assert (c["partner"], c["ad_id"], c["vorschau"], c["ungelesen"]) == ("Käufer", 3000000001, "Noch da?", True)
    assert parse_conversation({**raw, "role": "Buyer"})["partner"] == "Ich"
    assert parse_conversation({**raw, "unreadMessagesCount": 0})["ungelesen"] is False
    # ohne eigene Rolle nie raten, wer das Gegenüber ist; gemeldet werden nur Feldnamen
    unknown = finish_names(parse_conversation({"id": CID, "buyerName": "Käufer", "sellerName": "Ich"}), "Ich")
    assert unknown["partner"] is None and unknown["unbekanntes_format"] == ["buyerName", "id", "sellerName"]
    assert parse_conversation({"id": "../../x"}) is None and parse_conversation("x") is None


def test_own_name_is_never_shown_as_the_other_side():
    def conv(n, **names):
        return {"id": f"c{n}", "role": "Seller", "adTitle": "Tisch", "adId": "1", **names}

    raw = [conv(1, sellerName="Ich", buyerName="Anna"), conv(2, sellerName="Ich", buyerName="Ben"),
           conv(3, sellerName="Christian", buyerName="Ich"),  # vertauscht
           conv(4, sellerName="Ich", buyerName="Ich"),  # kein anderer Name vorhanden
           {**conv(5, sellerName="Dora", buyerName="Ich"), "role": "Buyer"}]
    assert own_name([parse_conversation(r) for r in raw]) == "Ich" and own_name([]) is None
    answer = _gateway(200, {"conversations": raw})
    listed = LiveInbox(FakePage(answer)).list_conversations()
    assert [c["partner"] for c in listed] == ["Anna", "Ben", "Christian", None, "Dora"]
    assert "buyerName" in listed[3]["unbekanntes_format"] and "unbekanntes_format" not in listed[2]
    assert not any(k.startswith("_") for c in listed for k in c)
    # Einzelansicht: auch wenn die Unterhaltung selbst den falschen Namen liefert
    detail = _gateway(200, {**raw[2], "messages": [{"boundness": "INBOUND", "text": "Hi", "receivedDate": "2026-12-14"}]})
    one = LiveInbox(FakePage(detail, answer)).get_conversation("c3")
    assert one["partner"] == "Christian" and one["zuletzt"] == "2026-12-14"
    old = LiveInbox(FakePage(_gateway(200, {**raw[2], "messages": []}), answer)).get_conversation("nicht-mehr-gelistet")
    assert old["partner"] == "Christian"


def test_system_messages_are_labelled():
    m = parse_message({"type": "PAYMENT_AND_SHIPPING_MESSAGE", "title": "Geld ausgezahlt", "text": "Fertig."})
    assert (m["sender"], m["titel"]) == ("kleinanzeigen", "Geld ausgezahlt") and "unbekanntes_format" not in m


def test_parse_message_prefers_full_text():
    m = parse_message({"boundness": "INBOUND", "textShort": "Hallo, ist der …", "text": "Hallo, ist der Tisch da?"})
    assert m["sender"] == "other" and m["text"] == "Hallo, ist der Tisch da?"
    assert parse_message({"boundness": "OUTBOUND", "text": "Ja"})["sender"] == "me"
    odd = parse_message({"inhalt": "geheim"})
    assert odd["unbekanntes_format"] == ["inhalt"] and "geheim" not in str(odd)


class FakePage:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[tuple] = []

    def call(self, _function, _origin, _gateway, path, method, body, timeout):
        self.calls.append((method, path, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _gateway(status, data=None):
    return {"step": "gateway", "status": status, "content": json.dumps(data)}


@pytest.mark.parametrize("answer,error", [
    ({"step": "gateway", "status": 403}, MessageError),
    ({"step": "login", "status": 200}, MessageError),
    ({"step": "prepare", "status": 0}, MessageError),
    ({"step": "gateway", "status": 502}, SendUncertain),
    ({"step": "network", "status": 0}, SendUncertain),
    (BrowserError("weg"), SendUncertain),
    (BrowserError("neu geladen", in_page=True), SendUncertain),
])
def test_send_distinguishes_rejected_from_uncertain(answer, error):
    page = FakePage(answer)
    with pytest.raises(MessageError) as exc:
        LiveInbox(page).send(CID, "Hallo")
    assert type(exc.value) is error
    assert page.calls == [("POST", f"/conversations/{CID}", {"message": "Hallo"})]  # genau ein Versuch


def test_reading_errors_are_not_an_empty_inbox():
    for answer in (_gateway(200, {"foo": []}), _gateway(200, {"conversations": [{"x": 1}]}), _gateway(500)):
        with pytest.raises(MessageError):
            LiveInbox(FakePage(answer)).list_conversations()
    assert LiveInbox(FakePage(_gateway(200, {"conversations": []}))).list_conversations() == []
    with pytest.raises(MessageError, match="nicht bei Kleinanzeigen angemeldet"):
        LiveInbox(FakePage({"step": "login", "status": 401})).list_conversations()
    page = FakePage(BrowserError("neu geladen", in_page=True), _gateway(200, {"conversations": []}))
    assert LiveInbox(page).list_conversations() == []


@pytest.mark.parametrize("cid", ["../x", "a/b", "a?b", "", ".", "a b", "x" * 129])
def test_conversation_id_cannot_change_the_path(cid):
    page = FakePage()
    for call in (lambda: LiveInbox(page).get_conversation(cid), lambda: LiveInbox(page).send(cid, "Hallo")):
        with pytest.raises(MessageError, match="Ungültige"):
            call()
    assert not page.calls


# ---------------------------------------------------------------------------- Browserprofil und Sperre


def _browser_config(project: Path, binary: str, extra: str = "") -> Path:
    cfg = project / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"browser:\n  user_data_dir: testprofil\n"
                   f"  binary_location: '{binary}'\n{extra}", encoding="utf-8")
    return cfg


def test_launch_settings_use_the_configured_profile(project):
    with pytest.raises(BrowserError, match="festes Browserprofil"):
        launch_settings(project / "config.yaml")
    cfg = _browser_config(project, "/usr/bin/chromium", "  arguments: ['--user-data-dir=/x', '--lang=de']\n")
    assert launch_settings(cfg) == {"binary": "/usr/bin/chromium", "user_data_dir": (project / "testprofil").resolve(),
                                    "args": ["--lang=de"]}


def test_mailbox_never_opens_while_the_bot_runs(runner, monkeypatch):
    monkeypatch.setattr(messagebox, "BrowserPage", lambda **_: pytest.fail("Browser trotz Sperre geöffnet"))
    runner.lock_path.write_text(json.dumps({"pid": os.getpid(), "command": "publish"}), encoding="utf-8")
    with pytest.raises(BotBusyError), LiveMailbox(runner).open():
        pass
    assert runner.lock_path.exists()


# ---------------------------------------------------------------------------- echtes Chromium, nachgebaute Seite

_WINDOWS = [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"]
CHROMIUM = next(filter(None, map(shutil.which, BINARIES)), None) or next((p for p in _WINDOWS if Path(p).exists()), None)
TOKEN = "Bearer geheimes-test-token"


class Site(BaseHTTPRequestHandler):
    """Seite und Gateway in einem; das Gateway läuft auf einem zweiten Port (anderer Origin, also mit CORS)."""

    def log_message(self, *_):
        pass

    def _answer(self, status, body="", headers=None):
        data = body.encode()
        self.send_response(status)
        for k, v in {"Content-Type": "application/json", "Content-Length": str(len(data)), **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _cors(self):
        return {"Access-Control-Allow-Origin": self.headers.get("Origin", ""), "Access-Control-Allow-Credentials": "true",
                "Access-Control-Allow-Headers": "authorization,content-type,x-ecg-user-agent"}

    def do_OPTIONS(self):
        self._answer(204, headers=self._cors())

    def do_GET(self):
        state = self.server.state
        if self.path == "/m-meine-anzeigen.html":
            return self._answer(200, "<!doctype html><title>Test</title>", {"Content-Type": "text/html"})
        if self.path == "/m-access-token.json":
            return self._answer(200, "{}", {"authorization": TOKEN} if state["login"] else None)
        if self.path == "/messagebox-api/view":
            return self._answer(200, '{"user": {"id": "77"}}')
        if self.headers.get("Authorization") != TOKEN:
            return self._answer(401, headers=self._cors())
        base = "/messagebox/api/users/77/conversations"
        head = {"id": CID, "role": "Seller", "buyerName": "Testperson", "adTitle": "Tisch", "adId": "3000000001",
                "unread": True}
        if self.path.startswith(f"{base}?page=0"):
            return self._answer(200, json.dumps({"conversations": [head]}), self._cors())
        if self.path == f"{base}/{CID}?contentWarnings=true":
            return self._answer(200, json.dumps({"id": CID, "messages": state["messages"]}), self._cors())
        return self._answer(404, headers=self._cors())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ok = self.headers.get("Authorization") == TOKEN and self.path == f"/messagebox/api/users/77/conversations/{CID}"
        if ok:
            self.server.state["messages"].insert(0, {"boundness": "OUTBOUND", "text": body["message"],
                                                     "receivedDate": "2026-12-14T12:00:00.000+0100"})
        self._answer(201 if ok else 400, "{}", self._cors())


@pytest.fixture
def site():
    state = {"login": True, "messages": [
        {"boundness": "INBOUND", "text": "Noch da? 🪑", "receivedDate": "2026-12-14T10:00:00.000+0100"}]}
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), Site) for _ in range(2)]
    for s in servers:
        s.state = state
        threading.Thread(target=s.serve_forever, daemon=True).start()
    yield state, *(f"http://127.0.0.1:{s.server_port}" for s in servers)
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.mark.skipif(CHROMIUM is None, reason="kein Chromium/Chrome installiert")
def test_read_and_reply_in_a_real_browser(site, project, runner, drafts):
    state, page_url, gateway_url = site
    _browser_config(project, CHROMIUM)
    mailbox = LiveMailbox(runner, page_url, gateway_url, ("--headless=new",))
    with mailbox.open() as inbox:
        assert runner.lock_path.exists()
        assert TOKEN not in str(inbox._request("GET", "/conversations?page=0&size=1"))
        overview = inbox.list_conversations()
        assert [(c["conversation_id"], c["partner"], c["ungelesen"]) for c in overview] == [(CID, "Testperson", True)]
        with pytest.raises(MessageError, match="nicht gefunden"):
            inbox.get_conversation("gibt-es-nicht")
    assert not runner.lock_path.exists()

    text = 'Ja!\nSamstag "14 Uhr" passt. 🪑 ${x} </script>'
    outbox = Outbox(drafts, mailbox, 5)
    draft_id = drafts.save(text, "reply", CID)
    preview = outbox.preview(draft_id)
    assert preview["empfaenger"] == "Testperson" and preview["anzeige"] == "Tisch"
    assert preview["letzte_nachricht"]["text"] == "Noch da? 🪑"
    assert outbox.send(draft_id, preview["freigabe"])["im_verlauf_bestaetigt"]
    assert [m["text"] for m in state["messages"]] == [text, "Noch da? 🪑"]
    with mailbox.open() as inbox:
        assert [m["sender"] for m in inbox.get_conversation(CID)["messages"]] == ["other", "me"]

    state["login"] = False
    with mailbox.open() as inbox, pytest.raises(MessageError, match="nicht bei Kleinanzeigen angemeldet"):
        inbox.list_conversations()
