import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import gitops
import market
from jobs import STATE_DONE, STATE_ERROR, STATE_WAITING, JobManager
from runner import BotBusyError, BotSession

# ---------------------------------------------------------------------------- BotSession / Jobs


def test_session_detects_prompt_without_newline_and_clears():
    s = BotSession("publish", "pty", Path("x.log"))
    s._feed("[INFO] Captcha vorhanden!\n")
    s._feed("Eine Taste drücken, um fortzufahren...")
    assert s.waiting_prompt == "Eine Taste drücken, um fortzufahren..."
    s._feed("\n[INFO] weiter geht's\n")
    assert s.waiting_prompt is None
    assert s.recent(2)[-1] == "[INFO] weiter geht's"


class FakeSession:
    def __init__(self):
        self.waiting_prompt = None
        self.sent = threading.Event()

    def send_enter(self):
        self.waiting_prompt = None
        self.sent.set()
        return True

    def recent(self, n=10):
        return ["zeile"]


def test_job_waits_for_user_and_continues():
    jm = JobManager("https://desk.test")
    fake = FakeSession()

    def work(on_start):
        on_start(fake)
        fake.waiting_prompt = "EINGABETASTE drücken, wenn erledigt..."
        assert fake.sent.wait(5)
        return {"ok": True}

    job = jm.start("bot_login", None, work)
    jm.wait(job, 5)
    view = jm.view(job)
    assert view["status"] == STATE_WAITING and "desk.test" in view["hinweis"]
    with pytest.raises(BotBusyError):
        jm.start("publish_ad", "x", lambda on_start: {})
    assert jm.send_enter(job)
    jm.wait(job, 5)
    assert job.state == STATE_DONE and jm.view(job)["ergebnis"] == {"ok": True}


def test_job_error_is_captured():
    jm = JobManager()
    job = jm.start("publish_ad", "x", lambda on_start: 1 / 0)
    jm.wait(job, 5)
    assert job.state == STATE_ERROR and "ZeroDivisionError" in jm.view(job)["fehler"]


@pytest.mark.skipif(os.name == "nt", reason="PTY nur unter Linux/Container")
def test_pty_mode_prompt_and_enter(runner, project, monkeypatch):
    monkeypatch.setenv("FAKE_BOT_PROMPT", "1")
    runner.interactive = True
    f = project / "anzeigen" / "online-ad" / "ad_online-ad.yaml"
    sessions = []
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("r", runner.run(
        "reserve", ads="3000000001", scoped_files=[f], on_start=sessions.append)))
    t.start()
    deadline = time.time() + 20
    while time.time() < deadline and not (sessions and sessions[0].waiting_prompt):
        time.sleep(0.1)
    assert sessions and sessions[0].waiting_prompt, "Prompt nicht erkannt"
    assert sessions[0].send_enter()
    t.join(20)
    assert result["r"].ok and result["r"].mode == "pty"


# ---------------------------------------------------------------------------- Marktpreise

HTML = """<ul>
<li><article class="flex" data-adid="111" data-href="/s-anzeige/a/111-225-1">
<script type="application/ld+json">{"title":"Router XY Neu OVP","description":"..."}</script>
<div>12345 Musterstadt</div><div>Heute, 10:00</div><h2>Router XY Neu OVP</h2><p>Text</p>
<p> 45 € VB </p><span>Versand möglich</span></article></li>
<li><article class="flex" data-adid="222" data-href="/s-anzeige/b/222-225-1">
<div>54321 Anderswo</div><div>01.11.2026</div><h2>Router XY gebraucht</h2><p>1.200 €</p></article></li>
<li><article class="flex" data-adid="333" data-href="/s-anzeige/c/333-225-1">
<div>11111 Ort</div><div>Gestern, 09:00</div><h2>Router XY für Bastler</h2><p>Zu verschenken</p></article></li>
<li><article class="flex" data-adid="444" data-href="/s-anzeige/d/444-225-1">
<div>99999 Testdorf</div><h2>Mein Router XY</h2><p>30 €</p></article></li>
</ul>"""


def test_market_parse_and_stats():
    market._cache.clear()
    res = market.market_prices("Router XY!", own_ids={444}, fetch=lambda url: HTML)
    assert res["url"] == "https://www.kleinanzeigen.de/s-router-xy/k0"
    by_id = {a["id"]: a for a in res["angebote"]}
    assert by_id[111]["preis_eur"] == 45 and by_id[111]["vb"] and by_id[111]["versand"]
    assert by_id[111]["titel"] == "Router XY Neu OVP" and by_id[111]["ort"] == "12345 Musterstadt"
    assert by_id[222]["preis_eur"] == 1200 and not by_id[222]["vb"]
    assert by_id[333]["verschenken"] and by_id[333]["preis_eur"] is None
    assert by_id[444]["eigene"]
    st = res["statistik_fremde_angebote"]
    assert st == {"anzahl_mit_preis": 2, "min": 45, "max": 1200, "median": 622.5, "mittel": 622}


def test_market_cache_avoids_second_request():
    market._cache.clear()
    calls = []
    fetch = lambda url: calls.append(url) or HTML  # noqa: E731
    market.market_prices("router xy", fetch=fetch)
    market.market_prices("router xy", fetch=fetch)
    assert len(calls) == 1


# ---------------------------------------------------------------------------- Auto-Commit


def test_autocommit(tmp_path, monkeypatch):
    monkeypatch.setenv("KA_AUTOCOMMIT", "1")
    root = tmp_path / "repo"
    (root / "anzeigen" / "x").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    assert gitops.commit(root, "leer") is None  # nichts zu committen
    (root / "anzeigen" / "x" / "ad_x.yaml").write_text("title: x\n", encoding="utf-8")
    (root / "fremd.txt").write_text("nicht committen", encoding="utf-8")
    h = gitops.commit(root, "x: Entwurf angelegt")
    assert h
    files = subprocess.run(["git", "-C", str(root), "show", "--name-only", "--format=%s", "HEAD"],
                           capture_output=True, text=True, check=True).stdout.split()
    assert "anzeigen/x/ad_x.yaml" in files and "fremd.txt" not in files
    monkeypatch.setenv("KA_AUTOCOMMIT", "0")
    (root / "anzeigen" / "x" / "ad_x.yaml").write_text("title: y\n", encoding="utf-8")
    assert gitops.commit(root, "aus") is None
