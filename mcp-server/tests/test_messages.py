import subprocess
from pathlib import Path

import pytest

import gitops
from messages import DraftStore, MessageError


@pytest.fixture
def drafts(project: Path) -> DraftStore:
    return DraftStore(project, project / ".state")


def test_draft_persists_without_creating_state_on_read(drafts, project):
    assert drafts.list_drafts() == []
    with pytest.raises(MessageError, match="nicht gefunden"):
        drafts.get("unknown")
    assert not (project / ".state").exists()
    draft_id = drafts.save("Guten Tag!\nWann ist eine Abholung möglich?", "new")
    reopened = DraftStore(project, project / ".state")
    assert reopened.get(draft_id)["text"] == "Guten Tag!\nWann ist eine Abholung möglich?"
    reopened.update(draft_id, "Geht auch Montag?")
    assert drafts.get(draft_id)["text"] == "Geht auch Montag?"
    reopened.delete(draft_id)
    assert drafts.list_drafts() == []


@pytest.mark.parametrize("text,kind", [("", "reply"), (" \t\n", "new"), ("a\x00b", "new"), ("Hallo", "send")])
def test_invalid_input_is_not_saved(drafts, text, kind):
    with pytest.raises(MessageError):
        drafts.save(text, kind)
    assert drafts.list_drafts() == []


def test_unknown_ids_cannot_change_other_drafts(drafts):
    draft_id = drafts.save("Hallo!", "reply")
    for bad_id in ("../config.yaml", "' OR 1=1 --", "", "unknown"):
        with pytest.raises(MessageError, match="nicht gefunden"):
            drafts.update(bad_id, "Falsch")
        with pytest.raises(MessageError, match="nicht gefunden"):
            drafts.delete(bad_id)
    assert drafts.get(draft_id)["text"] == "Hallo!"


@pytest.mark.parametrize("folder", ["anzeigen", "vorlagen", "logs"])
def test_unsafe_state_location_fails_closed(project, folder):
    drafts = DraftStore(project, project / folder)
    with pytest.raises(MessageError, match="KA_STATE_DIR"):
        drafts.save("Hallo!", "reply")
    assert not drafts.directory.exists()


def test_link_into_ad_folder_is_rejected(drafts, project):
    ad = project / "anzeigen" / "entwurf" / "ad_entwurf.yaml"
    before = ad.read_bytes()
    drafts.directory.mkdir(parents=True)
    (drafts.directory / "drafts.sqlite3").hardlink_to(ad)
    with pytest.raises(MessageError, match="Link"):
        drafts.save("Hallo!", "reply")
    assert ad.read_bytes() == before


def test_damaged_storage_does_not_expose_input_or_overwrite_data(drafts):
    drafts.directory.mkdir(parents=True)
    db = drafts.directory / "drafts.sqlite3"
    db.write_bytes(b"broken database")
    with pytest.raises(MessageError, match=r"^Lokaler Entwurfsspeicher nicht verfügbar\.$"):
        drafts.save("Textprobe privat@example.invalid", "new")
    assert db.read_bytes() == b"broken database"


def test_drafts_stay_out_of_ad_history(project, drafts, monkeypatch):
    monkeypatch.setenv("KA_AUTOCOMMIT", "1")
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    assert gitops.commit(project, "Testanzeigen")
    drafts.save("Textprobe privat@example.invalid", "reply", "demo-1")
    assert gitops.commit(project, "Keine Anzeigenänderung") is None
    (project / "vorlagen" / "neu.txt").write_text("Neu", encoding="utf-8")
    assert gitops.commit(project, "Neue Vorlage")
    history = subprocess.check_output(["git", "-C", str(project), "log", "-p", "--binary"])
    assert b"message-drafts" not in history and b"Textprobe" not in history and b"privat@example.invalid" not in history
