from pathlib import Path

import pytest
from PIL import Image

import photos
from ads import AdError, AdStore


def make_jpeg(path: Path, size=(4000, 3000), color=(200, 30, 30), gps=True, orientation=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    exif = Image.Exif()
    exif[0x0132] = "2026:11:18 20:45:34"
    exif[0x010F] = "Testphone"
    if orientation:
        exif[0x0112] = orientation
    if gps:
        gps_ifd = exif.get_ifd(0x8825)
        gps_ifd[1] = "N"
        gps_ifd[2] = (51.0, 26.0, 0.0)
        gps_ifd[3] = "E"
        gps_ifd[4] = (6.0, 16.0, 0.0)
    img.save(path, "JPEG", exif=exif)
    return path


@pytest.fixture
def store(project: Path) -> AdStore:
    return AdStore(project)


def test_list_inbox_reports_gps_and_time(store, project):
    make_jpeg(project / "eingang" / "IMG_2.jpg")
    make_jpeg(project / "eingang" / "IMG_10.jpg", gps=False)
    (project / "eingang" / "notiz.txt").write_text("x")
    files = photos.list_inbox(project)
    assert [f["datei"] for f in files] == ["IMG_2.jpg", "IMG_10.jpg"]
    assert files[0]["gps"] is True and files[1]["gps"] is False
    assert files[0]["aufgenommen"] == "2026-11-18 20:45:34"
    assert Path(files[0]["pfad"]).is_absolute()


def test_take_photos_strips_metadata_orders_resizes_and_moves(store, project):
    make_jpeg(project / "eingang" / "b.jpg", color=(0, 0, 255))
    make_jpeg(project / "eingang" / "a.jpg", size=(3000, 4000), orientation=6)
    res = photos.take_photos(store, "neu-foto", ["b.jpg", "a.jpg"])
    assert [f["ziel"] for f in res["fotos"]] == ["anzeigen/neu-foto/bilder/01.jpg", "anzeigen/neu-foto/bilder/02.jpg"]
    assert all(f["gps_entfernt"] for f in res["fotos"])
    for name in ("01.jpg", "02.jpg"):
        with Image.open(project / "anzeigen" / "neu-foto" / "bilder" / name) as img:
            assert len(img.getexif()) == 0, "keine EXIF-Daten mehr"
            assert max(img.size) <= photos.MAX_EDGE
    with Image.open(project / "anzeigen" / "neu-foto" / "bilder" / "01.jpg") as img:
        assert img.getpixel((10, 10))[2] > 200  # blaues Bild b.jpg ist Titelbild
    with Image.open(project / "anzeigen" / "neu-foto" / "bilder" / "02.jpg") as img:
        assert img.width > img.height  # Orientation 6 (90° gedreht) wurde angewendet: 3000x4000 -> quer
    assert not list((project / "eingang").glob("*.jpg")), "aus dem Eingang verschoben"
    # anschließend legt save_ad die Anzeige mit genau diesen Bildern in dieser Reihenfolge an
    saved = store.save("neu-foto", {"title": "Testartikel mit Fotos", "description": "x", "category": "161/225",
                                    "shipping_type": "PICKUP"})
    assert saved["saved"]
    assert [i["path"] for i in store.detail("neu-foto")["image_files"]] == ["bilder/01.jpg", "bilder/02.jpg"]


def test_take_photos_appends_to_existing_ad(store, project):
    make_jpeg(project / "eingang" / "x.jpg")
    res = photos.take_photos(store, "entwurf", ["x.jpg"])
    assert res["anzeige_existiert"] and res["save"]["saved"]
    text = (project / "anzeigen" / "entwurf" / "ad_entwurf.yaml").read_text(encoding="utf-8")
    assert text.index("bilder/b.jpg") < text.index("bilder/01.jpg")


def test_absolute_source_outside_inbox_is_copied_not_moved(store, project, tmp_path):
    src = make_jpeg(tmp_path / "chat" / "anhang.jpg")
    photos.take_photos(store, "chat-test", [str(src)])
    assert src.exists()
    assert (project / "anzeigen" / "chat-test" / "bilder" / "01.jpg").exists()


@pytest.mark.parametrize("case", ["missing", "txt", "inside_ad", "duplicate", "bad_slug", "empty"])
def test_take_photos_rejects(store, project, case):
    make_jpeg(project / "eingang" / "ok.jpg")
    (project / "eingang" / "notiz.txt").write_text("x")
    slug, files = "foto-test", ["ok.jpg"]
    if case == "missing":
        files = ["gibtsnicht.jpg"]
    elif case == "txt":
        files = ["notiz.txt"]
    elif case == "inside_ad":
        make_jpeg(project / "anzeigen" / "entwurf" / "bilder" / "c.jpg")
        files = [str(project / "anzeigen" / "entwurf" / "bilder" / "c.jpg")]
    elif case == "duplicate":
        files = ["ok.jpg", "ok.jpg"]
    elif case == "bad_slug":
        slug = "Mit Leerzeichen"
    elif case == "empty":
        files = []
    with pytest.raises(AdError):
        photos.take_photos(store, slug, files)
    assert (project / "eingang" / "ok.jpg").exists(), "bei Fehlern bleibt der Eingang unangetastet"
