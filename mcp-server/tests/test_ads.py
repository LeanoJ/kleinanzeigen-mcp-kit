from pathlib import Path

import pytest
from conftest import JPG

from ads import AdError, AdStore, slugify


@pytest.fixture
def store(project: Path) -> AdStore:
    return AdStore(project)


def text_of(project: Path, slug: str) -> str:
    return (project / "anzeigen" / slug / f"ad_{slug}.yaml").read_text(encoding="utf-8")


def test_merge_preserves_bot_fields_comments_and_schema_line(store, project):
    before = text_of(project, "online-ad")
    res = store.save("online-ad", {"price": 99, "special_attributes": {"condition_s": "ok"}})
    assert res["saved"], res
    after = text_of(project, "online-ad")
    assert after.splitlines()[0] == before.splitlines()[0]  # Schema-Zeile unverändert
    assert "# eigener Kommentar, muss erhalten bleiben" in after
    for line in ("id: 3000000001", "created_on: '2026-08-17T00:00:00+02:00'", "repost_count: 0",
                 "content_hash: 70354ddedb3215595a7cfd08c9d72d33f4116a1207fb73961ec0ad942f7a970e"):
        assert line in after
    assert "price: 99" in after and "condition_s: ok" in after
    assert "-price: 120" in res["diff"] and "+price: 99" in res["diff"]
    # special_attributes landet an der kanonischen Position (vor price), nicht am Ende
    assert after.index("special_attributes") < after.index("price: 99")
    # sonst nichts verändert
    changed = [ln for ln in res["diff"].splitlines() if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---"))]
    assert len(changed) == 4, changed


@pytest.mark.parametrize("field", ["id", "created_on", "updated_on", "content_hash", "repost_count",
                                   "price_reduction_count", "active"])
def test_bot_managed_fields_rejected(store, project, field):
    before = text_of(project, "online-ad")
    with pytest.raises(AdError):
        store.save("online-ad", {field: 1})
    assert text_of(project, "online-ad") == before


def test_unknown_field_rejected(store):
    with pytest.raises(AdError, match="Unbekannte Felder"):
        store.save("online-ad", {"titel": "Tippfehler im Feldnamen"})


def test_new_ad_is_draft_with_structure_and_suffix(store, project):
    res = store.save("ram-64gb", {
        "title": "Samsung 64 GB DDR4-2666 LRDIMM",
        "description": "Zwei Module.\n\n- 64 GB\n- DDR4-2666",
        "category": "161/225",
        "price": 170,
        "shipping_type": "SHIPPING",
        "shipping_options": ["DHL_2", "Hermes_Päckchen"],
    })
    assert res["saved"] and res["created"] and res["status"] == "entwurf"
    text = text_of(project, "ram-64gb")
    assert text.startswith("# yaml-language-server: $schema=")
    assert "active: false" in text
    assert (project / "anzeigen" / "ram-64gb" / "bilder").is_dir()
    assert text.count("Privatverkauf, keine Garantie.") == 1
    # zweite Änderung hängt den Baustein nicht erneut an
    store.save("ram-64gb", {"description": "Neuer Text.", "price": 160})
    assert text_of(project, "ram-64gb").count("Privatverkauf") == 0
    store.save("ram-64gb", {"description": "Neuer Text."}, append_suffix=True)
    assert text_of(project, "ram-64gb").count("Privatverkauf") == 1


def test_new_ad_images_default_from_bilder_in_natural_order(store, project):
    bilder = project / "anzeigen" / "foto-test" / "bilder"
    bilder.mkdir(parents=True)
    for n in ("img10.jpg", "img2.jpg", "img1.jpg", "notiz.txt"):
        (bilder / n).write_bytes(JPG)
    res = store.save("foto-test", {"title": "Testartikel mit Fotos", "description": "x", "category": "161/225",
                                    "shipping_type": "PICKUP"})
    assert res["saved"]
    detail = store.detail("foto-test")
    assert [i["path"] for i in detail["image_files"]] == ["bilder/img1.jpg", "bilder/img2.jpg", "bilder/img10.jpg"]


@pytest.mark.parametrize("slug", ["Gross", "mit leer", "../raus", "_archiv", "a", "ü-mlaut"])
def test_invalid_slug_for_new_ad(store, slug):
    with pytest.raises(AdError):
        store.save(slug, {"title": "Ein gültiger Titel", "description": "x", "category": "1"})


def test_mixed_shipping_groups_not_saved(store, project):
    res = store.save("versand-test", {"title": "Versand Mischmasch", "description": "x", "category": "161/225",
                                      "shipping_type": "SHIPPING", "shipping_options": ["DHL_2", "DHL_10"]})
    assert not res["saved"] and any(e["field"] == "shipping_options" for e in res["errors"])
    assert not (project / "anzeigen" / "versand-test").exists()


def test_contact_data_rules(store):
    res = store.save("entwurf", {"description": "Fragen an max@example.org"})
    assert not res["saved"] and any("E-Mail" in e["msg"] for e in res["errors"])
    res = store.save("entwurf", {"description": "Ruf an: 0171 2345678"})
    assert res["saved"] and any(i["level"] == "warning" and "Telefon" in i["msg"] for i in res["issues"])


def test_null_removes_field_and_fixes_blocker(store, project):
    blockers = [i for i in store.detail("online-ad")["issues"] if i["level"] == "blocker"]
    assert any(i["field"] == "shipping_costs" for i in blockers)
    res = store.save("online-ad", {"shipping_costs": None, "shipping_options": ["DHL_2", "Hermes_Päckchen"]})
    assert res["saved"] and res["publishable"]
    text = text_of(project, "online-ad")
    assert "shipping_costs" not in text and "- Hermes_Päckchen" in text


def test_shipping_costs_value_rejected(store):
    with pytest.raises(AdError, match="veraltet"):
        store.save("online-ad", {"shipping_costs": 4.99})


def test_title_length_is_error(store):
    res = store.save("entwurf", {"title": "x" * 66})
    assert not res["saved"]


def test_normalize_imports(store, project):
    d = project / "anzeigen" / "Tolle Sache + Extra (neu)_555"
    d.mkdir()
    (d / "ad_555__img1.jpg").write_bytes(JPG)
    (d / "ad_555.yaml").write_text("title: Tolle Sache + Extra (neu)\ndescription: x\ncategory: '1'\n"
                                   "images:\n  - ad_555__img1.jpg\nid: 555\ncontent_hash: abc\n", encoding="utf-8")
    changes = store.normalize_imports()
    assert changes == [{"von": d.name, "nach": "tolle-sache-extra-neu",
                        "datei": "anzeigen/tolle-sache-extra-neu/ad_tolle-sache-extra-neu.yaml"}]
    text = text_of(project, "tolle-sache-extra-neu")
    assert "- bilder/ad_555__img1.jpg" in text and "id: 555" in text and "content_hash: abc" in text
    assert (project / "anzeigen" / "tolle-sache-extra-neu" / "bilder" / "ad_555__img1.jpg").exists()
    assert not d.exists()


def test_archive_twice(store, project):
    first = store.archive("online-ad")
    assert first == project / "anzeigen" / "_archiv" / "online-ad"
    (project / "anzeigen" / "online-ad").mkdir()
    (project / "anzeigen" / "online-ad" / "ad_online-ad.yaml").write_text("title: x\n", encoding="utf-8")
    second = store.archive("online-ad")
    assert second.parent == first.parent and second.name.startswith("online-ad-")
    assert "online-ad" not in store.slugs()


def test_verify_copy_is_active_and_outside_glob(store, project):
    cp = store.verify_copy("entwurf")
    assert cp.name == ".verify-entwurf.yaml" and "active: true" in cp.read_text(encoding="utf-8")
    assert not cp.match("ad_*.yaml")
    assert "active: false" in text_of(project, "entwurf")


def test_resolve_by_id_and_suggestion(store):
    assert store.resolve("3000000001") == "online-ad"
    with pytest.raises(AdError, match="Meintest du: online-ad"):
        store.resolve("online-add")


def test_slugify():
    assert slugify("Valve Steam Link + Steam Controller Bundle – Sammlerstück") == "valve-steam-link-steam-controller-bundle"
    assert slugify("Größe ÄÖÜ") == "groesse-aeoeue"


def test_park_and_restore_expired_as_draft(store, project):
    dest = store.park_expired("online-ad", {"grund": "nicht mehr online"})
    assert dest == project / "anzeigen" / "_abgelaufen" / "online-ad"
    assert "online-ad" not in store.slugs()
    assert (dest / "bilder" / "a.jpg").is_file()  # Fotos bleiben erhalten
    [entry] = store.expired_entries()
    assert entry["name"] == "online-ad" and entry["frueher_id"] == 3000000001 and entry["bilder"] == 1
    assert entry["grund"] == "nicht mehr online" and entry["titel"] == "Online Testanzeige mit Bildern"

    res = store.restore_expired("online-ad")
    assert res == {"slug": "online-ad", "frueher_id": 3000000001, "status": "entwurf",
                   "file": "anzeigen/online-ad/ad_online-ad.yaml"}
    _, data, text = store.load("online-ad")
    assert data["active"] is False and data["price"] == 120 and data["title"] == "Online Testanzeige mit Bildern"
    for key in ("id", "created_on", "updated_on", "content_hash"):
        assert key not in data
    assert "# eigener Kommentar, muss erhalten bleiben" in text
    assert not (project / "anzeigen" / "online-ad" / "abgelaufen.json").exists()
    assert store.expired_entries() == []


def test_restore_expired_unchanged_and_slug_collision(store, project):
    store.park_expired("online-ad", {"grund": "nicht mehr online"})
    store.save("online-ad", {"title": "Neuer Entwurf gleichen Namens", "description": "Text", "category": "161/225",
                             "price": 5, "shipping_type": "PICKUP"})
    res = store.restore_expired("online-ad", as_draft=False)
    assert res["slug"] == "online-ad-2" and res["status"] == "online" and res["frueher_id"] == 3000000001
    assert (project / "anzeigen" / "online-ad-2" / "ad_online-ad-2.yaml").is_file()
    assert store.load("online-ad-2")[1]["id"] == 3000000001
    with pytest.raises(AdError, match="Keine aufbewahrte Anzeige"):
        store.restore_expired("gibt-es-nicht")


def test_park_expired_twice_keeps_both(store, project):
    first = store.park_expired("online-ad", {"grund": "nicht mehr online"})
    store.restore_expired("online-ad", as_draft=False)
    store.park_expired("online-ad", {"grund": "nicht mehr online"})
    store.restore_expired("online-ad", as_draft=False)
    (first.parent / "online-ad").mkdir()  # belegter Zielname ohne Anzeige
    second = store.park_expired("online-ad", {"grund": "nicht mehr online"})
    assert second.parent == first.parent and second.name.startswith("online-ad-")
